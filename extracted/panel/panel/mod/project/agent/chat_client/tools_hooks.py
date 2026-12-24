# coding: utf-8
# -------------------------------------------------------------------
# Copyright (c) 2014-2099 All rights reserved.
# -------------------------------------------------------------------
# Author: 宝塔
# -------------------------------------------------------------------
import hashlib
import json
import re
from collections import deque

from .tools import registry
from .tools.base import _xml_response


class ToolGuard:
    """工具执行守卫。Agent.chat 调用契约:
    start_round(tool_calls) -> 算本轮 blocked; 每个 call 走 pre_call(放行/拦截) -> 真实执行 -> post_call(记录);
    end_round() 返回 continue/recover/final/stalled; take_note() 取走一次隐藏 reminder。
    state 仅 normal/recover/final: 检测到循环->recover(注 RECOVER_NOTE); recover 下连续失败
    (命中 loop_calls 或换工具无新结果)达 max_recover_rounds(默认 2 轮)次->final(注 FINAL_NOTE, 下轮禁工具);
    换工具+真实结果->恢复 normal。stalled/continue 只是返回信号, 不入 state。详见 docs/tool-loop-self-heal-design.md"""

    LOOP_RESULT = "系统警告: 检测到重复工具动作且无新证据，本次调用未执行。停止重复，换工具或换实质不同的参数；已有证据满足完成标准时直接给出结论。"
    STATUS_POLL_RESULT = (
        "本次调用未执行：该任务已检查，禁止轮询进度或等待。"
        "后续轮次仅可因新异常、缺失证据或修复验证提供具体且不同的 reason 复查；"
        "切换输出方向或改写相同目的不算新诊断。"
    )
    RECOVER_NOTE = """<system-reminder>
检测到最近的工具动作序列重复，且未产生新证据。禁止再次提交相同的工具动作序列。按以下优先级处理：
1. 停止当前策略，换思路、换工具或换实质不同的参数获取新证据；
2. 仅当已有证据确实满足完成标准时，基于已有证据给出结论；
3. 无法换方式推进且证据不足时，明确说明阻塞条件和缺失证据。
</system-reminder>"""
    FINAL_NOTE = """<system-reminder>
提醒后仍出现重复工具动作，已停止工具调用。仅基于已有证据给出最终结论；证据不足时明确说明阻塞条件和缺失证据，不得声称未验证或未完成的工作已经完成。
</system-reminder>"""

    _DROP_FIELDS = {
        "SubAgent": {
            "task_id", "parent_config", "parent_session_id", "parent_stop_event"
        },
        "TodoWrite": {"session_id", "sessions_dir", "summary"},
        "TodoRead": {"session_id", "sessions_dir"},
        "Bash": {"description"},
        "BashStatus": {"reason"}
    }
    _ID_TAGS = re.compile(r"<command_ids?>.*?</command_ids?>", re.I | re.S)
    _TASK_ID = re.compile(
        r"(?im)^\s*task_id\s*:\s*[0-9a-f]{8}-[0-9a-f-]{27,}\s*$"
    )
    # --- result_key 剥稳定 ---
    # 剥时间戳
    _TRUNC_PATH = re.compile(r"/tmp/bt_agent_tmp/tool_result/(\w+)_(\d+)\.txt")
    # 剥UUID
    _UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
    # Bash 结果剥描述
    _DESC_PREFIX = re.compile(r"Description: [^\n]*\n\n")

    def __init__(self, enabled_tools, max_rounds=12, max_recover_rounds=2,
                 tool_policy=None):
        self.enabled_tools = enabled_tools
        self.tool_policy = tool_policy
        self.max_rounds = max_rounds
        self.max_recover_rounds = max_recover_rounds  # recover 阶段连续失败容忍轮数, 达上限才 final
        self.reset()

    def reset(self):
        self.recent_rounds = deque(maxlen=self.max_rounds)
        self.current = None
        self.state = "normal"
        self.loop_calls = ()
        self.recover_rounds = 0
        self.note = None
        self.block_result = None
        # 只记录已成功执行的检查；同轮待执行的查询单独暂存，不带到下一轮。
        self.status_checks = {}

    def force_final(self, block_result=None):
        """强制后续工具调用走拦截；未传文案时保留已有文案。"""
        self.state = "final"
        if block_result is not None:
            self.block_result = block_result

    @classmethod
    def _clean_value(cls, value, drop_fields):
        if isinstance(value, dict):
            return {
                key: cls._clean_value(item, drop_fields)
                for key, item in value.items()
                if key not in drop_fields
            }
        if isinstance(value, list):
            return [cls._clean_value(item, drop_fields) for item in value]
        return value

    @classmethod
    def normalize_args(cls, args_str, func_name=""):
        """参数按稳定 JSON 格式归一化。"""
        try:
            drop_fields = cls._DROP_FIELDS.get(func_name, set())
            value = cls._clean_value(json.loads(args_str or "{}"), drop_fields)
            return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        except (ValueError, TypeError):
            return args_str or ""

    @staticmethod
    def _hash(value):
        return hashlib.sha1(value.encode("utf-8", errors="replace")).hexdigest()

    @classmethod
    def make_call_key(cls, func_name, args_str):
        return func_name or "", cls._hash(cls.normalize_args(args_str, func_name))

    @classmethod
    def _result_parts(cls, func_name, result_str):
        # XML 提取工具名, 状态, 正文
        text = result_str or ""
        status_start = text.find("<toolcall_status>")
        status_end = text.find("</toolcall_status>", status_start + 1)
        if status_start >= 0 and status_end >= 0:
            status_start += len("<toolcall_status>")
            status = text[status_start:status_end].strip().lower()
        else:
            status = ""

        result_start = text.find("<toolcall_result>")
        result_end = text.rfind("</toolcall_result>")
        if result_start >= 0 and result_end >= 0:
            result_start += len("<toolcall_result>")
            body = text[result_start:result_end]
        else:
            body = text
        body = cls._TRUNC_PATH.sub(r"/tmp/bt_agent_tmp/tool_result/\1.txt", body)
        if func_name in ("Bash", "BashStatus"):
            body = cls._ID_TAGS.sub("", body)
        if func_name == "Bash":
            body = cls._DESC_PREFIX.sub("", body, count=1)
        if func_name == "SubAgent":
            body = cls._TASK_ID.sub("", body)
        body = cls._UUID.sub("", body)
        body = " ".join(body.split())
        return func_name or "", status, body

    @classmethod
    def make_result_key(cls, func_name, result_str):
        name, status, body = cls._result_parts(func_name, result_str)
        return name, status, cls._hash(body)

    @classmethod
    def _round_calls(cls, tool_calls):
        calls = []
        for idx in sorted(tool_calls):
            tool_call = tool_calls[idx]
            func = tool_call.get("function", {})
            name = func.get("name", "")
            calls.append(cls.make_call_key(name, func.get("arguments", "")))
        return tuple(sorted(calls))

    def start_round(self, tool_calls):
        # blocked 是整轮属性: final 阶段必拦; recover 阶段仅当本轮 calls 精确命中已确认 loop_calls 时拦。
        calls = self._round_calls(tool_calls)
        stage = self.state   # 快照进 current, 让单轮记录自描述; 本轮内 state 不变
        blocked = stage == "final" or (
            stage == "recover" and bool(self.loop_calls) and calls == self.loop_calls
        )
        self.current = {
            "calls": calls,
            "results": {},
            "count": len(tool_calls),
            "blocked": blocked,
            "stage": stage,
            "skipped": False,
            "status_pending": set(),
        }

    def is_blocked(self):
        return bool(self.current and self.current["blocked"])

    def pre_call(self, func_name, args_str, call_id=None, access_checked=False):
        """工具 pre-hook: 检查准入，并阻止已确认的重复轮。"""
        if not access_checked:
            if not registry.tool_exists(func_name):
                return _xml_response(func_name, "error", "Error: Tool '{}' does not exist.".format(func_name))
            if not registry.is_tool_enabled(func_name, self.enabled_tools):
                tool_id = registry.get_tool_id(func_name)
                return _xml_response(
                    func_name,
                    "error",
                    "Error: Tool '{}' (ID: {}) is not enabled. You do not have permission to use this tool.".format(
                        func_name, tool_id
                    )
                )
        if self.current and self.current["blocked"]:
            return _xml_response(
                func_name, "done", self.block_result or self.LOOP_RESULT
            )
        if self.tool_policy is not None:
            denied = self.tool_policy(func_name, args_str)
            if denied:
                return _xml_response(func_name, "error", denied)
        if func_name == "BashStatus":
            command_id, reason = self._status_query(args_str)
            if command_id:
                checked = self.status_checks.get(command_id)
                pending = self.current["status_pending"] if self.current else set()
                if command_id in pending or (checked is not None and (not reason or reason in checked)):
                    return _xml_response(func_name, "error", self.STATUS_POLL_RESULT)
                pending.add(command_id)
        return None

    @staticmethod
    def _status_query(args_str):
        try:
            args = json.loads(args_str or "{}")
        except (ValueError, TypeError):
            return None, ""
        if not isinstance(args, dict) or not isinstance(args.get("command_id"), str):
            return None, ""
        reason = args.get("reason")
        return args["command_id"], " ".join(reason.split()) if isinstance(reason, str) else ""

    def post_call(self, func_name, args_str, result_str, call_id=None, skipped=False):
        """工具 post-hook: 记录最终结果。skipped=True 表示该结果来自守卫拦截(未真实执行), 这类轮不进窗口。"""
        if not self.current:
            return
        if func_name == "BashStatus" and not skipped and self._result_parts(func_name, result_str)[1] == "done":
            command_id, reason = self._status_query(args_str)
            if command_id:
                self.status_checks.setdefault(command_id, set()).add(reason)
        result_id = call_id or str(len(self.current["results"]))
        self.current["results"][result_id] = (
            self.make_call_key(func_name, args_str),
            self.make_result_key(func_name, result_str)
        )
        if skipped:
            self.current["skipped"] = True

    def _find_loop(self):
        # 两类判定(任一命中即确认循环), 返回命中周期的 calls(作下轮 blocked 比对的 loop_calls):
        #   1. 同 calls 同 results 连续 2 轮即触发(error/success 统一)
        #   2. 周期 size∈[2,4]: 尾部 2*size 轮里前 size 轮与后 size 轮的 key 序列完全相等
        rounds = list(self.recent_rounds)
        if len(rounds) >= 2 and (rounds[-1]["key"] == rounds[-2]["key"]):
            return rounds[-1]["calls"]
        for size in range(2, 5):
            if len(rounds) < size * 2:
                continue
            left = tuple(item["key"] for item in rounds[-size * 2:-size])
            right = tuple(item["key"] for item in rounds[-size:])
            if left == right:
                return rounds[-size]["calls"]
        return None

    def end_round(self):
        # 状态机: blocked 优先(final→stalled, recover 阶段计数, 连续失败达 max_recover_rounds 才 final);
        # 不完整/skipped 轮不进窗口; recover 下换工具+完整真实结果才恢复正常。
        # 首次确认基于真实结果, 非预拦截。recover_rounds 在 normal 恢复/recover 触发/reset 时清零。
        if not self.current:
            return "continue"
        current = self.current
        self.current = None

        if current["blocked"]:
            if current["stage"] == "final":
                return "stalled"
            self.recover_rounds += 1
            if self.recover_rounds >= self.max_recover_rounds:
                self.state = "final"
                self.note = self.FINAL_NOTE
                return "final"
            self.note = self.RECOVER_NOTE
            return "recover"
        if current["count"] == 0:
            return "continue"
        if current["skipped"] or len(current["results"]) != current["count"]:
            return "continue"

        pairs = tuple(sorted(current["results"].values()))
        has_error = any(result[1][1] == "error" for result in pairs)
        item = {
            "calls": current["calls"],
            "key": pairs,
            "has_error": has_error,
        }
        if current["stage"] == "recover" and current["calls"] != self.loop_calls:
            known_results = {
                result_key[1:]
                for item in self.recent_rounds
                for _, result_key in item["key"]
            }
            if any(result_key[1:] not in known_results for _, result_key in pairs):
                self.state = "normal"
                self.loop_calls = ()
                self.recover_rounds = 0
            else:
                self.recent_rounds.append(item)
                self.recover_rounds += 1
                if self.recover_rounds >= self.max_recover_rounds:
                    self.state = "final"
                    self.note = self.FINAL_NOTE
                    return "final"
                self.note = self.RECOVER_NOTE
                return "recover"
        self.recent_rounds.append(item)
        loop_calls = self._find_loop()
        if loop_calls:
            self.state = "recover"
            self.loop_calls = loop_calls
            self.recover_rounds = 0
            self.note = self.RECOVER_NOTE
            return "recover"
        return "continue"

    def take_note(self):
        note = self.note
        self.note = None
        return note


