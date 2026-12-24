# coding: utf-8

"""宝塔 AI 消费 MCP 插件 local 接口的轻量桥。"""


import hashlib
import hmac
import json
import os
import ssl
import time
import urllib.request


# 第一层入口过滤：/local/tools 拉取时拦截远端 MCP 专用基础工具，即使插件意外返回也不注入。
# 只含基础类；SKIP_TOOL_NAMES（tools/__init__.py）是第二层注册兜底（基础类 + 等效能力），本集合是其子集。
# 功能类工具不在此处拦截——靠同名互斥由插件顶替。
_LOCAL_BASIC_TOOL_IDS = frozenset({
    "Read", "Write", "Edit", "Glob", "Grep", "LS", "DeleteFile", "Upload",
    "Bash", "BashStatus", "BashStop", "ReadOnlyBash", "WebFetch", "WebSearch",
    # 版本偏差护栏：旧名拦截（详见 SKIP_TOOL_NAMES 注释）
    "RunCommand", "CheckCommandStatus", "StopCommand", "SearchReplace",
})

# 已知实现层错误的模型可见中性文案（§10.5）；业务失败原样透传，不在此映射。
_INTERNAL_ERROR_TEXTS = {
    "unauthorized": "工具调用失败：内部认证失败",
    "ip denied": "工具调用失败：服务暂时不可用",
    "rate limited": "工具调用失败：服务暂时不可用",
    "not found": "工具调用失败：服务暂时不可用",
}


def _panel_path():
    try:
        import public  # noqa
        return public.get_panel_path()
    except Exception:
        return "/www/server/panel"


def _log(msg):
    try:
        import public  # noqa
        public.print_log(msg)
    except Exception:
        pass


