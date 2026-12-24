"""Plan 会话的路径、工具边界和一次性审批状态。"""

import hashlib
import json
import logging
import os
import stat
import uuid

from .memory import SessionMeta


class PlanMode:
    """按会话管理 Plan 文件、工具权限和审批生命周期。"""

    BUILD_PROMPT = (
        "<agent_mode>BUILD</agent_mode>\n"
        "当前模式以此标记为准；历史中的模式信息仅代表当时状态。"
    )
    EXIT_TOOL = {
        "type": "function",
        "function": {
            "name": "ExitPlanMode",
            "description": (
                "实施类任务中，plan.md 已具备可执行方案、关键用户决策已明确时调用，请求实施审批；"
                "调用所在助手正文只写极简摘要，默认 1–2 句或最多 3 条短项；"
                "不得省略影响审批的范围、风险或待测项。"
                "普通问答、方案讨论及仅交付方案文件时不调用；调用本身不授权实施。"
            ),
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    }
    MAX_BYTES = 128 * 1024
    _REJECTION_HINT = (
        "本次调用未执行。若要实施，先完善 plan.md，再单独调用 ExitPlanMode 生成审批卡，"
        "用户批准后才能实施；仅在正文中请求同意无法完成审批。"
        "方案未达到可实施程度时，继续只读调查并补充对象、改法和验证；"
        "缺少关键决策时，向用户简短说明缺口并提问。问答或方案讨论可直接回答。"
    )
    _EXCLUDED_TOOLS = frozenset({"TodoWrite", "SubAgent", "Bash", "Artifact"})
    _CARD_STATUS = {"approve": "approved", "reject": "rejected",
                    "supersede": "superseded"}

    def __init__(self, session_dir, allowed_tools=()):
        self.session_dir = os.path.realpath(os.path.abspath(session_dir))
        self.meta_file = os.path.join(self.session_dir, "meta.json")
        self.meta = SessionMeta(self.meta_file)
        self.allowed_tools = frozenset(allowed_tools)

    @property
    def path(self):
        """服务端会话文件路径；拒绝符号链接和指向其他文件的硬链接。"""
        path = os.path.join(self.session_dir, "plan.md")
        if os.path.lexists(path):
            file_stat = os.lstat(path)
            if stat.S_ISLNK(file_stat.st_mode) or file_stat.st_nlink > 1:
                raise ValueError("plan.md 不能是链接文件")
        return path

    @property
    def system_prompt(self):
        return (
            "<agent_mode>PLAN</agent_mode>\n"
            "问答、审查、讨论和调查直接回答，不为模式本身生成计划或审批卡，也不反问是否切换模式。\n"
            "计划在 PLAN 期间反复修订，直到用户要求提交，或计划已完整到可直接实施。\n"
            "能自己查到的事实用只读手段查明，不问用户；可用只读命令和 explore 子 Agent。\n"
            "只把会实质改变结果的用户决策问透，一次一个（相关的一组可一次问完），工程细节自行决定。\n"
            "用户决策未定前：不猜默认值、不创建或修改 plan.md、不调用 ExitPlanMode。\n"
            "待测不替代用户决策——对象、范围、保留规则未定必须先问；\n"
            "无法只读确认的量测（磁盘、日志、性能）不假设，写成实施步骤并标注待测。\n"
            "计划只存在于 plan.md：首次 Write 创建，之后 Edit 修订、保留有效部分，被压缩后先 Read 再 Edit；\n"
            "不清空重写，不用日志替代计划。正文只给与文件一致的极简摘要，细节留在 plan.md。\n"
            "决策完备，按复杂度取舍：简单任务写清对象、改法与验证；复杂任务补验收标准、子系统改动、\n"
            "接口与数据流、边界与失败模式、测试与假设。非空、≤128 KiB。\n"
            "仅实施类任务在 plan.md 已具备可执行方案、关键用户决策已明确后，主动调用 ExitPlanMode；\n"
            "用户要求提交或实施时也须先满足上述条件；纯讨论、仅交付方案文件不提交审批。\n"
            "调用无参数、本轮唯一；审批摘要默认 1–2 句或最多 3 条短项，概括对象、改法与验证。\n"
            "不得省略影响审批的范围、风险或待测项；短句分段、条目留空行，不复述完整计划、过程或审批流程。\n"
            "提交成功后停轮交用户审批；可修复错误修正后重试。\n"
            "无法自行修复或相同原因持续失败时，简短说明阻塞，不得声称已提交。\n"
            "提交后不再改 plan.md——改动或后续普通消息都会使卡片失效。任何文字都不构成批准。\n"
            "批准后切实施模式，按已展示摘要实施并验证；被否决则改同一份 plan.md 再提交。\n"
            "会话计划文件绝对路径：{}。".format(json.dumps(self.path, ensure_ascii=False))
        )

    @staticmethod
    def parse_mode(value):
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.strip().lower() in ("true", "false"):
            return value.strip().lower() == "true"
        # raise ValueError("plan_mode 必须为 true 或 false")
        return False

    @classmethod
    def build_prompt(cls, memory):
        """仅在会话确实经历过 PLAN 后，给 BUILD 一句当前模式说明。"""
        return (cls.BUILD_PROMPT
                if memory.get_meta_value("plan_context_seen", False) is True else "")

    @staticmethod
    def checked_session_dir(data_path, sessions_dir, session_id):
        """拒绝客户端会话标识把文件定位到 Agent 数据目录之外。"""
        if (not isinstance(session_id, str) or not session_id
                or session_id in (".", "..")
                or "/" in session_id or "\\" in session_id):
            raise ValueError("无效的 session_id")
        root = os.path.realpath(os.path.abspath(data_path))
        try:
            directory = os.path.realpath(os.path.join(root, sessions_dir, session_id))
            within_root = os.path.commonpath((root, directory)) == root
        except (OSError, TypeError, ValueError):
            within_root = False
        if not within_root:
            raise ValueError("会话目录不在 Agent 数据目录中")
        return directory

    @classmethod
    def allowed_tool_ids(cls, enabled_tools, registry, disabled_tools=()):
        low = set(registry.get_tools_by_risk("low"))
        disabled = {str(name).lower() for name in disabled_tools}
        return [
            name for name in enabled_tools
            if name.lower() not in disabled
            and (name in low and name not in cls._EXCLUDED_TOOLS
                 or name in ("Write", "Edit"))
        ]

    def check_tool(self, name, args):
        """返回拒绝原因；None 表示可执行。必须在真实工具函数之前调用。"""
        def reject(reason):
            return "{}。{}".format(reason, self._REJECTION_HINT)

        if name == "ToolSearch":
            return None
        if name == "SubAgent":
            try:
                options = json.loads(args) if isinstance(args, str) else args
            except ValueError:
                options = None
            return (None if isinstance(options, dict) and options.get("subagent_type") == "explore"
                    else reject("Plan Mode 只允许 explore 子 Agent"))
        if name not in self.allowed_tools:
            return reject("Plan Mode 不允许使用工具 {}".format(name))
        if name not in ("Write", "Edit"):
            return None
        if isinstance(args, str):
            try:
                args = json.loads(args or "{}")
            except ValueError:
                return reject("Plan Mode 无法验证工具参数")
        supplied = args.get("file_path") if isinstance(args, dict) else None
        if not isinstance(supplied, str) or not os.path.isabs(supplied):
            return reject("Plan Mode 的 Write/Edit 只允许会话 plan.md 的绝对路径")
        try:
            expected = self.path
            if supplied != expected:
                return reject("Plan Mode 的 Write/Edit 只允许会话 plan.md")
            if os.path.realpath(supplied) != expected:
                return reject("Plan Mode 不允许通过符号链接操作 plan.md")
        except (OSError, ValueError):
            return reject("Plan Mode 无法确认 plan.md 的安全路径")
        return None

    def compact_context(self, messages):
        """只缩短送入摘要器的 plan.md 工具记录，不修改原始历史。"""
        expected_path = os.path.join(self.session_dir, "plan.md")
        compacted = []
        plan_calls = {}
        for message in messages:
            if message.get("role") != "assistant" or not message.get("tool_calls"):
                compacted.append(message)
                continue
            calls = []
            for call in message["tool_calls"]:
                function = call.get("function", {})
                name = function.get("name")
                if name not in ("Write", "Edit", "Read"):
                    calls.append(call)
                    continue
                try:
                    args = json.loads(function.get("arguments") or "{}")
                except (TypeError, ValueError):
                    calls.append(call)
                    continue
                if not isinstance(args, dict) or args.get("file_path") != expected_path:
                    calls.append(call)
                    continue
                call_id = call.get("id")
                if call_id:
                    plan_calls[call_id] = name
                if name in ("Write", "Edit"):
                    brief_args = {"file_path": expected_path}
                    if name == "Write":
                        brief_args["content"] = "[方案正文已写入文件；需要时重新 Read]"
                    else:
                        brief_args.update(old_string="[已省略]", new_string="[已省略]")
                    call = dict(call, function=dict(
                        function, arguments=json.dumps(brief_args, ensure_ascii=False)
                    ))
                calls.append(call)
            compacted.append(dict(message, tool_calls=calls))

        result = []
        for message in compacted:
            name = plan_calls.get(message.get("tool_call_id")) if message.get("role") == "tool" else None
            if name in ("Write", "Edit", "Read"):
                content = message.get("content", "")
                if isinstance(content, list):
                    content = "\n".join(block.get("text", "") for block in content
                                        if isinstance(block, dict))
                if "<toolcall_status>done</toolcall_status>" in str(content):
                    message = dict(message, content=(
                        "<tool><tool_name>{}</tool_name><toolcall_status>done</toolcall_status>"
                        "<toolcall_result>plan.md 已处理；需要正文时重新 Read。"
                        "</toolcall_result></tool>".format(name)
                    ))
            result.append(message)
        return result

    def read(self):
        path = self.path
        size = os.path.getsize(path)
        if size <= 0 or size > self.MAX_BYTES:
            raise ValueError("plan.md 必须非空且不超过 128 KiB")
        with open(path, "r", encoding="utf-8") as handle:
            content = handle.read(self.MAX_BYTES + 1)
        if not content.strip() or len(content.encode("utf-8")) > self.MAX_BYTES:
            raise ValueError("plan.md 必须非空且不超过 128 KiB")
        return content, hashlib.sha256(content.encode("utf-8")).hexdigest()

    @staticmethod
    def card(interaction_id=None):
        return {
            "type": "interaction",
            "id": interaction_id or "ia_" + uuid.uuid4().hex,
            "kind": "confirm",
            "name": "plan_exit",
            "title": "Plan 已准备完成",
            "actions": [
                {"id": "reject", "label": "继续修改"},
                {"id": "approve", "label": "批准并实施"},
            ],
        }

    @staticmethod
    def superseded_result():
        return {
            "name": "plan_exit", "action": "supersede",
            "instruction": (
                "本次普通消息已使上一张待审批卡失效，这不是批准。"
                "以当前模式和本次用户消息为准；旧方案不构成本次修改授权。"
            ),
        }

    def request_mode(self, raw_mode=None, interaction_id=None, action=None):
        """只预览本次模式；审批与普通消息的状态变更在会话锁内完成。"""
        if interaction_id or action:
            if not interaction_id or action not in ("approve", "reject"):
                raise ValueError("无效的 Plan 审批动作")
            return action == "reject"
        if raw_mode is not None:
            return self.parse_mode(raw_mode)
        return self.parse_mode(self.meta.read().get("plan_mode", True))

    def resolve_mode(self, raw_mode=None):
        """普通消息的传参优先于 meta；切换模式时保留现有 Plan 内容。"""
        def change(meta):
            previous = self.parse_mode(meta.get("plan_mode", True))
            requested = self.parse_mode(raw_mode) if raw_mode is not None else previous
            updates = {}
            if (not isinstance(meta.get("plan_mode"), bool)
                    or previous != requested or meta.get("pending_plan_interaction")):
                updates.update(plan_mode=requested, pending_plan_interaction=None)
            if requested and meta.get("plan_context_seen") is not True:
                updates["plan_context_seen"] = True
            return updates

        state = self.meta.update(change, defaults={"plan_mode": True})
        return state["plan_mode"]

    def begin_message(self, raw_mode, expected_mode, memory):
        """普通消息切换模式，并告知模型此前待审卡已失效。"""
        pending = self.meta.repair()[0].get("pending_plan_interaction")
        if self.resolve_mode(raw_mode) != expected_mode:
            raise ValueError("会话模式已变化，请重试")
        if isinstance(pending, dict) and pending.get("id"):
            self.mark_card(memory, pending["id"], "supersede")
            return self.superseded_result()
        return None

    def begin_interaction(self, interaction_id, action, feedback, memory):
        """消费审批，并把选中的按钮状态写回历史卡片。"""
        result = self.resolve_interaction(interaction_id, action, feedback)
        self.mark_card(memory, interaction_id, result["action"])
        return result

    def resolve_interaction(self, interaction_id, action, feedback=""):
        """消费当前待审卡；只把已验证的结果交给下一轮 Agent。"""
        if action not in ("approve", "reject") or not isinstance(interaction_id, str):
            raise ValueError("无效的 Plan 审批动作")
        if not isinstance(feedback, str) or len(feedback) > 20000:
            raise ValueError("修改意见格式错误或过长")

        def change(meta):
            pending = meta.get("pending_plan_interaction")
            if (meta.get("plan_mode") is not True
                    or not isinstance(pending, dict)
                    or pending.get("id") != interaction_id
                    or pending.get("kind") != "confirm"
                    or pending.get("name") != "plan_exit"):
                raise ValueError("Plan 审批已过期，请刷新会话")
            if action == "approve":
                _, digest = self.read()
                if digest != pending.get("plan_sha256"):
                    raise ValueError("Plan 内容已变化，请重新审阅")
            return {"plan_mode": action == "reject", "pending_plan_interaction": None}

        self.meta.update(change)
        return {
            "name": "plan_exit", "action": action,
            "feedback": feedback if action == "reject" else "",
            "instruction": ("按照已向用户展示并获批准的方案摘要实施并验证；"
                            "细节不足时按需读取 plan.md，不扩大批准范围。" if action == "approve"
                            else "按用户意见继续补充当前 plan.md；缺少关键决策时先向用户提问。"
                            "方案可实施后单独调用 ExitPlanMode 再次请求审批，批准前不实施。"),
        }

    def submit(self, memory, out_file, assistant_message_id):
        """发布同一个 plan.md，保存待审状态与卡片；失败时不返回卡片。"""
        content, digest = self.read()
        event = {"type": "message_file", "data": {
            "name": "plan.md", "path": self.path, "size": len(content.encode("utf-8")),
        }}
        if not out_file.persist(memory, assistant_message_id, [event], include_path=True):
            raise ValueError("Plan 文件消息保存失败，请稍后重试")
        card = self.card()

        def create_pending(meta):
            if meta.get("plan_mode") is not True or meta.get("pending_plan_interaction"):
                raise ValueError("当前会话不能重复发起 Plan 审批")
            return {"pending_plan_interaction": {
                "id": card["id"], "kind": "confirm", "name": "plan_exit",
                "plan_sha256": digest,
                "assistant_message_id": assistant_message_id,
            }}

        self.meta.update(create_pending)
        memory.history[-1]["plan_interaction"] = dict(card, status="pending")
        if not memory.save_session():
            logging.warning("Plan card history persistence failed: %s", self.session_dir)
        return event, card

    def submit_call(self, tool_calls, content, guard_state, stopped,
                    memory, out_file, assistant_message_id):
        """校验 ExitPlanMode 独占调用及摘要，再发布方案和审批卡。"""
        if (guard_state == "final" or stopped or len(tool_calls) != 1
                or next(iter(tool_calls.values())).get("function", {}).get("name")
                != "ExitPlanMode"):
            raise ValueError("ExitPlanMode 必须在 PLAN 中单独调用")
        if not content.strip():
            raise ValueError("请先在本次助手回复正文中概述方案，再调用 ExitPlanMode")
        call = next(iter(tool_calls.values()))
        args = json.loads(call.get("function", {}).get("arguments") or "{}")
        if args != {} or call.get("_over_limit"):
            raise ValueError("ExitPlanMode 不接受参数")
        return self.submit(memory, out_file, assistant_message_id)

    def mark_card(self, memory, interaction_id, action):
        """更新历史卡片展示状态；审批的真实状态仍以 meta 为准。"""
        status = self._CARD_STATUS[action]
        self._save_card_status(interaction_id, status)
        for message in reversed(memory.history):
            card = message.get("plan_interaction") if isinstance(message, dict) else None
            if isinstance(card, dict) and card.get("id") == interaction_id:
                card["status"] = status
                break

    def _save_card_status(self, interaction_id, status):
        path = os.path.join(self.session_dir, "sessions.json")
        try:
            with open(path, "r", encoding="utf-8") as handle:
                history = json.load(handle)
            for message in reversed(history):
                card = message.get("plan_interaction") if isinstance(message, dict) else None
                if isinstance(card, dict) and card.get("id") == interaction_id:
                    card["status"] = status
                    temp = path + "." + uuid.uuid4().hex + ".tmp"
                    try:
                        with open(temp, "w", encoding="utf-8") as handle:
                            json.dump(history, handle, ensure_ascii=False, indent=2)
                        os.replace(temp, path)
                    finally:
                        if os.path.exists(temp):
                            os.remove(temp)
                    return
        except Exception as error:
            logging.warning("Plan card history update failed: %s", error)

    @staticmethod
    def format_card(card, status=None):
        """历史展示只保留审批卡和已选择的按钮。"""
        card = dict(card)
        if status is not None:
            card["status"] = status
        selected = {"approved": "approve", "rejected": "reject"}.get(card.get("status"))
        if selected:
            card["actions"] = [action for action in card.get("actions", [])
                               if isinstance(action, dict) and action.get("id") == selected]
        elif card.get("status") == "superseded":
            card["actions"] = []
        return card

    def pending_card(self, pending, history):
        """从历史或已验证的当前文件恢复待审批卡片。"""
        if not isinstance(pending, dict) or pending.get("name") != "plan_exit":
            return None
        for message in reversed(history):
            card = message.get("plan_interaction") if isinstance(message, dict) else None
            if isinstance(card, dict) and card.get("id") == pending.get("id"):
                return self.format_card(card, status="pending")
        try:
            _, digest = self.read()
            if digest == pending.get("plan_sha256"):
                return dict(self.card(pending["id"]), status="pending")
        except (OSError, UnicodeError, ValueError, KeyError):
            pass
        return None
