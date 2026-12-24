# coding: utf-8
"""
把要发给模型的 messages 按预算逐级压小，三层：
    cut          单条工具结果按语义压成「要点行 + 采样正文」，轮次结构不动
    shorten      更早的结果只留要点行，正文丢掉
    drop_rounds  按预算丢中间轮，整轮消失
两个入口：
    cut(messages, budget)              逐级递进，压到预算内就停
    apply_checkpoint_stage(name, ...)  checkpoint 重试：预算达标也执行，
                                       另含 drop_tools / limit_text / archive_rounds
"""
import json
import re

from mod.project.agent.chat_client.utils.token_utils import (
    estimate_message_tokens, estimate_text_tokens,
)

# 工具结果外壳，由 tools/base.py 的 _xml_response 产出
_TOOL_NAME_RE = re.compile(r"<tool_name>([^<]*)</tool_name>")
_TOOL_STATUS_RE = re.compile(r"<toolcall_status>([^<]*)</toolcall_status>")
_TOOL_RESULT_OPEN = "<toolcall_result>"
_TOOL_RESULT_CLOSE = "</toolcall_result>"
# 要点行的箭头标记：JSON 数组同样以 [ 开头，靠单行 + 箭头才算已裁过
_KEY_MARK = "→"
# 各族的正文载荷：元信息已进要点行，采样时不再重复带上
_INNER_TAGS = {
    "command": (("<output>", "</output>"),),
    "read": (("<content>", "</content>"), ("<entries>", "</entries>")),
}

_MIN_CUT_CHARS = 100        # 短于此的结果不必压
_SHORTEN_KEEP_RECENT = 3    # shorten 保留最近 N 条完整
_DROP_MIN_ROUNDS = 2        # 轮数不超过这个不动
_DROP_KEEP_HEAD_ROUNDS = 1  # drop_rounds 头部保底轮数
_DROP_KEEP_TAIL_ROUNDS = 1  # drop_rounds 尾部保底轮数
_WEB_HEAD_CHARS = 1200      # 网页正文采样
_WEB_TAIL_CHARS = 300
_JSON_HEAD_CHARS = 1200     # JSON 非法时的字符采样
_JSON_TAIL_CHARS = 300
_JSON_KEEP_ITEMS = 5        # JSON 数组保留条目数

STAGE_CUT = "cut"
STAGE_SHORTEN = "shorten"
STAGE_DROP_ROUNDS = "drop_rounds"


def _locate_body(text):
    """定位 <toolcall_result> 正文区间，返回 (起, 止)；找不到返回 None。

    用 find + rfind 而非非贪婪正则：Read/Grep 的正文是未转义的原文，
    里面出现字面量 </toolcall_result> 时正则会在假闭合处收尾，
    正文被截短、裁剪静默失效，甚至产出双闭合的错壳。
    本仓库 tools_hooks.py 用的是同一套约定。
    """
    start = text.find(_TOOL_RESULT_OPEN)
    if start < 0:
        return None
    start += len(_TOOL_RESULT_OPEN)
    end = text.rfind(_TOOL_RESULT_CLOSE)
    if end < start:
        return None
    return start, end


def _first_line(text):
    """正文里第一行有内容的文本。"""
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return None


def _diff_counts(text):
    """数 diff 里的增删行，跳过 +++ / --- 文件头。"""
    added = removed = 0
    for line in text.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return added, removed


def _deleted_count(body):
    """DeleteFile 的 <deleted_files> 块里有几条。"""
    start = body.find("<deleted_files>")
    end = body.rfind("</deleted_files>")
    if start < 0 or end < start:
        return 0
    block = body[start + len("<deleted_files>"):end]
    return len([line for line in block.splitlines() if line.strip()])


def _pick(pattern, text):
    """取第一个捕获组；没匹配到返回 None。"""
    match = re.search(pattern, text)
    return match.group(1).strip() if match else None


def _key_line_of(body):
    """正文首行已是要点行时返回它，否则 None。

    只认「单行 + 方括号 + 箭头」，避免把以 [ 开头的 JSON 数组误判成已裁过。
    """
    line = body.split("\n", 1)[0]
    if line.startswith("[") and line.endswith("]") and _KEY_MARK in line:
        return line
    return None