class BtMcpBridge:
    def __init__(self, panel_path=None):
        self.panel_path = panel_path or _panel_path()
        self.plugin_dir = os.path.join(self.panel_path, "plugin", "bt_agent_mcp")
        self.data_dir = os.path.join(self.plugin_dir, "data")
        self.secret_path = os.path.join(self.data_dir, "local_secret")
        self.config_path = os.path.join(self.data_dir, "config.json")
        self._tool_timeouts = {}

    def is_available(self):
        return os.path.isdir(self.plugin_dir) and os.path.isfile(self.secret_path)

    def skills_dir(self):
        path = os.path.join(self.plugin_dir, "Skills")
        return path if os.path.isdir(path) else None

    def refresh(self):
        """返回 list（成功，可能空）/ None（插件在但服务抖动，保留旧工具）/ []（插件不在，清旧）"""
        if not self.is_available():
            self._tool_timeouts = {}
            return []
        try:
            body = self._request("GET", "/local/tools", None, timeout=5)
        except Exception as exc:
            _log("bt_mcp_bridge /local/tools failed: %s" % exc)
            return None
        if not body.get("status"):
            _log("bt_mcp_bridge /local/tools denied: %s" % body.get("msg", ""))
            return None
        tools = []
        timeouts = {}
        for meta in body.get("data") or []:
            tool_id = str(meta.get("tool_id", ""))

            if not tool_id:
                _log("bt_mcp_bridge: 插件工具缺少 tool_id, 已跳过: %s" % meta)
                continue
            if tool_id in _LOCAL_BASIC_TOOL_IDS:
                # _log("bt_mcp_bridge: 插件基础工具仅供远端 MCP，已拦截: %s" % tool_id)
                continue
            meta = dict(meta)
            meta.pop("background", None)  # 命名统一后描述自带用法；仅防旧插件元数据泄漏进 Schema
            tmo = meta.pop("timeout", None)  # 同上：执行超时只进执行层，不进模型 Schema
            if isinstance(tmo, int):
                timeouts[tool_id] = tmo
            tools.append(meta)
        self._tool_timeouts = timeouts
        return tools

    def call_tool_id(self, tool_id, args):
        # tool_id 即 PascalCase 函数名（与插件约定 1:1），直接当响应标签用
        from .tools.base import _xml_response
        from .tools.terminal import _get_session_context
        # 会话上下文必须在任何 yield 点(HTTP)之前读取：工具并发为同线程 greenlet，
        # 共享 threading.local，HTTP 期间兄弟 greenlet 会覆写它，之后读到的是别人的会话
        session_ctx = _get_session_context()
        tmo = getattr(self, "_tool_timeouts", {}).get(tool_id)
        server_wait = tmo if tmo else self._default_timeout()  # 有声明尊重声明，未声明安全兜底
        wait = server_wait + 5  # 余量：服务端权威结论先到，桥超时仅兜底
        try:
            result = self._request(
                "POST", "/local/call",
                {"tool_id": tool_id, "args": args or {}},
                timeout=wait,
            )
        except Exception as exc:
            _log("bt_mcp_bridge call %s failed: %s" % (tool_id, exc))
            return _xml_response(tool_id, "error", "工具调用失败：服务暂时不可用")
        if not isinstance(result, dict):
            _log("bt_mcp_bridge call %s invalid response: %r" % (tool_id, result))
            return _xml_response(tool_id, "error", "工具返回了无效结果")
        neutral = _INTERNAL_ERROR_TEXTS.get(str(result.get("msg") or ""))
        if neutral is not None:
            _log("bt_mcp_bridge call %s internal error: %s" % (tool_id, result.get("msg")))
            return _xml_response(tool_id, "error", neutral)
        if self._is_bg_response(result):
            return self._adopt_bg_task(tool_id, result, session_ctx)
        status = "done" if result.get("status") is True else "error"
        return _xml_response(tool_id, status, json.dumps(result, ensure_ascii=False, indent=2))

    @staticmethod
    def _is_bg_response(result):
        """严格判定统一后台响应协议：不满足完整条件的普通结果一律不接管。"""
        data = result.get("data")
        return (result.get("status") is True
                and result.get("msg") == "running"
                and isinstance(data, dict)
                and data.get("status") == "running"
                and isinstance(data.get("task_id"), str)
                and bool(data["task_id"].strip()))

    def _adopt_bg_task(self, tool_id, result, session_ctx=None):
        """接管插件后台响应：注册 external 镜像生成原生 command_id，丢弃原始响应。"""
        from .tools.base import _xml_response
        from .tools.terminal import BACKGROUND_TASK_NOTICE, _CMD_MANAGER
        task_id = result["data"]["task_id"].strip()
        session_id, sessions_dir = session_ctx or (None, None)
        cmd_id = _CMD_MANAGER.add_external(
            tool_id,
            self._make_task_poll(tool_id, task_id),
            stop=self._make_task_stop(task_id),
            session_id=session_id,
            sessions_dir=sessions_dir,
            remote_id=task_id,  # 仅内存诊断（无去重语义）
        )
        _log("bt_mcp_bridge adopted bg task: tool=%s remote=%s command_id=%s"
             % (tool_id, task_id, cmd_id))
        running = "任务已进入后台。{}\n<command_id>{}</command_id>".format(BACKGROUND_TASK_NOTICE, cmd_id)
        return _xml_response(tool_id, "running", running)

    def _make_task_poll(self, tool_name, remote_task_id):
        """构造 external 任务的 poll 回调：调内部 task.status，整形为 watcher 契约。"""
        def poll():
            res = self._request(
                "POST", "/local/call",
                {"op": "task.status", "args": {"task_id": remote_task_id}},
                timeout=15,
            )
            if not isinstance(res, dict):
                raise ValueError("task.status invalid response")
            if res.get("status") is not True:
                if res.get("msg") == "task_not_found":
                    from .tools.base import _xml_response
                    return {"msg": "task_not_found", "status": "done",
                            "tool_result": _xml_response(
                                tool_name, "error", "后台任务状态已丢失或已过期")}
                raise ValueError("task.status failed: %s" % res.get("msg"))
            data = res.get("data")
            if not isinstance(data, dict) or data.get("status") == "running":
                return {"msg": "running"}
            return self._shape_task_final(tool_name, data)
        return poll

    def _make_task_stop(self, remote_task_id):
        """构造 external 任务的 stop 回调：调内部 task.stop，最终状态由后续 task.status 观察。"""
        def stop_cb():
            try:
                self._request(
                    "POST", "/local/call",
                    {"op": "task.stop", "args": {"task_id": remote_task_id}},
                    timeout=15,
                )
            except Exception as exc:
                _log("bt_mcp_bridge task.stop %s failed: %s" % (remote_task_id, exc))
        return stop_cb

    @staticmethod
    def _shape_task_final(tool_name, data):
        """把插件任务终态快照整形为原工具最终结果：区分函数/子进程任务，剔除插件 task_id。"""
        from .tools.base import _xml_response
        st = str(data.get("status") or "done")
        manager_status = "stopped" if st == "stopped" else "done"
        if "exit_code" in data or "stdout" in data:
            # 子进程任务：保留 stdout/stderr/exit_code/duration，非零退出不包装成成功
            body = {
                "exit_code": data.get("exit_code"),
                "stdout": data.get("stdout") or "",
                "stderr": data.get("stderr") or "",
                "duration": data.get("duration"),
            }
            if data.get("truncated"):
                body["truncated"] = True
            if st == "timeout":
                body["timed_out"] = True
            ok = st == "done" and data.get("exit_code") == 0
            head = "后台任务已完成，输出结果：\n\n" if ok else ""
            return {"msg": st, "status": manager_status,
                    "tool_result": _xml_response(
                        tool_name, "done" if ok else "error",
                        head + json.dumps(body, ensure_ascii=False))}
        if st == "done":
            # 函数任务：data.result 即业务结果；显式完成宣告让模型明确感知唤醒（对齐原生"命令已完成"文案）
            return {"msg": "done", "status": "done",
                    "tool_result": _xml_response(
                        tool_name, "done",
                        "后台任务已完成，业务结果：\n\n" + json.dumps(data.get("result"), ensure_ascii=False, indent=2))}
        # error / timeout / stopped（函数任务软停止带 note）
        default_text = {"error": "任务执行失败", "timeout": "任务超时",
                        "stopped": "任务已被停止"}.get(st, "任务异常结束")
        text = "；".join(x for x in (str(data.get("error") or ""), str(data.get("note") or "")) if x) \
            or default_text
        return {"msg": st, "status": manager_status,
                "tool_result": _xml_response(tool_name, "error", text)}

    def _path_prefix(self):
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                return str((json.load(f).get("server") or {}).get("path_prefix") or "")
        except Exception:
            return ""

    def _url(self, path):
        return "{}://127.0.0.1:{}{}".format(self._scheme(), self._port(), path)

    def _scheme(self):
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                tls = (json.load(f).get("server") or {}).get("tls") or {}
            return "https" if tls.get("cert_file") and tls.get("key_file") else "http"
        except Exception:
            return "http"

    def _port(self):
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                return int((json.load(f).get("server") or {}).get("port") or 8765)
        except Exception:
            return 8765

    def _default_timeout(self):
        """服务端默认超时(server.default_timeout)，未声明 timeout 的工具以此兜底。"""
        try:
            with open(getattr(self, "config_path", "") or "", "r", encoding="utf-8") as f:
                return int((json.load(f).get("server") or {}).get("default_timeout") or 40)
        except Exception:
            return 40

    def _secret(self):
        with open(self.secret_path, "r", encoding="utf-8") as f:
            return f.read().strip()

    def _request(self, method, path, payload, timeout):
        path_prefix = self._path_prefix()
        if not path_prefix:
            raise RuntimeError("bt_agent_mcp 安全入口未初始化")
        path = path_prefix + path
        data = None if payload is None else json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        timestamp = str(int(time.time()))
        body_hash = hashlib.sha256(data or b"").hexdigest()
        sign_text = "{}\n{}\n{}\n{}".format(method.upper(), path, timestamp, body_hash)
        signature = hmac.new(self._secret().encode(), sign_text.encode(), hashlib.sha256).hexdigest()
        req = urllib.request.Request(self._url(path), data=data, method=method)
        req.add_header("X-Bt-Ai-Timestamp", timestamp)
        req.add_header("X-Bt-Ai-Body-Sha256", body_hash)
        req.add_header("X-Bt-Ai-Signature", signature)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        context = ssl._create_unverified_context() if self._scheme() == "https" else None
        with urllib.request.urlopen(req, timeout=timeout, context=context) as resp:
            return json.loads(resp.read().decode("utf-8"))
