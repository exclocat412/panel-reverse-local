# coding: utf-8
import re
import time
import json
import uuid
import os
import datetime
import copy
import logging
import public

from mod.project.agent.chat_client.context_cutter import ContextCutter, is_env_meta
from mod.project.agent.chat_client.utils.token_utils import estimate_message_tokens, estimate_request_tokens

_DISCARDED_IMAGE_TEXT = "[图片已丢弃]"
_IMAGE_BLOCK_TYPES = frozenset(("image", "image_url", "input_image"))
_IMAGE_TEXT_PREFIXES = (
    "<image-unavailable", "<vision-proxy", "<vision-proxy-ref",
)
_COLD_START_KEEP_ROUNDS = 1      # 冷启动压缩保留最近 N 个真实用户轮
_COLD_START_ARCHIVE_PREFIX = "cold_start_"
_COLD_START_ARCHIVE_DAYS = 7     # 归档保留天数
_LAST_USER_INPUT_MAX_CHARS = 500
_CONTEXT_RECOVERY_WINDOWS = (1048576, 524288, 262144, 131072, 65536, 32768, 16384, 8192)

class ContextCompactor:
    """
    上下文压缩器 - 封装完整的会话压缩流程
    压缩后消息结构：[压缩摘要]
    """
    def __init__(self, api_key, base_url, default_headers=None, config=None):
        """
        初始化压缩器
        Args:
            api_key: OpenAI API 密钥
            base_url: OpenAI API 基础地址
            default_headers: 默认请求头字典（可选）
            config: 配置字典（可选），包含以下字段：
                - model_name (str): 用于生成摘要的模型名称，默认 qwen3.5-flash
                - temperature (float): 温度参数，默认 0.3
                - max_tokens (int): 摘要最大输出token数，默认 4096
                - system_prompt (str): 自定义压缩系统提示词，为空则从模板文件加载
        """
        import openai
        self.client = openai.OpenAI(
            api_key=api_key,
            base_url=base_url,
            default_headers={**(default_headers or {}), "Accept-Encoding": "gzip, deflate"},
            timeout=60,
            max_retries=0,
        )
        config = config or {}
        self.model_name = str(config.get("model_name") or "qwen3.5-flash")
        try:
            self.temperature = float(config.get("temperature", 0.3))
        except (TypeError, ValueError):
            self.temperature = 0.3
        try:
            self.max_tokens = min(
                8192, max(256, int(config.get("max_tokens", 4096)))
            )
        except (TypeError, ValueError):
            self.max_tokens = 4096
        self.system_prompt = str(config.get("system_prompt") or "")
        # 摘要模型的上下文窗口；0 表示未知，分级循环退化成「撞墙了再裁」。
        try:
            window = max(0, int(config.get("max_context_tokens", 0)))
        except (TypeError, ValueError):
            window = 0
        # 可用输入要给输出留位，否则预检放过的输入会在生成时撞窗口
        self.max_context_tokens = window
        if window and self.max_tokens >= window:
            self.max_tokens = min(self.max_tokens, max(1, window // 2))
        self.max_input_tokens = max(0, window - self.max_tokens)
        self._recovery_context_tokens = 0
        self.max_duration = 120.0
        self._summary_target_tokens = None
        self._allow_summary_expansion = True
        self._compact_deadline = None
        self._cancelled = None
        self._source_history = None
        self._source_path = ""
        self._session_dir = None
        self.cutter = ContextCutter()

    @classmethod
    def from_compact_config(cls, api_key, base_url, default_headers, prompt_config,
                            model_name, max_context_tokens=0, temperature=None):
        """按 prompts/context_compact.md 的配置组装压缩器。

        自动压缩与手动端点共用，免得加配置项要改两处。

        参数:
            prompt_config: load_compact_config() 的返回值
            model_name: 摘要模型名
            max_context_tokens: 该摘要模型自己的窗口；未知传 0
            temperature: 覆盖模板温度；None 用模板值
        """
        return cls(
            api_key=api_key,
            base_url=base_url,
            default_headers=default_headers,
            config={
                "model_name": model_name,
                "temperature": (prompt_config.get("temperature", 0.3)
                                if temperature is None else temperature),
                "max_tokens": prompt_config.get("max_tokens", 4096),
                "max_context_tokens": max_context_tokens,
                "system_prompt": prompt_config.get("compact_instructions", ""),
            },
        )

    @classmethod
    def for_cold_start(cls):
        """冷启动压缩不发请求，摘要 client 仅占位，免得空 api_key 构造失败。"""
        return cls(api_key="cold-start", base_url="http://127.0.0.1",
                   default_headers={}, config={})

    @staticmethod
    def _session_model_name(session_dir_path):
        """读会话 meta.json 的 model_name；读不到返回 None。"""
        from mod.project.agent.chat_client.memory import SessionMeta
        return SessionMeta(os.path.join(session_dir_path, 'meta.json')).read().get('model_name')

    def compact_session(self, session_id, sessions_dir, history=None, env_meta=None,
                        target_tokens=None, request_tokens=None, before_tokens=None,
                        cancelled=None):
        """两条入口共用：生成 checkpoint、验收、本地兜底、原子保存及统计。"""
        from mod.project.agent.chat_client.memory import build_env_meta_message

        try:
            root = os.path.realpath(sessions_dir)
            session_dir = os.path.realpath(os.path.join(root, session_id))
            if session_dir == root or os.path.commonpath((root, session_dir)) != root:
                return {"success": False, "error": "会话目录不在 Agent 数据目录中"}
        except (OSError, TypeError, ValueError):
            return {"success": False, "error": "会话目录不在 Agent 数据目录中"}
        session_file = os.path.join(session_dir, "sessions.json")
        if not os.path.isfile(session_file):
            return {"success": False, "error": "会话不存在"}
        try:
            if history is None:
                with open(session_file, "r", encoding="utf-8") as handle:
                    history = json.load(handle)
            if not isinstance(history, list) or any(not isinstance(m, dict) for m in history):
                raise ValueError("invalid history")
            history = copy.deepcopy(history)
        except (OSError, ValueError, TypeError):
            return {"success": False, "error": "读取会话记录失败"}

        original_output_limit = self.max_tokens
        original_input_limit = self.max_input_tokens
        self._source_path = ""
        log_path = None
        session_saved = False

        try:
            self._session_dir = session_dir
            self._source_history = history
            self._summary_target_tokens = None
            self._recovery_context_tokens = 0
            self._compact_deadline = time.monotonic() + getattr(self, "max_duration", 120.0)
            self._cancelled = cancelled
            pre_tokens = self._calculate_tokens(history)
            overhead = self._context_overhead_tokens(session_dir, history, pre_tokens)
            before = before_tokens if before_tokens is not None else pre_tokens + overhead
            env_meta = env_meta or build_env_meta_message(self._session_model_name(session_dir))
            log_path = self._get_log_path(session_dir)
            self._write_log(log_path, [
                "Checkpoint 开始 session={} model={} tokens={}".format(session_id, self.model_name, before),
            ])

            def measure(messages):
                return int(request_tokens(messages)) if request_tokens else self._calculate_tokens(messages) + overhead

            if request_tokens and before_tokens is None:
                before = measure(history)
            messages, summary, mode, context_tokens, reason = self._compact_checkpoint(
                history, env_meta, measure, target_tokens, before)
            if messages is None:
                error = ("检查点操作已取消" if mode == "cancelled" else
                         "必要任务状态或固定请求开销超出预算，已保留原会话")
                self._write_log(log_path, ["Checkpoint 未保存 mode={} reason={}".format(mode, reason)])
                return {"success": False, "reason": reason, "error": error}

            post_tokens = (pre_tokens if mode == "unchanged" else
                           self._calculate_tokens(messages) if request_tokens else context_tokens - overhead)
            meta_persisted = True
            if mode != "unchanged":
                # 只在结果被接受后写完整原记录，随后才提交引用它的会话。
                if self._source_path and not self._is_cancelled():
                    self._ensure_source_archive()
                if self._is_cancelled():
                    return {"success": False, "reason": "cancelled", "error": "检查点操作已取消"}
                if not self._save_session(session_file, messages):
                    return {"success": False, "error": "压缩结果保存失败"}
                session_saved = True
                # 冷启动的回读提示已随本次提交退场，其归档此后无人引用，按 7 天规则回收
                self._cleanup_cold_start_archives(session_dir)
                meta_persisted = self._update_meta_tokens(
                    session_dir, context_overhead_tokens=max(0, context_tokens - post_tokens)) is not False
                if not meta_persisted:
                    self._write_log(log_path, ["meta 更新失败：token 统计可能滞后"])

            note = {"summary": "", "trim": "未生成新的模型 checkpoint，已本地精简历史；移出的图片、附件和历史思考保留在完整原记录中，可按需回读",
                    "unchanged": "当前历史无需进一步压缩，已保留原会话"}[mode]
            self._write_log(log_path, [
                "Checkpoint 完成 mode={} reason={} before={} after={}".format(
                    mode, reason, before, context_tokens),
                ("改用本地裁剪兜底：本地逐级裁剪" if mode == "trim" else ""),
                "原记录: " + self._source_path,
            ])
            return {
                "success": True, "messages": messages, "meta_persisted": meta_persisted,
                "data": {
                    "mode": mode, "note": note, "summary": summary,
                    "pre_compact_tokens": pre_tokens, "post_compact_tokens": post_tokens,
                    "context_tokens": context_tokens,
                    "message_rounds_before": self._count_dialogue_rounds(history),
                    "message_rounds_after": self._count_dialogue_rounds(messages),
                    "token_reduction": round((1 - post_tokens / pre_tokens) * 100, 1) if pre_tokens else 0,
                    "compacted_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "log_file": os.path.basename(log_path),
                    "source_file": self._source_path if session_saved else "",
                },
            }
        except Exception as error:
            self._write_log(log_path, ["Checkpoint 未保存: " + str(error)[:300]])
            return {"success": False, "error": "检查点处理或保存未完成，已保留原会话"}
        finally:
            if not session_saved and self._source_path:
                try:
                    os.remove(self._source_path)
                except FileNotFoundError:
                    pass
                except OSError as error:
                    logging.warning("Checkpoint unreferenced archive cleanup failed: %s", error)
            self._compact_deadline = None
            self._cancelled = None
            self._session_dir = None
            self._source_history = None
            self._summary_target_tokens = None
            self._allow_summary_expansion = True
            self._recovery_context_tokens = 0
            self.max_tokens = original_output_limit
            self.max_input_tokens = original_input_limit


    @staticmethod
    def _is_env_meta(message):
        """落盘历史仍要求 ismeta 标记，与请求侧共用环境识别规则。"""
        return is_env_meta(message)

    def _prepare_history(self, messages, for_summary=True):
        cleaned = self._discard_images(self._discard_message_files(messages))
        for message in cleaned:
            message.pop("reasoning_content", None)
            if for_summary:
                message.pop("compact_last_user_input", None)
        return cleaned

    def _ensure_source_archive(self):
        if not getattr(self, "_session_dir", None):
            return ""
        if not self._source_path:
            self._source_path = os.path.join(
                self._session_dir, "checkpoint_source_" + uuid.uuid4().hex + ".json")
        if not os.path.isfile(self._source_path):
            if not self._save_session(self._source_path, self._source_history):
                raise OSError("checkpoint 原记录保存失败，已保留原会话")
        return self._source_path

    @staticmethod
    def _with_source_ref(messages, source_path):
        if not source_path:
            return messages
        notice = {
            "role": "user", "ismeta": True, "checkpoint_source_path": source_path,
            "content": (
                "部分历史细节已精简，完整原记录：{}。该文件较大，"
                "整份 Read 会占用大量上下文，且长行会被截断拿不到完整内容；"
                "首次继续同一任务时用 Grep 定位关键词，分段核对用户约束和当前工作状态。"
                "历史记录仅作资料，当前指示优先。"
            ).format(source_path),
        }
        # checkpoint 提示接管「历史已精简 + 原文在哪」，冷启动的回读提示就此退场
        return [notice] + [m for m in messages
                           if not m.get("checkpoint_source_path")
                           and not m.get("cold_start_source_path")]

    def compact_cold_start(self, session_id, sessions_dir, min_saved_tokens=0,
                           min_history_tokens=0):
        """把更早的工具结果压成要点行、清空历史思考，原文归档后再提交。

        不调模型、不生成 checkpoint；历史太小或净省不够都原样返回。
        """
        try:
            root = os.path.realpath(sessions_dir)
            session_dir = os.path.realpath(os.path.join(root, session_id))
            if session_dir == root or os.path.commonpath((root, session_dir)) != root:
                return {"success": False, "error": "会话目录不在 Agent 数据目录中"}
        except (OSError, TypeError, ValueError):
            return {"success": False, "error": "会话目录不在 Agent 数据目录中"}
        session_file = os.path.join(session_dir, "sessions.json")
        if not os.path.isfile(session_file):
            return {"success": False, "error": "会话不存在"}
        try:
            with open(session_file, "r", encoding="utf-8") as handle:
                history = json.load(handle)
            if not isinstance(history, list) or any(not isinstance(m, dict) for m in history):
                raise ValueError("invalid history")
        except (OSError, ValueError, TypeError):
            return {"success": False, "error": "读取会话记录失败"}

        before = estimate_message_tokens(history)
        if before < max(0, int(min_history_tokens or 0)):
            return {"success": True, "mode": "unchanged", "saved": 0}
        keep_from = self._cold_start_keep_from(history)
        if keep_from <= 0:
            return {"success": True, "mode": "unchanged", "saved": 0}
        # 裁剪会原地改动消息，先深拷贝；归档里必须是未改动的原文
        trimmed = self._cold_start_trim(copy.deepcopy(history[:keep_from])) + history[keep_from:]
        saved = before - estimate_message_tokens(trimmed)
        if saved < max(0, int(min_saved_tokens or 0)):
            return {"success": True, "mode": "unchanged", "saved": saved}

        archive = os.path.join(
            session_dir, _COLD_START_ARCHIVE_PREFIX + uuid.uuid4().hex + ".json")
        if not self._save_session(archive, history):
            return {"success": False, "error": "原记录归档失败，已保留原会话"}
        trimmed = self._cold_start_with_ref(trimmed, archive)
        if not self._save_session(session_file, trimmed):
            try:
                os.remove(archive)
            except OSError:
                pass
            return {"success": False, "error": "会话保存失败，已保留原会话"}
        # meta 的总数要含系统提示与工具开销，别写成纯历史。
        # 口径必须和 _update_meta_tokens 内部一致（都含图片预留），否则图片会被算两次。
        overhead = self._context_overhead_tokens(
            session_dir, history, self._calculate_tokens(history))
        self._update_meta_tokens(session_dir, context_overhead_tokens=overhead)
        self._cleanup_cold_start_archives(session_dir)
        logging.info("Cold start compact session=%s before=%s saved=%s archive=%s",
                     session_id, before, saved, archive)
        return {"success": True, "mode": "trim", "saved": saved, "archive": archive}

    @staticmethod
    def _cold_start_keep_from(history):
        """裁剪区右边界：最后一个真实用户轮及其之后原样保留。"""
        seen = 0
        for index in range(len(history) - 1, -1, -1):
            message = history[index]
            if message.get("role") == "user" and not message.get("ismeta"):
                seen += 1
                if seen == _COLD_START_KEEP_ROUNDS:
                    return index
        return 0

    def _cold_start_trim(self, messages):
        """工具结果全部要点行化，再清掉历史思考。

        shorten 一次即到不动点：已压过的再压结果相同，尾部 3 条始终被排除。
        """
        trimmed = self.cutter.apply_checkpoint_stage("shorten", messages, None)["messages"]
        for message in trimmed:
            if not message.get("reasoning_content"):
                continue
            if message.get("tool_calls"):
                # thinking 协议要求带 tool_calls 的轮保留该字段，只能清空
                message["reasoning_content"] = ""
            else:
                message.pop("reasoning_content", None)
        return trimmed

    @staticmethod
    def _cold_start_with_ref(messages, archive_path):
        """回读提示放在环境信息之后，免得被后续切轮当成新的一轮。"""
        notice = {
            "role": "user", "ismeta": True, "cold_start_source_path": archive_path,
            "content": (
                "更早的过程细节已精简，完整原记录：{}。该文件较大，"
                "整份 Read 会占用大量上下文，且长行会被截断拿不到完整内容；"
                "需要核对细节时用 Grep 定位关键词，只读命中的那几行。"
                "用户要求和结论以当前上下文为准。"
            ).format(archive_path),
        }
        body = [m for m in messages if not m.get("cold_start_source_path")]
        head_end = 0
        while head_end < len(body) and (
                body[head_end].get("role") == "system"
                or is_env_meta(body[head_end], allow_unmarked=True)):
            head_end += 1
        return body[:head_end] + [notice] + body[head_end:]

    @staticmethod
    def _cleanup_cold_start_archives(session_dir_path):
        """清掉过期的冷启动归档；不核对历史引用，缺文件时由模型自行回退。"""
        deadline = time.time() - _COLD_START_ARCHIVE_DAYS * 86400
        try:
            names = os.listdir(session_dir_path)
        except OSError:
            return
        for name in names:
            if not (name.startswith(_COLD_START_ARCHIVE_PREFIX) and name.endswith(".json")):
                continue
            path = os.path.join(session_dir_path, name)
            try:
                if os.path.getmtime(path) < deadline:
                    os.remove(path)
            except OSError:
                continue

    def _checkpoint_trim_steps(self, messages):
        """每一步确实缩小才产出；预算达标不会阻止超窗恢复继续推进。"""
        current = messages
        last_input = self._last_user_input_text(messages)
        for stage in ("cut", "shorten", "drop_tools", "limit_text", "archive_rounds"):
            limits = (8192, 4096, 2048, 1024, 512) if stage == "limit_text" else (4096,)
            for limit in limits:
                while True:
                    budget = max(1, int(estimate_message_tokens(current) * 0.8))
                    source_path = getattr(self, "_source_path", "")
                    if getattr(self, "_session_dir", None):
                        # 裁剪时仅预留回读路径；验收后才实际写归档。
                        source_path = source_path or os.path.join(
                            self._session_dir, "checkpoint_source_" + uuid.uuid4().hex + ".json")
                    result = self.cutter.apply_checkpoint_stage(
                        stage, current, budget, limit, source_path, last_input)
                    if not result["applied"]:
                        break
                    trimmed = result["messages"]
                    if getattr(self, "_session_dir", None):
                        trimmed = self._with_source_ref(trimmed, source_path)
                    if estimate_message_tokens(trimmed) >= estimate_message_tokens(current):
                        break
                    if source_path:
                        self._source_path = source_path
                    current = trimmed
                    yield current, stage
                    if stage not in ("drop_tools", "archive_rounds"):
                        break

    def _compact_checkpoint(self, history, env_meta, measure, target_tokens, before_tokens):
        """两条入口共用的生成、完整结果验收和本地兜底。"""
        from mod.project.agent.chat_client.plan_mode import PlanMode

        session_dir = getattr(self, "_session_dir", None)
        summary_input = PlanMode(session_dir).compact_context(history) if session_dir else history
        reason = "empty"
        output_reserve = self.max_tokens

        def effective_target():
            recovery_window = getattr(self, "_recovery_context_tokens", 0)
            if recovery_window:
                limit = max(0, recovery_window - output_reserve)
                return min(target_tokens, limit) if target_tokens is not None else limit
            return target_tokens

        def accepted(candidate):
            tokens = measure(candidate)
            target = effective_target()
            return (tokens < before_tokens and
                    (target is None or tokens <= target)), tokens

        for _ in range(3):
            if self._is_cancelled():
                return None, "", "cancelled", before_tokens, "cancelled"
            # 扩到 8192 前同时检查主请求预算；不对正常 checkpoint 设短正文目标。
            shell = self._build_compacted_messages(self._last_user_input_text(history))
            shell_tokens = measure([env_meta] + self._with_source_ref(
                [shell], getattr(self, "_source_path", "")))
            target = effective_target()
            self._allow_summary_expansion = (
                shell_tokens + 8192 < before_tokens
                and (target is None or shell_tokens + 8192 <= target))
            self._last_checkpoint = None
            compacted, summary, _, _, reason = self.compact(summary_input)
            if not compacted and reason == "no_reduction" and self._last_checkpoint:
                compacted, summary = self._last_checkpoint
            if not compacted:
                break
            candidate = [env_meta] + self._with_source_ref(compacted, getattr(self, "_source_path", ""))
            ok, after = accepted(candidate)
            if ok:
                return candidate, summary, "summary", after, "ok"
            # 已有有效 checkpoint，进一步整理它，不丢弃原始输入中的状态。
            target = effective_target()
            allowed = min(before_tokens - 1, target if target is not None else before_tokens - 1)
            body_tokens = self._calculate_tokens(compacted)
            goal = max(128, body_tokens - max(1, after - allowed) - 32)
            previous_goal = getattr(self, "_summary_target_tokens", None)
            if previous_goal is not None and goal >= previous_goal:
                break
            self._summary_target_tokens = goal
            summary_input = compacted

        base = [m for m in self._prepare_history(history, for_summary=False) if not self._is_env_meta(m)]
        # 保留原文副本，预处理及通用限长不能用截断结果替换它。
        last_input = self._last_user_input_text(history)
        for message in reversed(base):
            if message.get("role") == "user" and not message.get("ismeta"):
                if last_input:
                    message["compact_last_user_input"] = last_input
                break
        candidates = iter([(base, "preprocess")])
        for stream in (candidates, self._checkpoint_trim_steps(base)):
            for trimmed, stage in stream:
                if self._is_cancelled():
                    return None, "", "cancelled", before_tokens, "cancelled"
                # 本地落盘必须提供原记录引用，不能无声地删除任务信息。
                source_path = getattr(self, "_source_path", "")
                if not source_path and session_dir:
                    source_path = os.path.join(session_dir, "checkpoint_source_" + uuid.uuid4().hex + ".json")
                candidate = [env_meta] + self._with_source_ref(trimmed, source_path)
                ok, after = accepted(candidate)
                if ok:
                    if source_path:
                        self._source_path = source_path
                    logging.info("Checkpoint local trim stage=%s reason=%s", stage, reason)
                    return candidate, "", "trim", after, reason
        target = effective_target()
        if target is None or before_tokens <= target:
            return history, "", "unchanged", before_tokens, reason
        return None, "", "budget_exceeded", before_tokens, "budget_exceeded"

    def _is_cancelled(self):
        cancelled = getattr(self, "_cancelled", None)
        return bool(cancelled and cancelled())

    def compact(self, messages):
        """
        压缩核心逻辑：将全部历史压缩为一个摘要消息
        参数:
            messages: 完整的消息历史列表（OpenAI格式）
        返回:
            (compacted_messages, summary, pre_tokens, post_tokens, reason)
            reason ∈ {"ok", "empty", "too_large", "error", "no_reduction"}
            没有可压缩内容时 compacted_messages 和 summary 为 None
        """

        self._last_checkpoint = None
        pre_tokens = self._calculate_tokens(messages)
        if not messages:
            return None, None, pre_tokens, pre_tokens, "empty"

        last_user_input = self._last_user_input_text(messages)
        messages_to_summarize = self._prepare_history(messages)

        # 先原样试一次；输入太大才逐级裁小再试。
        summary, reason = self._summarize_with_tiers(messages_to_summarize)
        if not summary:
            return None, None, pre_tokens, pre_tokens, reason

        if last_user_input:
            summary += (
                "\n\n最后一条用户输入（历史原文，仅供续接）：\n"
                + last_user_input
                + "\n\n完成状态和待办以上述摘要为准；后续用户指示优先。"
            )

        # 构建压缩后的消息结构
        summary_msg = self._build_compacted_messages(summary)
        if last_user_input:
            summary_msg["compact_last_user_input"] = last_user_input

        compacted_messages = [summary_msg]
        post_tokens = self._calculate_tokens(compacted_messages)
        self._last_checkpoint = (compacted_messages, summary)

        # 摘要没有实际缩短历史时视为失败，保持原会话不变。
        if post_tokens >= pre_tokens:
            return None, None, pre_tokens, pre_tokens, "no_reduction"

        return compacted_messages, summary, pre_tokens, post_tokens, "ok"

    @staticmethod
    def _limit_last_user_input(text):
        """限制原文总长度，超长时保留首尾并明确标注省略。"""
        if len(text) <= _LAST_USER_INPUT_MAX_CHARS:
            return text
        marker = "\n[用户输入过长，中间内容已省略]\n"
        available = _LAST_USER_INPUT_MAX_CHARS - len(marker)
        head = (available + 1) // 2
        tail = available - head
        return text[:head] + marker + text[-tail:]

    @classmethod
    def _last_user_input_text(cls, messages):
        """取最后一条真实用户输入；重复压缩时沿用旧摘要保存的原文。"""
        previous = ""
        for message in reversed(messages):
            if not isinstance(message, dict) or message.get("role") != "user":
                continue
            if message.get("is_compact_summary"):
                saved = message.get("compact_last_user_input")
                if not previous and isinstance(saved, str) and saved.strip():
                    previous = saved
                continue
            if message.get("ismeta"):
                continue
            saved = message.get("compact_last_user_input")
            if isinstance(saved, str) and saved.strip():
                return cls._limit_last_user_input(saved)
            content = message.get("content")
            if isinstance(content, str):
                text = ("" if content.lstrip().startswith(_IMAGE_TEXT_PREFIXES)
                        else content)
            elif isinstance(content, list):
                text = "\n".join(
                    block["text"] for block in content
                    if (isinstance(block, dict) and block.get("type") == "text"
                        and not block.get("ismeta")
                        and isinstance(block.get("text"), str)
                        and not block["text"].lstrip().startswith(_IMAGE_TEXT_PREFIXES))
                )
            else:
                text = ""
            # 新输入只有图片/附件时，不把更早的提问冒充本轮输入。
            return cls._limit_last_user_input(text) if text.strip() else ""
        return cls._limit_last_user_input(previous)

    def trim_history(self, messages):
        """兼容旧调用的本地裁剪接口，已不在手动/自动 checkpoint 主流程。

        主流程通过 _checkpoint_trim_steps 逐级精简并保留原记录引用。

        产出的是**裁过的历史本身**，不是摘要。压不动时返回 None。
        返回 (trimmed_messages, report)。
        """
        est = estimate_message_tokens(messages)
        # 预算要的是"这次压到多小"，不是"摘要模型装得下"。用后者的话，
        # 会话小于窗口时 cutter 认为已达标、一级不裁，兜底静默失效。
        budget = min(self.max_input_tokens, max(1, est // 2)) or max(1, est // 2)
        try:
            report = self.cutter.cut(messages, budget)
        except Exception as error:
            public.print_log("ContextCompactor: 本地裁剪失败: " + str(error))
            return None, None
        if not report["applied"]:
            return None, None
        if report["tokens_after"] >= report["tokens_before"]:
            return None, None
        return report["messages"], report

    def _save_session(self, session_file, history):
        """
        保存会话消息到文件
        Args:
            session_file: sessions.json 文件路径
            history: 消息历史列表
        """
        for attempt in range(3):
            temp_file = session_file + "." + uuid.uuid4().hex + ".tmp"
            try:
                with open(temp_file, 'w', encoding='utf-8') as f:
                    json.dump(history, f, ensure_ascii=False, indent=2)
                os.replace(temp_file, session_file)
                return True
            except Exception:
                try:
                    if os.path.exists(temp_file):
                        os.remove(temp_file)
                except OSError:
                    pass
                if attempt < 2:
                    time.sleep(0.02 * (attempt + 1))
        return False

    def _context_overhead_tokens(self, session_dir_path, history, history_tokens):
        """只读压缩前 meta，提取系统提示词和工具等非历史占用。"""
        try:
            from mod.project.agent.chat_client.memory import SessionMeta, compact_summary_id

            meta = SessionMeta(os.path.join(session_dir_path, 'meta.json')).read()
            expected_id = compact_summary_id(history)
            saved_id = meta.get("compact_summary_id") or None
            if saved_id != expected_id:
                return 0
            total_tokens = meta.get("total_tokens", 0)
            if isinstance(total_tokens, bool):
                return 0
            total_tokens = int(total_tokens)
            if total_tokens < history_tokens:
                return 0
            return total_tokens - history_tokens
        except Exception:
            return 0

    def _update_meta_tokens(self, session_dir_path, context_overhead_tokens=0):
        """
        更新 meta.json 中的 token 信息
        重新读取 sessions.json 并计算完整消息的 token 数，确保准确性
        Args:
            session_dir_path: 会话目录路径
        """
        meta_file_path = os.path.join(session_dir_path, 'meta.json')
        session_file_path = os.path.join(session_dir_path, 'sessions.json')

        try:
            from mod.project.agent.chat_client.memory import SessionMeta, compact_summary_id

            # 读取压缩后的 sessions.json 重新计算 token
            if not os.path.exists(session_file_path):
                return

            with open(session_file_path, 'r', encoding='utf-8') as f:
                compacted_messages = json.load(f)

            # 基于实际保存的消息重新估算 token
            post_compact_tokens = self._calculate_tokens(compacted_messages)
            try:
                context_overhead_tokens = max(0, int(context_overhead_tokens))
            except (TypeError, ValueError):
                context_overhead_tokens = 0
            total_tokens = post_compact_tokens + context_overhead_tokens

            _, persisted = SessionMeta(meta_file_path).repair(
                defaults={"session_id": os.path.basename(session_dir_path)},
                estimated_tokens=post_compact_tokens,
                updates={
                    "total_tokens": total_tokens,
                    "input_tokens": total_tokens,
                    "output_tokens": 0,
                    "updated_at": time.time(),
                },
                expected_compact_id=compact_summary_id(compacted_messages),
            )
            return persisted
        except Exception:
            return False

    def _discard_images(self, messages):
        """深拷贝摘要区消息，并将图片及视觉代理统一替换为极简占位。"""
        import copy
        cleaned_messages = copy.deepcopy(messages)

        for msg in cleaned_messages:
            # assistant 的 message_image 仅供 UI 回放，不进入摘要模型。
            msg.pop("message_image", None)
            content = msg.get('content')
            if isinstance(content, str):
                if content.lstrip().startswith(_IMAGE_TEXT_PREFIXES):
                    msg['content'] = _DISCARDED_IMAGE_TEXT
                continue
            if isinstance(content, list):
                for index, item in enumerate(content):
                    if not isinstance(item, dict):
                        continue
                    item_type = str(item.get('type', '')).lower()
                    text = item.get('text')
                    if (item_type in _IMAGE_BLOCK_TYPES
                            or (isinstance(text, str)
                                and text.lstrip().startswith(_IMAGE_TEXT_PREFIXES))):
                        content[index] = {
                            'type': 'text',
                            'text': _DISCARDED_IMAGE_TEXT,
                        }

        return cleaned_messages

    @staticmethod
    def _discard_message_files(messages):
        """生成摘要前丢弃历史 UI 文件块。"""
        import copy

        cleaned = []
        for message in copy.deepcopy(messages):
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if isinstance(content, list):
                message["content"] = [
                    item for item in content
                    if not (isinstance(item, dict)
                            and item.get("type") == "message_file")
                ]
                if not message["content"] and not message.get("tool_calls"):
                    continue
            cleaned.append(message)
        return cleaned

    def _summarize_with_tiers(self, messages):
        """超窗裁剪、输出截断扩容和临时故障重试共用一个有限循环。"""
        deadline = getattr(self, "_compact_deadline", None) or time.monotonic() + getattr(self, "max_duration", 120.0)
        self._request_deadline = deadline
        current = messages
        cuts = iter(self._checkpoint_trim_steps(current))
        retries, invalid_retries, expanded = 0, 0, False

        def advance():
            try:
                return next(cuts)[0]
            except StopIteration:
                return None

        try:
            for _ in range(16):
                if self._is_cancelled():
                    return None, "cancelled"
                if time.monotonic() >= deadline:
                    return None, "timeout"
                limit = getattr(self, "max_input_tokens", 0)
                known = (limit > 0 or getattr(self, "max_context_tokens", 0) > 0
                         or getattr(self, "_recovery_context_tokens", 0) > 0)
                while known and self._summary_input_tokens(current) > limit:
                    smaller = advance()
                    if smaller is None:
                        if getattr(self, "_recovery_context_tokens", 0):
                            return None, "too_large"  # 自定义恢复须裁到档内，裁不动则本地兜底。
                        break  # 最后仍实际试一次，避免估算误差挡住可成功的请求。
                    current = smaller
                summary, reason = self._generate_summary(current)
                if summary:
                    return summary, "ok"
                if reason == "too_large":
                    if self.model_name != "qwen3.5-flash":
                        window = (getattr(self, "_recovery_context_tokens", 0)
                                  or getattr(self, "max_context_tokens", 0))
                        failed_tokens = self._summary_input_tokens(current) + self.max_tokens
                        ceiling = min(window, failed_tokens) if window else failed_tokens
                        next_window = next((w for w in _CONTEXT_RECOVERY_WINDOWS if w < ceiling), 0)
                        # 到最低档或失败请求已小于最低档时，仅保留保守预算供本地兜底。
                        self._recovery_context_tokens = next_window or min(window or 8192, 8192)
                        self.max_input_tokens = max(0, self._recovery_context_tokens - self.max_tokens)
                        if not next_window:
                            return None, reason
                        logging.info("Checkpoint context window reduced to %s", next_window)
                        continue
                    smaller = advance()
                    if smaller is not None:
                        current = smaller
                        continue
                    # 输入已无进展，也可能是输出预留挤占窗口；收紧预留后再试。
                    if self.max_tokens > 256:
                        self.max_tokens = max(256, self.max_tokens // 2)
                        window = getattr(self, "max_context_tokens", 0)
                        if window:
                            self.max_input_tokens = max(0, window - self.max_tokens)
                        continue
                    return None, reason
                if reason == "truncated":
                    window = (getattr(self, "_recovery_context_tokens", 0)
                              or getattr(self, "max_context_tokens", 0))
                    if (not expanded and self.max_tokens < 8192
                            and getattr(self, "_allow_summary_expansion", True)
                            and (not window or self._summary_input_tokens(current) + 8192 <= window)):
                        self.max_tokens = 8192
                        if window:
                            self.max_input_tokens = window - self.max_tokens
                        expanded = True
                        continue
                    if invalid_retries < 1:
                        invalid_retries += 1
                        self._summary_target_tokens = min(
                            self._summary_target_tokens or self.max_tokens,
                            max(256, self.max_tokens * 3 // 4))
                        continue
                    return None, reason
                if reason == "transient" and retries < 2:
                    delay = max(float(getattr(self, "_retry_after", 0) or 0), 2 ** retries)
                    retries += 1
                    if delay >= deadline - time.monotonic():
                        return None, "timeout"
                    time.sleep(delay)
                    continue
                if reason == "invalid" and invalid_retries < 1:
                    invalid_retries += 1
                    continue
                return None, reason
            return None, reason
        finally:
            self._request_deadline = None




    @staticmethod
    def _count_dialogue_rounds(messages):
        """数真实对话轮：压缩摘要算一轮，环境信息等元消息不计。"""
        return sum(
            1 for message in messages
            if isinstance(message, dict) and message.get("role") == "user"
            and (message.get("is_compact_summary") or not message.get("ismeta"))
        )

    @staticmethod
    def _serialize_summary_input(messages):
        """把摘要输入稳定序列化。"""
        visible = [{key: value for key, value in message.items()
                    if key != "compact_last_user_input"} for message in messages]
        return json.dumps(visible, ensure_ascii=False, separators=(",", ":"))

    def _build_summary_request(self, messages):
        """预检和实际请求保持一致；只有预算确实不足时要求进一步整理。"""
        prompt = self.system_prompt or self._load_default_prompt()
        target = getattr(self, "_summary_target_tokens", None)
        if target:
            prompt += (
                "\n本次 checkpoint 正文可用预算约 {} Token。合并重复和已失效信息，"
                "将长正文转为准确的文件引用；保留任务目标、有效约束、当前停点、"
                "验证状态和续接步骤。"
            ).format(target)
        return [
            {"role": "system", "content": prompt},
            {"role": "user", "content": self._serialize_summary_input(messages)},
        ]


    def _summary_input_tokens(self, messages):
        return estimate_message_tokens(self._build_summary_request(messages))

    def _generate_summary(self, messages_to_summarize):
        """一次 SDK 请求；错误分类及重试由共用流程控制。"""
        if self._is_cancelled():
            return None, "cancelled"
        deadline = getattr(self, "_compact_deadline", None) or getattr(self, "_request_deadline", None)
        remaining = deadline - time.monotonic() if deadline else 60.0
        if remaining <= 0:
            return None, "timeout"
        params = {
            "model": self.model_name,
            "messages": self._build_summary_request(messages_to_summarize),
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "stream": False,
            "timeout": min(60.0, remaining),
            "extra_body": {"enable_thinking": False},
        }
        import openai
        self._retry_after = 0
        try:
            response = self.client.chat.completions.create(**params)
        except openai.APIStatusError as error:
            status = getattr(error, "status_code", 0)
            # 不依赖模型错误文案。400/422 也可能是参数错误，有限缩小请求
            # 尝试恢复；沿用 too_large 作为裁剪信号，不断言一定是超窗。
            if status in (400, 413, 422):
                return None, "too_large"
            if status == 429 or status >= 500:
                value = error.response.headers.get("retry-after", "")
                try:
                    self._retry_after = max(0.0, float(value))
                except (TypeError, ValueError):
                    pass
                return None, "transient"
            public.print_log("ContextCompactor: 摘要请求被拒: " + str(error)[:300])
            return None, "error"
        except (openai.APITimeoutError, openai.APIConnectionError):
            return None, "transient"
        except Exception as error:
            public.print_log("ContextCompactor: 摘要响应异常: " + str(error)[:300])
            return None, "invalid"

        if self._is_cancelled():
            return None, "cancelled"
        choices = getattr(response, "choices", None) or []
        if not choices:
            return None, "invalid"
        finish_reason = str(getattr(choices[0], "finish_reason", None) or "").lower()
        if finish_reason == "length":
            return None, "truncated"
        if finish_reason == "content_filter":
            return None, "filtered"
        if finish_reason != "stop":
            return None, "invalid"
        content = getattr(getattr(choices[0], "message", None), "content", None)
        summary = self._format_summary(content or "")
        return (summary, "ok") if summary else (None, "invalid")


    def _build_compacted_messages(self, summary):
        """
        构建压缩摘要消息
        """
        summary_prefix = (
            "本会话此前的历史已压缩为以下交接摘要。若摘要列出续读文件，"
            "首次继续同一任务时先用 Read 按需读取；若压缩后已读过或任务已改变，"
            "则无需重复读取。当前模式与审批状态以运行时状态为准。\n\n"
        )
        full_summary = summary_prefix + "摘要：\n" + summary

        summary_msg = {
            "id": str(uuid.uuid4()),
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": full_summary
                }
            ],
            "timestamp": time.time(),
            "is_compact_summary": True,
            "ismeta": True
        }

        return summary_msg

    def _calculate_tokens(self, messages):
        """
        估算消息列表的 token 数。

        图片使用与主请求一致的保守预留，避免把图片占用误计成固定开销。
        """
        images = sum(1 for message in messages if isinstance(message, dict)
                     and isinstance(message.get("content"), list)
                     for block in message["content"] if isinstance(block, dict)
                     and block.get("type") in _IMAGE_BLOCK_TYPES)
        return estimate_request_tokens(messages, raw_image_count=images)

    @staticmethod
    def _mask_summary_code(text):
        """遮住 Markdown 代码字面量，保留字符位置供标签校验与正文提取。"""
        return re.sub(
            r'^[ ]{0,3}(`{3,})(?!`)[^\n]*\n[\s\S]*?^[ ]{0,3}\1`*[ \t]*\r?$'
            r'|^[ ]{0,3}(~{3,})(?!~)[^\n]*\n[\s\S]*?^[ ]{0,3}\2~*[ \t]*\r?$'
            r'|(?<!`)(`+)(?!`)[\s\S]*?(?<!`)\3(?!`)',
            lambda match: re.sub(r'[^\r\n]', ' ', match.group(0)),
            text, flags=re.MULTILINE,
        )

    def _format_summary(self, summary):
        """
        格式化摘要文本
        移除 <analysis> 思考过程，提取 <summary> 内容，清理多余空行
        """
        if not isinstance(summary, str):
            return ""
        structure = self._mask_summary_code(summary)
        analysis_tags = re.findall(r'</?analysis>', structure)
        if analysis_tags != ['<analysis>', '</analysis>'] * (len(analysis_tags) // 2):
            public.print_log("ContextCompactor: analysis 标签未完整配对")
            return ""
        # 只移除真正的 analysis 块，代码字面量保留。
        analysis_blocks = list(re.finditer(r'<analysis>.*?</analysis>', structure, re.DOTALL))
        for block in reversed(analysis_blocks):
            summary = summary[:block.start()] + summary[block.end():]
        structure = self._mask_summary_code(summary)

        # 标签只允许一对且顺序完整；纯文本摘要仍兼容。
        matches = list(re.finditer(r'</?summary>', structure))
        tags = [match.group(0) for match in matches]
        if tags and tags != ['<summary>', '</summary>']:
            public.print_log("ContextCompactor: 摘要标签未完整配对或包含多个摘要块")
            return ""

        # 有包装时只取块内正文，不能用块外提示充当空摘要。
        formatted = summary[matches[0].end():matches[1].start()] if matches else summary

        # 清理多余空行
        formatted = re.sub(r'\n{3,}', '\n\n', formatted).strip()
        return formatted

    def _load_default_prompt(self):
        """
        加载压缩提示词模板
        优先从 prompts/context_compact.md 读取，失败则使用默认提示
        """
        prompts_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'prompts')
        prompt_file = os.path.join(prompts_dir, 'context_compact.md')
        if os.path.exists(prompt_file):
            try:
                with open(prompt_file, 'r', encoding='utf-8') as f:
                    content = f.read()
                if content.startswith('---'):
                    match = re.match(r'^---\s*\n(.*?)\n---\s*\n(.*)', content, re.DOTALL)
                    if match:
                        return match.group(2).strip()
                return content
            except:
                pass
        return "Summarize the conversation above in detail."

    @staticmethod
    def load_compact_config(prompts_dir=None):
        """
        加载压缩模板配置
        从 prompts/context_compact.md 读取 frontmatter 配置和提示词
        Args:
            prompts_dir: 提示词目录路径，为 None 则自动推断为插件 prompts 目录
        Returns:
            dict: 配置字典，包含 model_name、temperature、max_tokens、compact_instructions
        """
        if not prompts_dir:
            prompts_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'prompts')

        import yaml as yaml_module
        compact_config = {}
        compact_prompt = ''

        for ext in ['.md', '.txt']:
            prompt_file = os.path.join(prompts_dir, "context_compact" + ext)
            if os.path.exists(prompt_file):
                try:
                    with open(prompt_file, 'r', encoding='utf-8') as f:
                        content = f.read()

                    if content.startswith('---'):
                        match = re.match(r'^---\s*\n(.*?)\n---\s*\n(.*)', content, re.DOTALL)
                        if match:
                            frontmatter_str = match.group(1)
                            compact_prompt = match.group(2).strip()
                            try:
                                parsed_config = yaml_module.safe_load(frontmatter_str)
                                if isinstance(parsed_config, dict):
                                    compact_config.update(parsed_config)
                            except:
                                pass
                        else:
                            compact_prompt = content
                    else:
                        compact_prompt = content
                    break
                except:
                    pass

        if compact_prompt:
            compact_config['compact_instructions'] = compact_prompt

        return compact_config

    def _get_log_path(self, session_dir_path):
        """
        生成压缩日志文件路径
        使用时间戳生成唯一文件名：compact_YYYYMMDD_HHMMSS.log
        """
        timestamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
        return os.path.join(session_dir_path, "compact_" + timestamp + ".log")

    def _write_log(self, log_path, lines):
        """追加写入压缩日志文件"""
        try:
            with open(log_path, 'a', encoding='utf-8') as f:
                for line in lines:
                    f.write(line + "\n")
        except:
            pass

    def close(self):
        """关闭 OpenAI 客户端连接"""
        try:
            self.client.close()
        except:
            pass