class OutputRepetitionGuard:
    """遏制 assistant 输出的跨轮重复(reasoning 逐字复读 / 文本级联堆积)。

    只检测 + 生命周期干预, 不修改模型输出(不剥前缀、不动 reasoning)。
    Agent.chat 契约: 每轮 observe(content, reasoning) → 返回 action; take_note() 取走一次提醒。
    阈值: 连续 warn_after 次重复→注入提醒; final_after 次→final(chat 复用 guard_final 强制收尾,
    收尾轮仍重复则由 ToolGuard 的 guard_final_used 兜底停止, 故本守卫不单独返回 stalled)。
    """

    DUP_REMINDER = """<system-reminder>
检测到你正在重复上一轮已输出的思考或文本(逐字复读或级联堆积)。停止复述之前的内容, 只输出新的、实质不同的进展; 已有信息足以回答时直接给出结论。
</system-reminder>"""

    def __init__(self, warn_after=3, final_after=4, min_prefix_len=40):
        self.warn_after = warn_after
        self.final_after = final_after
        self.min_prefix_len = min_prefix_len
        self.reset()

    def reset(self):
        self.consecutive = 0
        self._last_content = ""
        self._last_reasoning_hash = None
        self._note = None

    @staticmethod
    def _hash(text):
        norm = " ".join((text or "").split())
        return hashlib.sha1(norm.encode("utf-8", "replace")).hexdigest() if norm else None

    def observe(self, content, reasoning):
        """记录本轮输出并返回 action: None(正常)/warn(注入一次提醒)/final(强制收尾)。"""
        content = content or ""
        reasoning_hash = self._hash(reasoning)
        # 级联: 当前 content 逐字以上一轮为前缀(上一轮需足够长, 避免短串误判)
        cascade = (
            len(self._last_content) >= self.min_prefix_len
            and content.startswith(self._last_content)
        )
        # reasoning 逐字复读(归一化后等值; 空 reasoning 不计)
        reasoning_dup = reasoning_hash is not None and reasoning_hash == self._last_reasoning_hash

        self._last_content = content
        self._last_reasoning_hash = reasoning_hash

        if cascade or reasoning_dup:
            self.consecutive += 1
        else:
            self.consecutive = 0

        if self.consecutive >= self.final_after:
            return "final"
        if self.consecutive == self.warn_after:
            self._note = self.DUP_REMINDER
            return "warn"
        return None

    def take_note(self):
        note = self._note
        self._note = None
        return note

# 待定
# class ReasoningLoopDetector:
#     """流式检测单轮 reasoning_content 内部的段落级重复(思维绕圈)。"""
#     def __init__(self, gram=40, max_repeats=3):
#         self.gram = gram
#         self.max_repeats = max_repeats
#         self.reset()
#
#     def reset(self):
#         self._buf = ""
#         self._seen = set()
#         self._cursor = 0
#         self._repeats = 0
#         self.triggered = False
#
#     def feed(self, delta):
#         """追加一段 reasoning 增量, 返回是否达到重复阈值。"""
#         if self.triggered or not delta:
#             return self.triggered
#         self._buf += delta
#         n = len(self._buf)
#         g = self.gram
#         while self._cursor <= n - g:
#             gram = self._buf[self._cursor:self._cursor + g]
#             if gram in self._seen:
#                 self._repeats += 1
#                 if self._repeats >= self.max_repeats:
#                     self.triggered = True
#                     return True
#             else:
#                 self._seen.add(gram)
#             self._cursor += 1
#         return False