def _sample_lines(text, head, tail):
    """按行采样：保留头 head 行、尾 tail 行，中间折叠成一行提示。"""
    lines = text.splitlines()
    if head + tail >= len(lines):
        return text
    omitted = len(lines) - head - tail
    kept = lines[:head] if head else []
    marker = "  ... (省略 {} 行)".format(omitted)
    if tail:
        kept = kept + [marker] + lines[-tail:]
    else:
        kept.append(marker)
    return "\n".join(kept)


def _sample_chars(text, head, tail):
    """按字符采样，用于非行结构的长文本。"""
    if len(text) <= head + tail:
        return text
    # tail 为 0 时 text[-0:] 是全文，反而变长
    head_part = text[:head] if head else ""
    tail_part = text[-tail:] if tail else ""
    return "{}\n  ... (省略 {} 字符) ...\n{}".format(
        head_part, len(text) - len(head_part) - len(tail_part), tail_part)


def _sample_json(text):
    """JSON 数组只留前若干条；解析失败退回字符采样。"""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return _sample_chars(text, _JSON_HEAD_CHARS, _JSON_TAIL_CHARS)
    if isinstance(data, list) and len(data) > _JSON_KEEP_ITEMS:
        head = json.dumps(data[:_JSON_KEEP_ITEMS], ensure_ascii=False, indent=2)
        return "{}\n  ... (省略 {} 条)".format(head, len(data) - _JSON_KEEP_ITEMS)
    return _sample_chars(text, _JSON_HEAD_CHARS, _JSON_TAIL_CHARS)


def _has_reply(round_messages):
    """这一轮里有没有 assistant 或 tool——只有 user 的不算真轮。"""
    return any(
        isinstance(item, dict) and item.get("role") in ("assistant", "tool")
        for item in round_messages
    )


def is_env_meta(message, allow_unmarked=False):
    """识别环境消息；请求已去掉 ismeta 时，只接受完整的环境提醒外壳。"""
    if not isinstance(message, dict) or message.get("role") != "user":
        return False
    if message.get("is_compact_summary"):
        return False
    content = message.get("content")
    blocks = content if isinstance(content, list) else [content]
    for block in blocks:
        text = block.get("text") if isinstance(block, dict) else block
        if not isinstance(text, str) or "以下是当前系统环境信息" not in text:
            continue
        if message.get("ismeta"):
            return True
        if (allow_unmarked and len(blocks) == 1
                and text.strip().startswith("<system-reminder>\n以下是当前系统环境信息")
                and text.strip().endswith("</system-reminder>")):
            return True
    return False


def _is_head_message(message):
    """head 成员：开头的 system、环境信息，以及注入的元信息提示。

    提示是 ismeta 的 user 消息，落在轮里会顶掉首轮保护名额，把原始任务挤成可丢对象。
    摘要代表一段真实对话，仍算一轮；请求侧剥掉了 ismeta，环境信息靠外壳文本认。
    """
    role = message.get("role")
    if role == "system":
        return True
    if role != "user" or message.get("is_compact_summary"):
        return False
    return bool(message.get("ismeta")) or is_env_meta(message, allow_unmarked=True)


def _split_rounds(messages):
    """按 user 消息切轮。

    返回 (head, rounds)：开头的 system 和元信息消息单独保留，不占真实首轮名额。

    没有 assistant 回应的"轮"并入前一轮：注入的动态提醒、待发图片说明都是
    跟在 assistant 后面的 user 消息，不合并的话尾部保底会去保护它们，
    把当前正在做的事挤成可丢对象。
    """
    head = []
    index = 0
    while index < len(messages):
        message = messages[index]
        if not isinstance(message, dict) or not _is_head_message(message):
            break
        head.append(message)
        index += 1
    rounds = []
    current = []
    for message in messages[index:]:
        if isinstance(message, dict) and message.get("role") == "user":
            if current:
                rounds.append(current)
            current = [message]
        else:
            current.append(message)
    if current:
        rounds.append(current)

    merged = []
    for current in rounds:
        if merged and not _has_reply(current):
            merged[-1].extend(current)
        else:
            merged.append(current)
    return head, merged


