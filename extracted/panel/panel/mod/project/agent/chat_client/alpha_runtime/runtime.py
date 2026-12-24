"""Alpha Runtime"""

import os
import re
import time
import uuid
from html import unescape


class AlphaRuntime:
    """封装项目发现、变更追踪、文件保护与上下文注入。"""

    def __init__(self, config=None, is_subagent=False, logger=None):
        """只建立 no-op 外壳；真正启用由 create 完成。"""
        self._config = dict(config) if isinstance(config, dict) else {}
        self._is_subagent = bool(is_subagent)
        self._logger = logger
        # 能力开关表示“组件已真实建立”。
        self._enabled = False
        # 内部组件只由 create 填充；None 即统一的降级状态。
        self._resolver = None
        self._store = None
        self._tracker = None

    @classmethod
    def disabled(cls):
        """返回共享安全语义的 no-op 门面。

        用于 Harness 关闭或 Agent 初始化中断；所有生命周期函数仍可
        调用，但不会产生项目状态 IO、文件保护或项目上下文注入。
        """
        return cls()

    @classmethod
    def create(cls, config, session_dir, is_subagent=False, logger=None):
        """按配置构造完整门面；基础组件失败则整体收紧为 no-op。

        只有主 Agent 的 observe/protect 模式会加载项目状态。
        """
        runtime = cls(config, is_subagent=is_subagent, logger=logger)
        mode = runtime._config.get("file_safety_mode")
        requested = (
            runtime._config.get("enabled") is True
            and mode in ("observe", "protect")
            and not runtime._is_subagent
        )
        if not requested:
            # off/SubAgent 必须保持休眠，不因创建门面产生额外 IO。
            return runtime

        try:
            # 延迟导入让关闭路径不承担 Alpha 内部依赖与初始化成本。
            from .context import ProjectContextResolver
            from .site_source import PanelSiteSource
            from .state import ChangeTracker, CodingStateStore

            runtime._resolver = ProjectContextResolver(site_source=PanelSiteSource())
            runtime._store = CodingStateStore(session_dir)
            runtime._tracker = ChangeTracker(runtime._resolver, runtime._store, mode=mode)
        except Exception as error:
            # Resolver/Store/Tracker 是同一事实闭环，缺一时不提供半套能力。
            runtime._log("init", error)
            return runtime

        # 三个基础组件全部建立后，门面才对外声明 enabled。
        runtime._enabled = True
        return runtime

    @property
    def enabled(self):
        """项目发现、状态存储和变更追踪闭环是否已可用。"""
        return self._enabled

    def _log(self, stage, error):
        """记录 Alpha 降级原因；日志系统自身失败不得影响主 Agent。"""
        try:
            if callable(self._logger):
                self._logger("alpha runtime {} degraded: {}".format(stage, error))
        except Exception:
            pass

    def filter_tools(self, tools):
        """沿用调用方的工具集合。"""
        return list(tools or [])

    def filter_model_tools(self, tools):
        """普通内置工具沿用 Agent 已筛选的集合。"""
        return list(tools or [])

    def begin_turn(self, user_input):
        """刷新本轮项目事实；项目快照按历史可见性去重。"""
        try:
            if self._tracker is not None:
                self._tracker.begin_turn()
        except Exception as error:
            self._log("turn_tracker", error)

        # 面板站点身份快照每个用户轮失效一次，首次访问时读取、轮内共享。
        # Bash 后清理的是 Tracker 项目发现缓存，不清理此站点快照。
        try:
            refresh = getattr(self._resolver, "begin_turn", None)
            if callable(refresh):
                refresh()
        except Exception as error:
            self._log("turn_context", error)

    def begin_tool_round(self):
        """建立一次模型工具轮边界，供并发发现按声明顺序确定 active。"""
        if self._tracker is None:
            return
        try:
            self._tracker.begin_tool_round()
        except Exception as error:
            self._log("tool_round", error)

    def before_tool(self, func_name, args, default_cwd=None, call_order=None):
        """建立一次工具调用所需的追踪与文件保护作用域。

        返回的三段 token 只供 ``blocked_result`` / ``after_tool`` 使用：
        第一段保留为 None；Tracker 记录执行前快照，FileSafety 在 protect 模式
        把本次目标交给底层
        文件工具。任一可选步骤失败时，普通工具仍按原路径执行；无法安全建立
        protect context 时则显式拒绝。
        """
        if self._tracker is None or func_name == "WebCheck":
            return (None, None, None)
        if func_name in ("BashStatus", "BashStop"):
            try:
                from ..tools.terminal import _CMD_MANAGER
                with _CMD_MANAGER.lock:
                    command = _CMD_MANAGER.commands.get(args.get("command_id"))
                # BashStatus 会领取并删除记录；保留引用供后置钩子读取最终状态。
                return (None, {"kind": "command_status", "command": command}, None)
            except Exception as error:
                self._log("command_status", error)
                return (None, None, None)
        try:
            # 命令发现只使用显式 cwd；默认目录由工具自身处理。
            actual_args = dict(args)
            tracker_token = self._tracker.before_tool(
                func_name, actual_args, call_order=call_order)
        except Exception as error:
            self._log("before_tool", error)
            tracker_token = None
            if (self._config.get("file_safety_mode") == "protect"
                    and func_name in ("Write", "Edit", "DeleteFile")):
                try:
                    tracker_token = self._tracker.protect_failure_token(
                        func_name, actual_args)
                except Exception as failure_error:
                    self._log("protect_failure", failure_error)

        safety_token = None
        targets = (
            tracker_token.get("protect_targets")
            if isinstance(tracker_token, dict) else None
        )
        if targets:
            try:
                from .file_safety import bind_file_safety
                safety_token = bind_file_safety(targets)
            except Exception as error:
                # protect 不能在安全上下文缺失时悄悄退回不受保护的写入。
                tracker_token.setdefault("protect_blocks", []).append({
                    "tool": func_name,
                    "reason": "safety_context_unavailable",
                })
                self._log("file_safety_bind", error)
        return (None, tracker_token, safety_token)

    def blocked_result(self, func_name, token):
        """把 Protect 预检阻断转换为标准工具错误；无阻断返回 None。

        Agent 在真正调用工具前执行本函数，因此被拒绝的 Write/Edit/DeleteFile
        不会触碰磁盘；observe 和普通工具始终返回 None。
        """
        tracker_token = (
            token[1] if isinstance(token, tuple) and len(token) > 1 else None)
        blocks = (
            tracker_token.get("protect_blocks")
            if isinstance(tracker_token, dict) else None
        )
        if not blocks:
            return None
        reasons = sorted({
            str(item.get("reason", "conflict")) for item in blocks
        })
        paths = list(dict.fromkeys(
            str(item["path"]) for item in blocks
            if isinstance(item, dict) and item.get("path")
        ))
        path_note = ""
        if paths:
            shown = paths[:20]
            path_note = " 待重新读取：{}。".format("；".join(shown))
            if len(paths) > len(shown):
                path_note += " 另有 {} 个目标未列出。".format(
                    len(paths) - len(shown))
        from ..tools.base import _xml_response
        if reasons == ["safety_context_unavailable"]:
            message = (
                "文件安全上下文暂不可用，本次操作未执行；"
                "请重新读取目标后重试，持续失败时应停止修改并说明原因。"
                + path_note
            )
        else:
            message = "文件安全保护拒绝本次操作：{}；请重新读取目标后重试。{}".format(
                ",".join(reasons), path_note)
        return _xml_response(func_name, "error", message)

    def after_tool(self, func_name, args, result, token):
        """释放短生命周期上下文，并让 Tracker 提交工具后的磁盘事实。

        无论工具成功、失败或被拒绝，Agent 都调用本函数。先解绑安全
        context，防止事实泄漏到下一工具；随后 Tracker 以实际结果判断是否增加
        change_seq。清理或记录失败只写降级日志，不覆盖原工具结果。
        """
        if isinstance(token, tuple):
            tracker_token = token[1] if len(token) > 1 else None
            safety_token = token[2] if len(token) > 2 else None
        else:
            tracker_token = safety_token = None

        if safety_token is not None:
            # 文件保护只对当前调用有效，必须先于后续工具释放。
            try:
                from .file_safety import unbind_file_safety
                unbind_file_safety(safety_token)
            except Exception as error:
                self._log("file_safety_unbind", error)
        if self._tracker is None:
            return
        if isinstance(tracker_token, dict) and tracker_token.get("kind") == "command_status":
            # 主动领取完成结果时也通知 Tracker，避免只依赖自动后台提醒。
            try:
                from ..tools.terminal import _CMD_MANAGER, bash_result
                with _CMD_MANAGER.lock:
                    command = tracker_token.get("command")
                    snapshot = ({key: command.get(key) for key in ("id", "status", "returncode")}
                                if isinstance(command, dict) and command.get("kind") != "external" else None)
                if snapshot and snapshot.get("status") in ("done", "stopped"):
                    self.on_command_finished(snapshot.get("id"), bash_result("Bash", snapshot))
            except Exception as error:
                self._log("command_status", error)
            return
        if tracker_token is None:
            return
        if (isinstance(tracker_token, dict)
                and tracker_token.get("kind") == "protect_failure"):
            return
        try:
            self._tracker.after_tool(func_name, args, result, tracker_token)
        except Exception as error:
            self._log("after_tool", error)
            return

    def on_command_finished(self, command_id, result):
        """接收原生 Bash 的完成通知；关闭或记录失败时保持 no-op。"""
        if self._tracker is None:
            return
        try:
            self._tracker.on_command_finished(command_id, result)
        except Exception as error:
            self._log("command_finished", error)

    @property
    def active_project_root(self):
        return self._tracker.active_project_root if self._tracker else None

    @property
    def active_project(self):
        """本轮 active 项目事实；未识别时 None。"""
        root = self.active_project_root
        return {"project_root": root} if root else None

    def _scan_injected_roots(self, history):
        """扫描历史中仍可见的项目运行上下文。"""
        roots = set()
        for message in history:
            if not isinstance(message, dict) or message.get('role') != 'user':
                continue
            content = message.get('content')
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict) or block.get('ismeta') is not True or block.get('type') != 'text':
                    continue
                text = block.get('text')
                if not isinstance(text, str):
                    continue
                match = re.fullmatch(r'<runtime_context root="([^"\r\n]+)">\n.*\n</runtime_context>', text, re.DOTALL)
                root = unescape(match.group(1)) if match else ''
                if not root or len(root) > 512 or not os.path.isabs(root) or re.search(r'[\x00-\x1f\x7f]', root):
                    continue
                try:
                    roots.add(os.path.normcase(os.path.realpath(root)))
                except (OSError, ValueError):
                    continue
        return roots

    def append_project_snapshot(self, messages, memory, build_messages):
        """首次发现时把项目快照作为独立隐藏上下文消息落盘；仅借用会话与重建入口，不持有 Agent。

        去重以“当前有效上下文可见”为准：注入消息被压缩/截断移出历史后，
        对应 root 不再视为已注入，后续再发现可重新注入。
        """
        if not self._enabled or self._is_subagent:
            return messages
        try:
            root = self.active_project_root
            if not root:
                return messages
            root_key = os.path.normcase(os.path.realpath(root))
            if root_key in self._scan_injected_roots(memory.history):
                return messages
            if not any(item.get('role') == 'user' and not item.get('ismeta')
                       for item in memory.history):
                return messages
            snapshot = self.project_snapshot()
            if not snapshot:
                return messages
            # 独立 role=user、整条 ismeta 的隐藏上下文，追加到本批工具结果之后（history 末尾）。
            memory.history.append({
                'id': str(uuid.uuid4()), 'timestamp': time.time(), 'role': 'user',
                'content': [{'type': 'text', 'text': snapshot, 'ismeta': True}],
                'ismeta': True, 'source': 'runtime', 'root': root_key,
            })
            messages = build_messages()
            if memory.save_session() is False:
                self._log('project_snapshot_save', 'save failed')
        except Exception as error:
            self._log('project_snapshot_append', type(error).__name__)
        return messages

    def project_snapshot(self):
        """返回首次发现的项目配置文本；读取失败仍可提供已确认的项目身份。"""
        root = self.active_project_root
        if not self._enabled or not root:
            return None
        facts = None
        try:
            site = self._resolver.resolve_site(root)
            if site:
                facts = self._resolver.site_source.project_facts(site, root)
        except Exception as error:
            self._log("project_facts", type(error).__name__)
        try:
            project = self._store.state.get("projects", {}).get(root)
        except Exception as error:
            self._log('project_state', type(error).__name__)
            project = None
        context = project.get('context', {}) if isinstance(project, dict) else {}
        context = context if isinstance(context, dict) else {}
        guide_paths = None
        try:
            from .context import discover_project_guides
            # 持久化 git_root 已由 Resolver 的 git_is_local 校验站点归属。
            guide_paths = discover_project_guides(root, context.get('git_root'))
        except Exception as error:
            self._log('project_guides', type(error).__name__)
        coding_facts = None
        if (context.get('project_type') == 'php'
                or not context.get('project_type')
                and isinstance(facts, dict) and facts.get('site_type') == 'PHP'):
            try:
                from .php_context import collect_php_facts
                coding_facts = collect_php_facts(root, context)
            except Exception as error:
                self._log('php_facts', type(error).__name__)
        try:
            from .evidence import build_project_snapshot
            return build_project_snapshot(root, project, facts, coding_facts, guide_paths=guide_paths)
        except Exception as error:
            self._log("project_snapshot", type(error).__name__)
            return None

    def coding_meta(self):
        """生成当前仍需处理的文件保护提示。"""
        if not self._enabled or self._tracker is None or self._store is None:
            return None
        root = self._tracker.active_project_root
        if not root:
            return None
        project = self._store.state.get("projects", {}).get(root)
        if not isinstance(project, dict):
            return None
        try:
            from .evidence import build_coding_meta
            return build_coding_meta(project)
        except Exception as error:
            self._log("coding_meta", error)
            return None

    @staticmethod
    def split_tool_result(result):
        """把工具结果拆为持久文本、Guard 文本和临时多模态块。

        普通工具字符串直接原样返回，不加载 Alpha 多模态模块；只有 WebCheck
        等结构化结果才延迟解析。这样截图只进入下一模型轮，不进入会话持久化
        或 ToolGuard 指纹，同时不改变现有字符串工具协议。
        """
        if isinstance(result, str):
            return result, result, []
        try:
            from .tool_result import split_tool_result
            return split_tool_result(result)
        except TypeError:
            raise
        except Exception as error:
            raise TypeError("invalid Alpha tool result: {}".format(error))