class ToolResultCutter:
    """按工具语义把单条工具结果压成「要点行 + 采样正文」，保留 XML 外壳。"""

    # 族 -> (阈值 token, 成功采样(头行, 尾行), 失败采样(头行, 尾行))
    # 失败留得比成功多：成功的输出大半是噪音，失败的那几行就是全部价值。
    # 一个族对应一种真实产出形状，而不是一种"工具类别"。
    FAMILY_RULES = {
        "command": (600, (3, 10), (0, 30)),
        "read": (600, (20, 10), (0, 20)),
        "write": (300, (10, 5), (0, 20)),
        "search": (600, (10, 0), (0, 20)),
        "glob": (600, (10, 0), (0, 20)),
        "listing": (600, (20, 0), (0, 20)),
        "panel": (1200, None, None),
        "web": (1200, None, None),
        "webcheck": (1200, (25, 5), (25, 5)),
    }

    TOOL_FAMILY = {
        "Bash": "command",
        "ReadOnlyBash": "command",
        "BashStatus": "command",
        "BashStop": "command",
        "Read": "read",
        "Write": "write",
        "Edit": "write",
        "DeleteFile": "write",
        "Grep": "search",
        "Glob": "glob",
        "LS": "listing",
        "SiteList": "panel",
        "SiteGetConfig": "panel",
        "SiteLogs": "panel",
        "SiteTraffic": "panel",
        "TrafficAnalysis": "panel",
        "DatabaseList": "panel",
        "ServerIP": "panel",
        "WebFetch": "web",
        "WebCheck": "webcheck",
    }

    # 结论本身就是价值（子代理），或结果天然很短，都不裁。
    KEEP_INTACT = frozenset((
        "SubAgent", "ToolSearch", "TodoRead", "TodoWrite",
        "SiteCreate", "SiteDelete",
    ))

    def _parse(self, text):
        """解析工具结果外壳；不属于可压对象时返回 None。"""
        if not isinstance(text, str) or len(text) < _MIN_CUT_CHARS:
            return None
        name_match = _TOOL_NAME_RE.search(text)
        status_match = _TOOL_STATUS_RE.search(text)
        spans = _locate_body(text)
        if not (name_match and status_match and spans):
            return None
        tool = name_match.group(1).strip()
        if tool in self.KEEP_INTACT:
            return None
        family = self.TOOL_FAMILY.get(tool)
        if family is None:
            return None
        body = text[spans[0]:spans[1]].strip("\n")
        return {
            "tool": tool,
            "status": status_match.group(1).strip(),
            "family": family,
            "body": body,
            "spans": spans,
            "key_only": _key_line_of(body) is not None,
        }

    def _too_big(self, info):
        """正文是否已达该族的裁剪阈值。已裁过的结果永远算超限。"""
        if info["key_only"]:
            return True
        return estimate_text_tokens(info["body"]) > self.FAMILY_RULES[info["family"]][0]

    def can_cut(self, text):
        """这条结果是否属于可压对象（有外壳、工具已登记、已裁过或超阈值）。"""
        info = self._parse(text)
        return info is not None and self._too_big(info)

    def cut_one(self, text):
        """压成「要点行 + 采样正文」；不满足条件时原样返回。"""
        info = self._parse(text)
        if info is None or info["key_only"] or not self._too_big(info):
            return text
        sample = self._sample(info)
        # 采样后仍超阈值（单条过长）时只留要点行，保证这一层真的减重。
        if sample and estimate_text_tokens(sample) > self.FAMILY_RULES[info["family"]][0]:
            sample = ""
        return self._rebuild(text, info, sample)

    def shorten(self, text):
        """压到只剩要点行；不满足条件时原样返回。

        单独调用时输入可能从未被 cut 过，所以这里会先补一次要点行提取。
        """
        info = self._parse(text)
        if info is None or not self._too_big(info):
            return text
        return self._rebuild(text, info, "")

    def _rebuild(self, text, info, sample):
        # 已是要点行的直接沿用，不再从正文重新提取——否则二次压缩会丢掉字段
        key_line = _key_line_of(info["body"]) or self._key_line(info)
        trimmed = "{}\n{}".format(key_line, sample) if sample else key_line
        start, end = info["spans"]
        return text[:start] + "\n" + trimmed + "\n" + text[end:]

    def _key_line(self, info):
        """要点行：[工具→状态, 关键指标...]，必须带"去哪拿全文"的线索。"""
        family = info["family"]
        body = info["body"]
        parts = ["{}→{}".format(info["tool"], info["status"])]
        if family == "command":
            state = _pick(r"命令状态:\s*([^\n]+)", body)
            code = _pick(r"退出码:\s*(\S+)", body)
            snapshot = _pick(r"完整输出快照:\s*(\S+)", body)
            if state:
                parts.append(state)
            if code:
                parts.append("退出码={}".format(code))
            if snapshot:
                parts.append("快照={}".format(snapshot))
            if "输出已截断" in body:
                parts.append("已截断")
        elif family == "read":
            path = _pick(r"<path>([^<]*)</path>", body)
            kind = _pick(r"<type>([^<]*)</type>", body)
            shown = _pick(r"Showing lines (\d+-\d+)", body)
            total_lines = _pick(r"total (\d+) lines", body)
            # 目录列举的三种 footer，只有最后一种含 total 字样
            entries = (_pick(r"Showing \d+ of (\d+) entries", body)
                       or _pick(r"\((\d+) entries\)", body)
                       or _pick(r"total (\d+) entries", body))
            offset = _pick(r"Use offset=(\d+) to continue", body)
            if path:
                parts.append("path={}".format(path))
            if kind:
                parts.append(kind)
            if shown:
                parts.append("已读 {} 行".format(shown))
            if total_lines:
                parts.append("共 {} 行".format(total_lines))
            if entries:
                parts.append("共 {} 条目".format(entries))
            if offset:
                parts.append("续读 offset={}".format(offset))
        elif family == "write":
            path = _pick(r"file:\s*(\S+)", body) or _pick(r"file `([^`]*)`", body)
            if path:
                parts.append("path={}".format(path))
            added, removed = _diff_counts(body)
            if added or removed:
                parts.append("diff +{}/-{}".format(added, removed))
            deleted = _deleted_count(body)
            if deleted:
                parts.append("删除 {} 项".format(deleted))
        elif family == "search":
            found = _pick(r"Found (?:at least )?(\d+) (?:matches|files)", body)
            shown_head = _pick(r"showing first (\d+)", body)
            if found:
                parts.append("命中 {}".format(found))
            if shown_head:
                parts.append("已展示前 {}".format(shown_head))
            if "Search incomplete" in body:
                parts.append("搜索不完整")
        elif family == "glob":
            total = _pick(r"showing first \d+ of (\d+) files", body)
            if total:
                parts.append("共 {} 个文件".format(total))
            if "(Results are truncated" in body:
                parts.append("已截断")
        elif family == "listing":
            lines = [line for line in body.splitlines() if line.strip()]
            if lines:
                parts.append(lines[0])
            if len(lines) > 1:
                parts.append("列出 {} 项".format(len(lines) - 1))
        elif family == "panel":
            hint = self._json_hint(body)
            if hint:
                parts.append(hint)
        elif family == "web":
            # WebFetch 的成功返回就是网页原文，没有 url 字段，退而保留首行
            first = _first_line(body)
            if first:
                parts.append(first[:80])
        elif family == "webcheck":
            target = _pick(r"target:\s*(\S+)", body)
            execution = _pick(r"check_execution:\s*(\S+)", body)
            if target:
                parts.append("target={}".format(target[:80]))
            if execution:
                parts.append(execution)
        return "[{}]".format(", ".join(parts))

    @staticmethod
    def _json_hint(body):
        """从 JSON 里取规模提示；形状不认识时返回 None。

        面板工具返回形状不统一：裸数组（DatabaseList）、带分页字段的 dict
        （SiteList 的 sites 只是当页，总数在 total）。直接 len(dict) 数的是
        key 个数——"120 个站点"会报成"5 条"，比不报更糟。
        """
        try:
            data = json.loads(body)
        except (TypeError, ValueError):
            return None
        if isinstance(data, list):
            return "{} 条".format(len(data))
        if not isinstance(data, dict):
            return None
        total = data.get("total")
        if isinstance(total, int) and not isinstance(total, bool):
            return "总数={}".format(total)
        return None

    def _sample(self, info):
        family = info["family"]
        rule = self.FAMILY_RULES[family]
        if family == "panel":
            return _sample_json(info["body"])
        if family == "web":
            return _sample_chars(info["body"], _WEB_HEAD_CHARS, _WEB_TAIL_CHARS)
        payload = self._inner(family, info["body"])
        head, tail = rule[1] if info["status"] == "done" else rule[2]
        return _sample_lines(payload, head, tail)

    @staticmethod
    def _inner(family, body):
        """取真正的正文内容，去掉已经进要点行的元信息行。

        与 _locate_body 同用 find/rfind：正文里出现字面量闭合标签时
        （cat 一个 XML、grep 命中该串），非贪婪匹配会提前收尾、吃掉采样。
        """
        for open_tag, close_tag in _INNER_TAGS.get(family, ()):
            start = body.find(open_tag)
            if start < 0:
                continue
            start += len(open_tag)
            end = body.rfind(close_tag)
            if end >= start:
                return body[start:end].strip("\n")
        return body


class ContextCutter:
    """逐级裁剪请求侧消息；输入不被修改。"""

    STAGE_ORDER = (STAGE_CUT, STAGE_SHORTEN, STAGE_DROP_ROUNDS)

    def __init__(self):
        self.tool_cutter = ToolResultCutter()

    def stage_names(self):
        """可用的层名，供调用方点名。"""
        return list(self.STAGE_ORDER)

    def cut(self, messages, budget_tokens):
        """逐级递进，压到预算内就停。"""
        return self._run(self.STAGE_ORDER, messages, budget_tokens)

    def apply_stage(self, name, messages, budget_tokens=None):
        """只跑指定的一层。drop_rounds 需要预算，缺省时不动。"""
        if name not in self.STAGE_ORDER:
            raise ValueError("未知的裁剪层: {}".format(name))
        return self._run((name,), messages, budget_tokens)

    def apply_checkpoint_stage(self, name, messages, budget_tokens=None,
                               char_limit=4096, source_path="", last_user_input=""):
        """Checkpoint 重试专用：预算已达标也执行，普通请求裁剪行为不变。"""
        before = estimate_message_tokens(messages)
        if name in (STAGE_CUT, STAGE_SHORTEN):
            trimmed, changed = self._apply(name, messages, None)
        elif name == "drop_tools":
            trimmed, changed = self._drop_tool_groups(messages, budget_tokens)
        elif name == "limit_text":
            trimmed, changed = self._limit_checkpoint_text(
                messages, char_limit, source_path, last_user_input)
        elif name == "archive_rounds" and source_path:
            # 极端多轮输入：提交前归档原文，首尾轮及已有 checkpoint 保留在上下文。
            protected = [m for m in messages
                         if m.get("is_compact_summary") or m.get("checkpoint_source_path")]
            rest = [m for m in messages
                    if not m.get("is_compact_summary") and not m.get("checkpoint_source_path")]
            rest_budget = (max(1, budget_tokens - estimate_message_tokens(protected))
                           if budget_tokens is not None else None)
            trimmed, changed = self._drop_rounds(rest, rest_budget)
            trimmed = protected + trimmed if changed else messages
        else:
            return {"messages": messages, "applied": [], "tokens_before": before,
                    "tokens_after": before, "success": False}
        after = estimate_message_tokens(trimmed)
        applied = [name] if changed and after < before else []
        return {"messages": trimmed if applied else messages, "applied": applied,
                "tokens_before": before, "tokens_after": after,
                "success": budget_tokens is None or after <= budget_tokens}

    def _drop_tool_groups(self, messages, budget_tokens):
        """只删旧工具交互，用户消息和助手的状态正文不随轮次删除。"""
        if budget_tokens is None:
            return messages, False
        groups = []
        for index, message in enumerate(messages):
            calls = message.get("tool_calls") if message.get("role") == "assistant" else None
            if not calls:
                continue
            names = [call.get("function", {}).get("name") for call in calls]
            groups.append((index, calls, any(name in self.tool_cutter.KEEP_INTACT for name in names)))
        # 最近三组和工具本身承载的任务结论保持完整。
        candidates = [item for item in groups[:-3] if not item[2]]
        if not candidates:
            return messages, False
        current = list(messages)
        removed_indexes = set()
        for index, calls, _ in candidates:
            # 只删本组紧随的整段结果，兼容重复或异常 ID，保留最近工具证据。
            end = index + 1
            while end < len(current) and current[end].get("role") == "tool":
                removed_indexes.add(end)
                end += 1
            if current[index].get("content"):
                current[index] = dict(current[index])
                current[index].pop("tool_calls", None)
                current[index].pop("reasoning_content", None)
            else:
                removed_indexes.add(index)
            trimmed = [m for i, m in enumerate(current) if i not in removed_indexes]
            if estimate_message_tokens(trimmed) <= budget_tokens:
                break
        return trimmed, True

    @staticmethod
    def _checkpoint_clip(text, char_limit, source_path):
        char_limit = max(0, char_limit)
        if not isinstance(text, str) or len(text) <= char_limit:
            return text
        marker = "\n[中间正文已精简{}]\n".format(
            "，完整原文见 " + source_path if source_path else "")
        marker = marker[:char_limit]
        available = char_limit - len(marker)
        head = (available + 1) // 2
        tail = available - head
        return text[:head] + marker + (text[-tail:] if tail else "")

    def _limit_checkpoint_text(self, messages, char_limit, source_path, last_user_input):
        """覆盖普通正文及 JSON 参数，不依赖工具名称或 XML 外壳。"""
        import copy

        current = copy.deepcopy(messages)
        latest = next((i for i in range(len(current) - 1, -1, -1)
                       if current[i].get("role") == "user"
                       and not current[i].get("ismeta")
                       and not current[i].get("is_compact_summary")), None)

        def clip_values(value):
            if isinstance(value, str):
                return self._checkpoint_clip(value, char_limit, source_path)
            if isinstance(value, list):
                return [clip_values(item) for item in value]
            if isinstance(value, dict):
                return {key: clip_values(item) for key, item in value.items()}
            return value

        for index, message in enumerate(current):
            content = message.get("content")
            if isinstance(content, str):
                message["content"] = self._checkpoint_clip(content, char_limit, source_path)
            elif isinstance(content, list):
                for block in content:
                    if (isinstance(block, dict) and block.get("type") == "text"
                            and isinstance(block.get("text"), str)):
                        block["text"] = self._checkpoint_clip(block.get("text"), char_limit, source_path)
                # 很多短 text block 合计也可能超长，按消息总量收敛。
                if content and all(isinstance(block, dict) and block.get("type") == "text"
                                   and isinstance(block.get("text"), str) for block in content):
                    text = "\n".join(block["text"] for block in content)
                    if len(text) > char_limit:
                        message["content"] = self._checkpoint_clip(text, char_limit, source_path)
            if index == latest and last_user_input and message.get("content") != messages[index].get("content"):
                message["content"] = last_user_input + (
                    "\n[完整用户输入见 {}]".format(source_path) if source_path else "")
                message["compact_last_user_input"] = last_user_input
            for call in message.get("tool_calls") or []:
                function = call.get("function", {})
                arguments = function.get("arguments")
                if not isinstance(arguments, str):
                    continue
                try:
                    parsed = json.loads(arguments)
                except (TypeError, ValueError):
                    function["arguments"] = self._checkpoint_clip(arguments, char_limit, source_path)
                else:
                    clipped = clip_values(parsed)
                    serialized = json.dumps(clipped, ensure_ascii=False, separators=(",", ":"))
                    if source_path and len(serialized) > char_limit:
                        # 巨大数组等不能靠单值限长缩小；历史参数改为明确的归档引用。
                        serialized = json.dumps({"checkpoint_source_path": source_path,
                                                 "checkpoint_note": "原始工具参数过长，按需回读完整原记录"},
                                                ensure_ascii=False)
                    if clipped != parsed or (source_path and len(serialized) < len(arguments)):
                        function["arguments"] = serialized
        return current, current != messages

    def _run(self, names, messages, budget_tokens):
        current = list(messages or [])
        before = after = estimate_message_tokens(current)
        applied = []
        stopped_at = None
        for name in names:
            if budget_tokens is not None and after <= budget_tokens:
                stopped_at = name
                break
            trimmed, changed = self._apply(name, current, budget_tokens)
            if not changed:
                continue
            current = trimmed
            after = estimate_message_tokens(current)
            applied.append(name)
        return {
            "messages": current,
            "success": budget_tokens is None or after <= budget_tokens,
            "tokens_before": before,
            "tokens_after": after,
            "applied": applied,
            "stopped_at": stopped_at,
        }

    def _apply(self, name, messages, budget_tokens):
        if name == STAGE_CUT:
            return self._cut_messages(messages)
        if name == STAGE_SHORTEN:
            return self._shorten_messages(messages)
        return self._drop_rounds(messages, budget_tokens)

    # ------------------------------------------------------------------
    # cut / shorten：只替换 text block，不改消息结构
    # ------------------------------------------------------------------
    def _rewrite(self, messages, rewrite, candidates=None):
        """用 rewrite 处理消息里的文本，返回 (新列表, 是否有改动)。

        content 是裸字符串时直接换掉整段；是 block 列表时只换 text block，
        图片等其它 block 原样带走。
        """
        result = list(messages)
        changed = False
        indexes = range(len(messages)) if candidates is None else candidates
        for index in indexes:
            message = result[index]
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, str):
                text = rewrite(content)
                if text != content:
                    result[index] = dict(message, content=text)
                    changed = True
                continue
            if not isinstance(content, list):
                continue
            blocks = []
            block_changed = False
            for block in content:
                if (isinstance(block, dict) and block.get("type") == "text"
                        and isinstance(block.get("text"), str)):
                    text = rewrite(block["text"])
                    if text != block["text"]:
                        block = dict(block, text=text)
                        block_changed = True
                blocks.append(block)
            if block_changed:
                result[index] = dict(message, content=blocks)
                changed = True
        return (result, changed) if changed else (messages, False)

    def _cut_messages(self, messages):
        return self._rewrite(messages, self.tool_cutter.cut_one)

    def _shorten_messages(self, messages):
        candidates = [
            index for index, message in enumerate(messages)
            if self._any_cuttable(message)
        ]
        if len(candidates) <= _SHORTEN_KEEP_RECENT:
            return (messages, False)
        # 只收敛更早的那些，最近 N 条保留完整
        return self._rewrite(
            messages, self.tool_cutter.shorten, candidates[:-_SHORTEN_KEEP_RECENT]
        )

    def _any_cuttable(self, message):
        """消息里是否有可裁的文本——范围必须与 _rewrite 一致，否则选出来却不改。"""
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str):
            return self.tool_cutter.can_cut(content)
        if not isinstance(content, list):
            return False
        return any(
            isinstance(block, dict) and block.get("type") == "text"
            and isinstance(block.get("text"), str)
            and self.tool_cutter.can_cut(block["text"])
            for block in content
        )

    # ------------------------------------------------------------------
    # drop_rounds：整轮消失，按预算删到够为止
    # ------------------------------------------------------------------
    def _drop_rounds(self, messages, budget_tokens):
        if budget_tokens is None:
            return (messages, False)
        need = estimate_message_tokens(messages) - budget_tokens
        if need <= 0:
            return (messages, False)
        # 已有提示合并计数，不能随所属轮一起被删掉或反复追加。
        previous_dropped = 0
        clean = []
        for message in messages:
            match = (re.fullmatch(r"\[中间 (\d+) 轮对话已因上下文长度被裁掉\]",
                                  message.get("content", ""))
                     if isinstance(message, dict) and message.get("role") == "system"
                     and isinstance(message.get("content"), str) else None)
            if match:
                previous_dropped += int(match.group(1))
            else:
                clean.append(message)
        head, rounds = _split_rounds(clean)
        if len(rounds) <= _DROP_MIN_ROUNDS:
            return (messages, False)
        stop = len(rounds) - _DROP_KEEP_TAIL_ROUNDS
        if stop <= _DROP_KEEP_HEAD_ROUNDS:
            return (messages, False)

        # 每次按包含提示的完整结果检查预算，提示本身也占 token。
        prefix = list(head)
        for round_messages in rounds[:_DROP_KEEP_HEAD_ROUNDS]:
            prefix.extend(round_messages)
        for end in range(_DROP_KEEP_HEAD_ROUNDS + 1, stop + 1):
            notice = {
                "role": "system",
                "content": "[中间 {} 轮对话已因上下文长度被裁掉]".format(
                    previous_dropped + end - _DROP_KEEP_HEAD_ROUNDS),
            }
            result = prefix + [notice]
            for round_messages in rounds[end:]:
                result.extend(round_messages)
            if estimate_message_tokens(result) <= budget_tokens:
                break
        # 提示本身也有成本：删小轮反而变重时回退，保证这一层只降不升
        if estimate_message_tokens(result) >= estimate_message_tokens(messages):
            return (messages, False)
        return (result, True)
