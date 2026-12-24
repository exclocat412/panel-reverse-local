from . import register_tool
from .base import DEFAULT_CWD, _xml_response, BASH_MAX_RETURN_CHARS, safe_write_atomic
from html import escape
import threading
import subprocess
import time
import uuid
import os
import json
import re
import signal
from typing import Optional

_XML_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
BACKGROUND_TASK_NOTICE = (
    "后台状态和最近输出按模型轮次更新，结束后自动返回结果；禁止轮询或用延时命令等待。"
    "仅快照不足以诊断或取证时使用 BashStatus，复查须说明新的 reason。"
)


def _xml_text(text):
    # 可视化控制字符；完整日志文件仍保存原文。
    text = _XML_CONTROL_RE.sub(lambda m: "\\u{:04x}".format(ord(m.group())), text)
    return escape(text, quote=False)


def bash_result(tool_name, snapshot=None, *, command_id=None, message="",
                tool_status=None, output_priority="bottom"):
    """Bash 系列共用返回格式。只裁剪日志，元数据不参与长度治理。"""
    snapshot = snapshot or {}
    command_id = command_id or snapshot.get("id")
    state = snapshot.get("status", "unknown")
    code = snapshot.get("returncode")
    if tool_status is None:
        tool_status = ("running" if state == "running" else
                       "done" if state == "done" and code == 0 else "error")
    states = {"running": "运行中", "done": "已结束", "stopped": "已停止",
              "not_started": "未启动", "unknown": "未知"}
    parts = []
    if command_id:
        parts.append("<command_id>{}</command_id>".format(escape(str(command_id))))
    parts.append("命令状态: {}".format(
        "已超时" if snapshot.get("timeout_expired") or snapshot.get("timed_out") else states.get(state, "未知")))
    if code is not None:
        parts.append("退出码: {}".format(code))
    elif state == "done":
        parts.append("退出码: 未知")
    if message:
        parts.append(_xml_text(message))
    if snapshot.get("stop_message") and snapshot["stop_message"] != message:
        parts.append(_xml_text(snapshot["stop_message"]))
    if snapshot.get("timeout_stop_failed"):
        parts.append("已超过执行时限，但未能确认终止进程；请检查当前状态。")
    elif snapshot.get("timed_out"):
        parts.append("超过执行时限（{} 毫秒），已终止命令。".format(snapshot.get("timeout_ms")))
    elif snapshot.get("timeout_expired"):
        parts.append("超过执行时限（{} 毫秒），{}。".format(snapshot.get("timeout_ms"),
            "命令已结束" if state in ("done", "stopped") else "正在尝试终止命令"))

    output = snapshot.get("output") or ""
    # 与基础返回处理一致，替换不可编码字符；转义后的日志也受预算限制。
    output = output.encode("utf-8", errors="replace").decode("utf-8")
    lines = output.splitlines(keepends=True)
    top = output_priority == "top"
    preview = "".join(lines[:1000] if top else lines[-1000:])
    escaped = _xml_text(preview)
    if len(escaped) > BASH_MAX_RETURN_CHARS:
        # 按原文字符边界二分，避免切断 XML 实体。
        low, high = 0, min(len(preview), BASH_MAX_RETURN_CHARS)
        while low < high:
            mid = (low + high + 1) // 2
            candidate = preview[:mid] if top else preview[-mid:]
            if len(_xml_text(candidate)) <= BASH_MAX_RETURN_CHARS:
                low = mid
            else:
                high = mid - 1
        preview = (preview[:low] if top else preview[-low:]) if low else ""
        escaped = _xml_text(preview)
    if preview != output:
        # UUID 前用连字符，使现有 ToolGuard 的 UUID 归一化能识别文件名。
        path = "/tmp/bt_agent_tmp/tool_result/Bash-{}.txt".format(uuid.uuid4())
        try:
            saved = safe_write_atomic(path, output)
        except Exception:
            saved = False
        parts.append("输出已截断，仅展示{}部分（最多1000行及字符上限）。".format(
            "开头" if top else "末尾"))
        parts.append("截至本次返回的完整输出快照: {}".format(escape(path))
                     if saved else "完整输出快照保存失败。")
    if output:
        parts.append("<output>\n{}\n</output>".format(escaped))
    else:
        parts.append("暂无输出" if state == "running" else "无输出")
    return _xml_response(tool_name, tool_status, "\n".join(parts), max_chars=0)

_RM_CMD_RE = re.compile(r"\brm\s")
_RM_REC_RE = re.compile(r"""-\w*[rR]\w*|--recursive\b""")   # -r/-R/-rf/-Rf/--recursive
_RM_FORCE_RE = re.compile(r"""-\w*f\w*|--force\b""")        # -f/-rf/--force
_RM_ROOT_RE = re.compile(r"""(?:^|[\s"'`(])/(?:\*+|\.(?:\.)?)?(?=["']|[\s;&|)]|$)""")
# rm 之前先把 shell 切到根目录：tail 里没有 /，但后果等价于删根
_CD_ROOT_RE = re.compile(r"""(?:^|[\s;&|(`])cd\s+["']?/+["']?(?=[\s;&|)]|$)""")
# 面板命令拦截：命令位置出现 bt / service bt / /etc/init.d/bt，允许 sudo、sh、env 等前缀包装
_BT_CMD_RE = re.compile(
    r"(?:^|[\n;&|(]\s*)"
    r"(?:sudo\s+|sh\s+|bash\s+|env\s+|nohup\s+|command\s+|exec\s+)*"
    r"(?:bt|service\s+bt|/etc/init\.d/bt)(?:\s|$)"
)

def _is_rm_root_disaster(command: str) -> bool:
    m = _RM_CMD_RE.search(command)
    if not m:
        return False
    tail = command[m.start():]
    if not (_RM_REC_RE.search(tail) and _RM_FORCE_RE.search(tail)):
        return False
    # tail 里直接删根，或 rm 之前已 cd 到根目录（tail 里没有 /，后果等价于删根）
    return bool(_RM_ROOT_RE.search(tail) or _CD_ROOT_RE.search(command[:m.start()]))

_CMD_SESSION = threading.local()

# 外部任务（插件后台任务镜像）的轮询节奏与总边界
EXTERNAL_WAIT_MAX_SECONDS = 1800
EXTERNAL_POLL_INTERVAL = 2.0
EXTERNAL_POLL_MAX_INTERVAL = 5.0
PROCESS_TERMINATE_GRACE_SECONDS = 0.5
PROCESS_STOP_DECISION_WAIT_SECONDS = 2.0
# 已确认停止后最多等待读取线程收尾；遗留子进程可能一直持有输出管道。
DRAIN_GRACE_SECONDS = 5.0
# 命令总执行时限上限，与外部任务/等待边界同为 30 分钟
MAX_COMMAND_TIMEOUT_MS = 1800000
# 随快照透传的超时/停止元数据键
_TIMEOUT_KEYS = ("timeout_ms", "timeout_expired", "timed_out", "timeout_stop_failed", "stop_message")

def _get_session_context():
    """获取当前执行单元的会话上下文；面板补丁后按 greenlet 隔离。
    
    Returns:
        tuple: (session_id, sessions_dir)，若未设置则返回 (None, None)
    """
    return getattr(_CMD_SESSION, 'session_id', None), getattr(_CMD_SESSION, 'sessions_dir', None)

# --- 非阻塞命令管理器 ---
class CommandManager:
    """后台命令管理器，负责管理非阻塞命令的生命周期。
    
    支持命令的启动、状态查询、输出读取、结果持久化和跨会话恢复。
    使用线程安全的字典存储命令状态，通过后台线程异步读取命令输出。
    """
    
    def __init__(self):
        """初始化命令管理器，创建空的命令字典和线程锁。"""
        self.commands = {}
        self.lock = threading.Lock()
        # 串行化内存与磁盘结果的发布和领取，避免重复消费。
        self._claim_lock = threading.Lock()

    @staticmethod
    def _result_ready(cmd):
        """优先交付完整终态；停止后的读取收尾等待有独立上限。"""
        if cmd.get("status") not in ("done", "stopped"):
            return False
        if not cmd.get("_reader_pending"):
            return True
        stopped_at = cmd.get("_stopped_at")
        return (cmd["status"] == "stopped" and stopped_at is not None
                and time.monotonic() - stopped_at >= DRAIN_GRACE_SECONDS)

    @staticmethod
    def _with_read_warning(cmd, result):
        if cmd.get("status") == "stopped" and cmd.get("_reader_pending"):
            note = "输出读取尚未结束，当前结果仅包含已读取的部分输出。"
            existing = result.get("stop_message")
            result["stop_message"] = (existing + "\n" + note) if existing else note
        return result

    @staticmethod
    def _terminate_single_process(process):
        """尽力终止旧版进程或未隔离的单个进程。"""
        if process is None:
            return True
        try:
            if process.poll() is not None:
                return True
        except Exception:
            pass
        try:
            process.terminate()
            return True
        except ProcessLookupError:
            return True
        except Exception:
            return False

    @classmethod
    def _terminate_process_groups(cls, process_groups,
                                  grace_seconds=PROCESS_TERMINATE_GRACE_SECONDS):
        """批量终止受管进程组，共享一次宽限窗口并返回各项结果。"""
        targets = list(process_groups)
        outcomes = [False] * len(targets)
        if os.name == 'nt':
            return [cls._terminate_single_process(process)
                    for process, _process_group_id in targets]

        pending = []
        for index, (process, process_group_id) in enumerate(targets):
            if process is None:
                outcomes[index] = True
                continue

            pgid = process_group_id
            if pgid is None:
                try:
                    candidate = os.getpgid(process.pid)
                except ProcessLookupError:
                    outcomes[index] = True
                    continue
                except OSError:
                    outcomes[index] = cls._terminate_single_process(process)
                    continue
                # 绝不向启动时未明确隔离的进程组发送组信号。
                if candidate == process.pid:
                    pgid = candidate

            if pgid != process.pid:
                outcomes[index] = cls._terminate_single_process(process)
                continue

            try:
                os.killpg(pgid, signal.SIGTERM)
                pending.append((index, process, pgid))
            except ProcessLookupError:
                outcomes[index] = True
            except OSError:
                outcomes[index] = cls._terminate_single_process(process)

        deadline = time.time() + max(0.0, grace_seconds)
        while pending and time.time() < deadline:
            still_running = []
            for index, process, pgid in pending:
                try:
                    os.killpg(pgid, 0)
                    still_running.append((index, process, pgid))
                except ProcessLookupError:
                    outcomes[index] = True
                except OSError:
                    outcomes[index] = cls._terminate_single_process(process)
            pending = still_running
            if pending:
                time.sleep(0.05)

        for index, process, pgid in pending:
            try:
                os.killpg(pgid, signal.SIGKILL)
                outcomes[index] = True
            except ProcessLookupError:
                outcomes[index] = True
            except OSError:
                outcomes[index] = cls._terminate_single_process(process)
        return outcomes

    @classmethod
    def _terminate_process_group(cls, process, process_group_id=None,
                                 grace_seconds=PROCESS_TERMINATE_GRACE_SECONDS):
        """终止一个受管进程组。"""
        return cls._terminate_process_groups(
            [(process, process_group_id)], grace_seconds=grace_seconds
        )[0]

    @staticmethod
    def _finalize_stop_state(cmd, stopped_ok):
        """提交停止结果，并清除临时状态。"""
        cmd.pop("_stop_in_progress", None)
        if not stopped_ok and cmd["status"] not in ("done", "stopped"):
            return False
        if cmd["status"] == "running":
            cmd["status"] = "stopped"
        if cmd["status"] == "stopped" and cmd.get("_reader_pending"):
            cmd.setdefault("_stopped_at", time.monotonic())
        return True

    def start_command(self, command: str, cwd: str, session_id: str = None,
                      sessions_dir: str = None, background: bool = False,
                      no_wait: bool = False, timeout_ms: int = 0) -> tuple:
        """启动一个新的子进程命令。
        
        Args:
            command: 要执行的 shell 命令字符串。
            cwd: 命令执行的工作目录。
            session_id: 会话ID，用于关联命令与会话。
            sessions_dir: 会话目录路径，用于持久化结果。
            background: 是否为后台命令（影响是否持久化结果）。
            no_wait: 是否为常驻命令（如启动服务），标记后不会进入 wait_for_commands 等待。
            timeout_ms: 命令总执行时限（毫秒），上限 1800000，0 不设时限，后台执行同样受限。
            
        Returns:
            tuple: (cmd_id, error)，成功时 error 为 None，失败时 cmd_id 为 None。
        """
        if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or timeout_ms < 0:
            return None, "timeout 必须是非负整数（毫秒），0 表示不设执行时限。"
        if timeout_ms > MAX_COMMAND_TIMEOUT_MS:
            return None, "timeout 不能超过 {} 毫秒（30 分钟）。".format(MAX_COMMAND_TIMEOUT_MS)
        cmd_id = str(uuid.uuid4())
        
        shell_cmd = command
        if os.name == 'nt':
             shell_cmd = ["powershell", "-Command", command]
        
        started_at = time.monotonic()
        try:
            process = subprocess.Popen(
                shell_cmd,
                cwd=cwd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                encoding='utf-8',
                errors='replace',
                shell=False if os.name == 'nt' else True,
                # 类 Unix 命令使用独立进程组；主动重新分组的子进程可能逃逸。
                start_new_session=(os.name != 'nt')
            )
        except Exception as e:
            return None, str(e)

        cmd_info = {
            "id": cmd_id,
            "session_id": session_id,
            "sessions_dir": sessions_dir,
            "process": process,
            "process_group_id": process.pid if os.name != 'nt' else None,
            "output": [], # 按行保存输出
            "status": "running",
            "start_time": time.time(),
            "cwd": cwd,
            "command": command,
            "background": background,
            "no_wait": no_wait,
            "timeout_ms": timeout_ms,
            "_reader_pending": True,
        }
        
        with self.lock:
            self.commands[cmd_id] = cmd_info

        # 独立计时，避免无输出时 readline 阻塞导致超时失效。
        timer = None
        if timeout_ms:
            remaining = max(0.0, timeout_ms / 1000.0 - (time.monotonic() - started_at))
            timer = threading.Timer(remaining, self._timeout_command, args=(cmd_id,))
            timer.daemon = True
        # 读完输出/进程退出时取消计时器，包含手动停止路径。
        t = threading.Thread(target=self._read_output, args=(cmd_id, process, timer))
        t.daemon = True
        try:
            t.start()
            if timer is not None:
                timer.start()
        except Exception as error:
            if timer is not None:
                timer.cancel()
            try:
                stopped = self._terminate_process_group(process, cmd_info["process_group_id"])
            except Exception:
                stopped = False
            if stopped:
                self._drop_commands([cmd_id], sessions_dir, session_id)
                if t.ident is None:
                    process.stdout.close()
                return cmd_id, "命令监控启动失败，已终止进程：{}".format(error)
            # 回收失败必须保留命令 ID，不能误报未启动。
            with self.lock:
                cmd_info["background"] = True
                cmd_info["stop_message"] = "命令监控启动失败且未能终止进程，请手动检查：{}".format(error)
            return cmd_id, None

        return cmd_id, None

    def _timeout_command(self, cmd_id):
        """超时终止受管进程组，保留结果供前台返回或后台领取。"""
        while True:
            with self.lock:
                cmd = self.commands.get(cmd_id)
                if not cmd or cmd["status"] != "running" or cmd.get("_process_completed"):
                    return
                if not cmd.get("_stop_in_progress"):
                    cmd["timeout_expired"] = True
                    cmd["_stop_in_progress"] = True
                    process = cmd.get("process")
                    process_group_id = cmd.get("process_group_id")
                    break
            # 手动停止正在提交；若它失败，仍需执行已经到期的超时终止。
            time.sleep(0.05)
        try:
            stopped_ok = self._terminate_process_group(process, process_group_id)
        except Exception:
            stopped_ok = False
        with self.lock:
            cmd = self.commands.get(cmd_id)
            if cmd is None:
                return
            # 先写超时原因，再提交终态，所有消费方在同一把锁下取快照。
            cmd["timed_out"] = stopped_ok
            cmd["timeout_stop_failed"] = not stopped_ok
            cmd.pop("_stop_in_progress", None)
            # 由 reader 在日志读完并取得退出码后提交终态，避免提前消费部分结果。


    def add_external(self, tool_name: str, poll, stop=None, session_id: str = None,
                     sessions_dir: str = None, remote_id: str = None) -> str:
        """注册外部后台任务镜像（插件后台任务），返回原生 command_id。

        不执行业务——真实状态由 poll 回调提供，终态经 watcher 写入 tool_result
        并走既有持久化/等待/消费链路。插件每次调用生成全新 task_id，不做去重
        command/cwd/output 为 display 别名键，comMod/get_status/list_commands 零改动兼容。

        Args:
            tool_name: 原业务工具名（模型可见）。
            poll: 轮询回调，返回 {"msg":"running"} 或终态 {"msg","status","tool_result"}。
            stop: 停止回调（锁外调用，远端请求）。
            session_id: 会话ID。
            sessions_dir: 会话目录，用于完成结果持久化。
            remote_id: 插件内部任务 ID（仅内存，去重用）。
        """
        cmd_id = str(uuid.uuid4())
        with self.lock:
            self.commands[cmd_id] = {
                "id": cmd_id,
                "kind": "external",
                "tool_name": tool_name,
                "session_id": session_id,
                "sessions_dir": sessions_dir,
                "status": "running",
                "output": [],
                "start_time": time.time(),
                "cwd": "",
                "command": tool_name,
                "background": True,
                "no_wait": False,
                "remote_id": remote_id,
                "poll": poll,
                "stop": stop,
            }
        t = threading.Thread(target=self._watch_external, args=(cmd_id,), daemon=True)
        t.start()
        return cmd_id

    def _watch_external(self, cmd_id):
        """外部任务监视线程：锁外轮询，终态写入工具结果并持久化。

        poll 契约：{"msg":"running"} 继续；{"msg","status","tool_result"} 终态；
        {"msg":"task_not_found"} 视为终态（状态已丢失）。异常/非法返回按临时失败
        重试（节奏放宽至 EXTERNAL_POLL_MAX_INTERVAL），超总边界给中性超时错误。
        """
        deadline = time.time() + EXTERNAL_WAIT_MAX_SECONDS
        interval = EXTERNAL_POLL_INTERVAL
        while True:
            with self.lock:
                cmd = self.commands.get(cmd_id)
            if cmd is None:
                return  # 已被消费/移除
            if cmd["status"] != "running":
                # 已被停止入口置为终态：补持久化后退出，不覆盖已有终态
                self._persist_command_result(cmd_id)
                return
            poll_cb = cmd.get("poll")
            try:
                res = poll_cb() if callable(poll_cb) else None
            except Exception:
                res = None
            failed = False
            if isinstance(res, dict):
                if res.get("msg") == "running":
                    interval = EXTERNAL_POLL_INTERVAL
                elif res.get("tool_result") is not None:
                    final_status = res.get("status") if res.get("status") in ("done", "stopped") else "done"
                    with self.lock:
                        cmd = self.commands.get(cmd_id)
                        if cmd is None:
                            return
                        if cmd["status"] == "running":
                            cmd["status"] = final_status
                            cmd["tool_result"] = res["tool_result"]
                            cmd.pop("stop_message", None)
                    self._persist_command_result(cmd_id)
                    return
                elif res.get("msg") == "task_not_found":
                    with self.lock:
                        cmd = self.commands.get(cmd_id)
                        if cmd is None:
                            return
                        if cmd["status"] == "running":
                            cmd["status"] = "done"
                            cmd["tool_result"] = res.get("tool_result") or _xml_response(
                                cmd.get("tool_name") or "后台任务", "error",
                                "后台任务状态已丢失或已过期")
                    self._persist_command_result(cmd_id)
                    return
                else:
                    failed = True  # 非法快照：按临时失败重试至超时，模型侧最终只见中性错误
            else:
                failed = True
            if time.time() >= deadline:
                with self.lock:
                    cmd = self.commands.get(cmd_id)
                    if cmd is not None and cmd["status"] == "running":
                        cmd["status"] = "done"
                        cmd["tool_result"] = _xml_response(
                            cmd.get("tool_name") or "后台任务", "error",
                            "后台任务状态查询超时")
                self._persist_command_result(cmd_id)
                return
            if failed:
                interval = min(interval + 1.0, EXTERNAL_POLL_MAX_INTERVAL)
            time.sleep(interval)

    def _read_output(self, cmd_id, process, timeout_timer=None):
        """后台线程：持续读取子进程的标准输出，命令结束时更新状态并持久化结果。
        
        通过 Thread 启动（面板为 greenlet），逐行读取并保存输出。
        当进程结束时，将状态设为 "done" 并触发结果持久化。
        
        Args:
            cmd_id: 命令的唯一标识符。
            process: subprocess.Popen 对象。
        """
        try:
            for line in iter(process.stdout.readline, ''):
                with self.lock:
                    cmd = self.commands.get(cmd_id)
                    if cmd:
                        cmd["output"].append(line)
        except Exception:
            pass
        finally:
            self._finish_command_output(cmd_id, process, timeout_timer)

    def _finish_command_output(self, cmd_id, process, timeout_timer):
        """提交读取结果；等待异常时仍尝试确认退出，避免滞留已结束命令。"""
        try:
            process.stdout.close()
        except Exception:
            pass

        try:
            return_code = process.wait()
        except Exception:
            return_code = getattr(process, "returncode", None)
            if return_code is None:
                try:
                    return_code = process.poll()
                except Exception:
                    pass
            if return_code is None:
                stopped = False
                with self.lock:
                    cmd = self.commands.get(cmd_id)
                    if cmd is not None and cmd["status"] == "stopped":
                        cmd.pop("_reader_pending", None)
                        cmd["stop_message"] = "输出读取线程无法取得完整退出信息，当前结果仅包含已读取的输出。"
                        stopped = True
                if stopped:
                    if timeout_timer is not None:
                        timeout_timer.cancel()
                    self._persist_command_result(cmd_id)
                return
        with self.lock:
            cmd = self.commands.get(cmd_id)
            if cmd is not None:
                cmd["_process_completed"] = True
        if timeout_timer is not None:
            timeout_timer.cancel()

        # 先等停止路径确认原因，再同时发布终态、退出码及超时标记。
        deadline = time.monotonic() + PROCESS_STOP_DECISION_WAIT_SECONDS
        while True:
            with self.lock:
                cmd = self.commands.get(cmd_id)
                if not (cmd and cmd.get("_stop_in_progress")):
                    break
                if time.monotonic() >= deadline:
                    cmd.pop("_stop_in_progress", None)
                    break
            time.sleep(0.01)

        with self.lock:
            cmd = self.commands.get(cmd_id)
            if cmd is not None:
                if cmd.get("timeout_expired") or cmd.get("timed_out") or cmd["status"] == "stopped":
                    cmd["status"] = "stopped"
                else:
                    cmd["status"] = "done"
                cmd["returncode"] = return_code
                cmd.pop("_reader_pending", None)

        self._persist_command_result(cmd_id)

    def get_status(self, cmd_id: str, priority: str = "bottom", limit: int = 1000):
        """获取指定命令的当前状态和部分输出。
        
        Args:
            cmd_id: 命令的唯一标识符。
            priority: 输出优先级，"bottom" 返回最新行，"top" 返回最早行。
            limit: 最多返回的输出行数；None 返回完整快照供结果格式化。
            
        Returns:
            dict: 包含 status, returncode, output, cwd, command 的字典，
                  若命令不存在则返回 None。
        """
        with self.lock:
            if cmd_id not in self.commands:
                return None
            cmd = self.commands[cmd_id]
            return self._status_snapshot(cmd_id, cmd, priority, limit)

    @staticmethod
    def _status_snapshot(cmd_id, cmd, priority, limit):
        """构造状态快照；调用方持有命令状态锁。"""
        lines = (cmd["output"][:] if limit is None else
                 cmd["output"][-limit:] if priority == "bottom" else cmd["output"][:limit])
        result = {
            "id": cmd_id,
            "status": cmd["status"],
            "returncode": cmd.get("returncode"),
            "output": "".join(lines),
            "cwd": cmd["cwd"],
            "command": cmd["command"],
            **{key: cmd[key] for key in _TIMEOUT_KEYS if key in cmd},
        }
        return CommandManager._with_read_warning(cmd, result)

    def get_status_and_claim_if_finished(self, cmd_id: str, priority: str = "bottom",
                                         limit: int = 1000):
        """查询状态；若已终止，同时领取并清理内存与磁盘结果。

        外部任务镜像(插件后台任务)只读不领取：其业务结果只存在于 tool_result，
        必须留给持久化/等待链路交给 _build_bg_command_messages 投递。
        """
        with self._claim_lock:
            status_info = self.get_status(cmd_id, priority, limit)
            if not status_info or status_info["status"] not in ("done", "stopped"):
                return status_info

            sessions_dir = None
            session_id = None
            with self.lock:
                cmd = self.commands.get(cmd_id)
                if cmd is not None and cmd.get("kind") == "external":
                    return status_info
                if cmd is not None and self._result_ready(cmd):
                    # 读取线程可能在初次快照之后提交尾部输出；领取时重取同一终态。
                    status_info = self._status_snapshot(cmd_id, cmd, priority, limit)
                    sessions_dir = cmd.get("sessions_dir")
                    session_id = cmd.get("session_id")
                    del self.commands[cmd_id]

            if sessions_dir and session_id:
                self._remove_persisted_entries({cmd_id}, sessions_dir, session_id)
            return status_info

    def get_running_command_ids(self, session_id: str = None, exclude_no_wait: bool = False) -> list:
        """获取仍需等待的命令ID，包括已停止但读取线程尚未收尾的命令。
        
        Args:
            session_id: 可选，仅返回属于该会话的运行中命令。
            exclude_no_wait: 为 True 时排除标记为 no_wait 的常驻命令（如启动的服务）。
            
        Returns:
            list: 运行中或尚未读完输出的命令ID列表。
        """
        with self.lock:
            result = []
            for cid, cmd in self.commands.items():
                if (cmd["status"] == "running"
                        or (cmd["status"] == "stopped" and not self._result_ready(cmd))):
                    if session_id is not None and cmd.get("session_id") != session_id:
                        continue
                    if exclude_no_wait and cmd.get("no_wait"):
                        continue
                    result.append(cid)
            return result

    def list_commands(self, session_id: str, include_output_preview: bool = False, output_preview_lines: int = 20) -> list:
        """非破坏性地列出指定会话的所有后台命令（不清除命令）。
        
        Args:
            session_id: 会话ID，只返回属于该会话的命令。
            include_output_preview: 是否在列表中附带输出预览（最后N行）。
            output_preview_lines: 输出预览的行数，默认20。
            
        Returns:
            list: 命令信息字典列表，按 start_time 降序排列（最新的在前）。
        """
        with self.lock:
            results = []
            for cid, cmd in self.commands.items():
                if cmd.get("session_id") != session_id:
                    continue
                info = {
                    "id": cmd["id"],
                    "session_id": cmd.get("session_id"),
                    "command": cmd["command"],
                    "cwd": cmd["cwd"],
                    "status": cmd["status"],
                    "returncode": cmd.get("returncode"),
                    "start_time": cmd["start_time"],
                    "background": cmd.get("background", False),
                    "no_wait": cmd.get("no_wait", False),
                    "stopped_by_user": cmd.get("_stopped_by_user", False),
                    "output_lines": len(cmd["output"])
                }
                if include_output_preview:
                    lines = cmd["output"][-output_preview_lines:]
                    info["output_preview"] = "".join(lines)
                results.append(info)
        results.sort(key=lambda x: x["start_time"], reverse=True)
        return results

    def get_finished_commands(self, session_id: str = None) -> list:
        """非阻塞地获取已完成（done/stopped）的后台命令结果，并从内部状态中清除。
        
        与 wait_for_commands 不同，此方法不会阻塞等待运行中的命令，
        仅返回当前已经完成的命令。用于在工具执行循环中主动检测后台命令完成，
        避免模型在调用其他工具期间不知道后台命令已完成。
        
        Args:
            session_id: 会话ID，仅返回属于该会话的命令结果。
            
        Returns:
            已完成命令的结果字典列表。
        """
        with self._claim_lock:
            # 扫描、构造结果和删除内存镜像在同一临界区完成。
            results = []
            finished_ids = []
            sessions_dir = None
            with self.lock:
                for cid, cmd in list(self.commands.items()):
                    if not self._result_ready(cmd):
                        continue
                    if session_id is not None and cmd.get("session_id") != session_id:
                        continue
                    results.append(self._result_dict(cmd))
                    finished_ids.append(cid)
                    if not sessions_dir:
                        sessions_dir = cmd.get("sessions_dir")
                    del self.commands[cid]

            # 清理磁盘持久化文件中对应的条目，防止下次对话重复消费。
            if finished_ids and sessions_dir and session_id:
                self._remove_persisted_entries(set(finished_ids), sessions_dir, session_id)
            return results

    def _get_command_output(self, cmd_id: str) -> str:
        """获取指定命令的完整输出（拼接所有行）。
        
        Args:
            cmd_id: 命令的唯一标识符。
            
        Returns:
            str: 命令的完整输出文本，若命令不存在则返回空字符串。
        """
        with self.lock:
            if cmd_id in self.commands:
                return "".join(self.commands[cmd_id]["output"])
            return ""

    def _result_dict(self, cmd):
        """从命令信息字典构建标准化的结果字典。

        Args:
            cmd: 命令信息字典（self.commands 中的条目）。

        Returns:
            dict: 包含 id, session_id, status, returncode, output, cwd, command 的结果字典；
                  external 记录额外带 kind/tool_name/tool_result（remote_id/poll/stop 不外泄）。
        """
        result = {
            "id": cmd["id"],
            "session_id": cmd.get("session_id"),
            "status": cmd["status"],
            "returncode": cmd.get("returncode"),
            "output": "".join(cmd["output"]),
            "cwd": cmd["cwd"],
            "command": cmd["command"],
            "_stopped_by_user": cmd.get("_stopped_by_user", False)
        }
        result.update({key: cmd[key] for key in _TIMEOUT_KEYS if key in cmd})
        if cmd.get("kind") == "external":
            result["kind"] = "external"
            result["tool_name"] = cmd.get("tool_name") or cmd["command"]
            result["tool_result"] = cmd.get("tool_result")
        return self._with_read_warning(cmd, result)

    def _persist_command_result(self, cmd_id):
        """将后台命令的执行结果持久化到磁盘文件。
        
        后台结果在被领取前始终持久化。发布与领取共用 _claim_lock，
        已被等待器领取的命令会从内存删除，不会再次写入磁盘。
        
        Args:
            cmd_id: 命令的唯一标识符。
        """
        with self._claim_lock:
            with self.lock:
                if cmd_id not in self.commands:
                    return
                cmd = self.commands[cmd_id]
                if not self._result_ready(cmd):
                    return
                if not cmd.get("background") and not cmd.get("_stopped_by_user"):
                    return
                sessions_dir = cmd.get("sessions_dir")
                session_id = cmd.get("session_id")
                if not sessions_dir or not session_id:
                    return
                result = self._result_dict(cmd)
            self._persist_results([result], sessions_dir, session_id)

    def _persist_results(self, results, sessions_dir, session_id):
        """将命令结果列表追加写入持久化文件。
        
        持久化文件路径：{sessions_dir}/{session_id}/.bg_command_results.json
        
        Args:
            results: 要持久化的结果字典列表。
            sessions_dir: 会话目录路径。
            session_id: 会话ID。
        """
        if not sessions_dir or not session_id:
            return
        bg_file = os.path.join(sessions_dir, session_id, '.bg_command_results.json')
        try:
            os.makedirs(os.path.dirname(bg_file), exist_ok=True)
            existing = []
            if os.path.exists(bg_file):
                try:
                    with open(bg_file, 'r', encoding='utf-8') as f:
                        existing = json.load(f)
                except Exception:
                    pass
            existing.extend(results)
            self._atomic_write_results(bg_file, existing)
        except Exception:
            pass

    @staticmethod
    def _atomic_write_results(bg_file: str, results: list):
        """完整写入 JSON 文档后，再将其暴露给读取方。"""
        tmp_file = '{}.{}.tmp'.format(bg_file, uuid.uuid4().hex)
        try:
            with open(tmp_file, 'w', encoding='utf-8') as f:
                json.dump(results, f, ensure_ascii=False)
            os.replace(tmp_file, bg_file)
        finally:
            try:
                if os.path.exists(tmp_file):
                    os.remove(tmp_file)
            except OSError:
                pass

    def consume_persisted_results(self, sessions_dir: str, session_id: str) -> list:
        """消费（读取并删除）持久化的后台命令结果。
        
        在新对话开始时调用，用于获取上一轮对话中后台命令的完成结果。
        读取后会删除持久化文件及同 ID 的已完成内存镜像，确保结果只消费一次。
        
        Args:
            sessions_dir: 会话目录路径。
            session_id: 会话ID。
            
        Returns:
            list: 持久化的命令结果列表，若无文件或读取失败则返回空列表。
        """
        if not sessions_dir or not session_id:
            return []
        with self._claim_lock:
            bg_file = os.path.join(sessions_dir, session_id, '.bg_command_results.json')
            if not os.path.exists(bg_file):
                return []
            try:
                with open(bg_file, 'r', encoding='utf-8') as f:
                    results = json.load(f)
                os.remove(bg_file)
            except Exception:
                return []

            # 领取磁盘结果后同步清理同会话的终态内存镜像，避免重复回注。
            unique_results = []
            claimed_ids = set()
            for result in results if isinstance(results, list) else []:
                result_id = result.get("id") if isinstance(result, dict) else None
                if result_id and result_id in claimed_ids:
                    continue
                unique_results.append(result)
                if result_id:
                    claimed_ids.add(result_id)

            if claimed_ids:
                with self.lock:
                    for cmd_id in claimed_ids:
                        cmd = self.commands.get(cmd_id)
                        if (cmd is not None
                                and cmd.get("session_id") == session_id
                                and self._result_ready(cmd)):
                            del self.commands[cmd_id]

            return unique_results

    def _remove_persisted_entries(self, cmd_ids: set, sessions_dir: str, session_id: str):
        """从持久化文件中移除指定命令ID的条目。
        
        当命令结果已被 get_finished_commands 或 wait_for_commands 消费后，
        需要同步清理持久化文件，防止下次对话重复消费。
        
        Args:
            cmd_ids: 要移除的命令ID集合。
            sessions_dir: 会话目录路径。
            session_id: 会话ID。
        """
        if not sessions_dir or not session_id:
            return
        bg_file = os.path.join(sessions_dir, session_id, '.bg_command_results.json')
        try:
            if not os.path.exists(bg_file):
                return
            with open(bg_file, 'r', encoding='utf-8') as f:
                existing = json.load(f)
            filtered = [r for r in existing if r.get("id") not in cmd_ids]
            if filtered:
                self._atomic_write_results(bg_file, filtered)
            else:
                os.remove(bg_file)
        except Exception:
            pass

    def _drop_commands(self, cmd_ids, sessions_dir=None, session_id=None):
        """同步移除内存与磁盘结果；与完成线程的发布共用领取锁。"""
        ids = set(cmd_ids)
        if not ids:
            return
        with self._claim_lock:
            groups = {}
            with self.lock:
                for cid in ids:
                    cmd = self.commands.pop(cid, None)
                    if cmd is not None and cmd.get("sessions_dir") and cmd.get("session_id"):
                        key = (cmd["sessions_dir"], cmd["session_id"])
                        groups.setdefault(key, set()).add(cid)
            if sessions_dir and session_id:
                groups.setdefault((sessions_dir, session_id), set()).update(ids)
            # 磁盘 I/O 不占用命令状态锁。
            for (directory, sid), command_ids in groups.items():
                self._remove_persisted_entries(command_ids, directory, sid)

    def promote_to_background(self, cmd_id):
        """转后台与完成发布串行化；已结束的前台命令补写结果。"""
        with self._claim_lock:
            with self.lock:
                cmd = self.commands.get(cmd_id)
                if cmd is None:
                    return
                cmd["background"] = True
                if not self._result_ready(cmd):
                    return
                result = self._result_dict(cmd)
                sessions_dir, session_id = cmd.get("sessions_dir"), cmd.get("session_id")
            self._persist_results([result], sessions_dir, session_id)

    def wait_for_commands(self, cmd_ids: list, poll_interval: float = 2, max_wait: float = 1800,
                          sessions_dir: str = None, session_id: str = None, wait_all: bool = True,
                          stop_event=None):
        """等待指定命令完成；全量等待超时停止剩余任务，部分等待保留任务。
        
        当模型停止调用工具时调用，等待所有运行中的后台命令完成。
        wait_all=True 超过 max_wait 后终止未完成命令；False 只结束本次等待。
        完成结果在 _claim_lock 内领取，并同步清理磁盘镜像，确保只消费一次。
        部分等待返回时保留尚未领取的命令及其持久化结果，供后续对话恢复。
        
        Args:
            cmd_ids: 要等待的命令ID列表。
            poll_interval: 轮询间隔（秒），默认2秒。
            max_wait: 最大等待时间（秒），默认1800秒（30分钟）。
            sessions_dir: 会话目录路径，用于清理持久化文件。
            session_id: 会话ID。
            wait_all: 是否等待所有命令完成。False 时有命令完成就返回，不强制终止未完成的。
            stop_event: 可选的停止信号，中断轮询；wait_all=True 时沿用终止剩余任务的收尾，
                        False 时直接返回已领取结果。响应延迟最多一个轮询间隔。
            
        Returns:
            list: 已完成命令的结果字典列表（wait_all=False 时不包含未完成的命令）。
        """
        results = []
        remaining_ids = set(cmd_ids)
        start_time = time.time()

        # 轮询等待所有命令完成
        while remaining_ids and (time.time() - start_time) < max_wait:
            # 外部中断信号（如用户停止会话），立即返回
            if stop_event is not None and stop_event.is_set():
                break
            finished_ids = set()
            with self._claim_lock:
                with self.lock:
                    for cid in list(remaining_ids):
                        if cid not in self.commands:
                            finished_ids.add(cid)
                            continue
                        cmd = self.commands[cid]
                        if self._result_ready(cmd):
                            finished_ids.add(cid)
                            results.append(self._result_dict(cmd))
                            del self.commands[cid]
                if finished_ids:
                    self._remove_persisted_entries(finished_ids, sessions_dir, session_id)

            remaining_ids -= finished_ids

            if results and not wait_all:
                break

            if remaining_ids:
                time.sleep(poll_interval)

        if not wait_all:
            # 部分返回只结束等待，未领取的结果仍由完成线程持久化。
            return results

        # 超时后终止未完成命令；外部任务在锁外调用停止回调。
        ext_stops = []
        local_stops = []
        claimed_ids = set()
        with self._claim_lock:
            with self.lock:
                for cid in remaining_ids:
                    cmd = self.commands.get(cid)
                    if cmd is None:
                        continue
                    # 任务可能在最后一次轮询与超时处理之间完成。
                    if self._result_ready(cmd):
                        results.append(self._result_dict(cmd))
                        del self.commands[cid]
                        claimed_ids.add(cid)
                        continue
                    if cmd.get("kind") == "external":
                        ext_stops.append(cmd.get("stop"))
                        cmd["status"] = "stopped"
                        results.append(self._result_dict(cmd))
                        del self.commands[cid]
                        claimed_ids.add(cid)
                    else:
                        cmd["_stop_in_progress"] = True
                        local_stops.append((
                            cid, cmd.get("process"), cmd.get("process_group_id")
                        ))

        local_outcomes = []
        if local_stops:
            try:
                local_outcomes = self._terminate_process_groups([
                    (process, process_group_id)
                    for _cid, process, process_group_id in local_stops
                ])
            except Exception:
                local_outcomes = [False] * len(local_stops)
        with self._claim_lock:
            with self.lock:
                for (cid, _process, _process_group_id), stopped_ok in zip(
                        local_stops, local_outcomes):
                    cmd = self.commands.get(cid)
                    if cmd is None:
                        continue
                    if not self._finalize_stop_state(cmd, stopped_ok):
                        # 终止失败时保留任务，使结束后仍能通知。
                        continue
                    results.append(self._result_dict(cmd))
                    del self.commands[cid]
                    claimed_ids.add(cid)
            if claimed_ids:
                self._remove_persisted_entries(claimed_ids, sessions_dir, session_id)

        for stop_cb in ext_stops:
            try:
                if callable(stop_cb):
                    stop_cb()
            except Exception:
                pass

        return results

    def stop_command(self, cmd_id: str, by_user: bool = True):
        """终止指定的运行中命令。
        
        Args:
            cmd_id: 命令的唯一标识符。
            by_user: 是否由用户手动停止。True=前端用户停止（保留在Manager中），
                     False=AI通过BashStop停止（直接从Manager中移除）。
            
        Returns:
            dict: 成功终止时返回命令快照（id, command, cwd, output_lines）。
            None: 命令不存在或非运行状态时返回 None。
        """
        local_stop = None
        stop_cb = None
        with self.lock:
            if cmd_id not in self.commands:
                return None

            cmd = self.commands[cmd_id]
            if cmd["status"] != "running" or cmd.get("_stop_in_progress"):
                return None
            is_external = cmd.get("kind") == "external"
            stop_cb = cmd.get("stop") if is_external else None  # 锁外调用（远端请求）
            snapshot = self._result_dict(cmd)
            snapshot["output_lines"] = len(cmd["output"])
            cmd["_stop_in_progress"] = True
            if not is_external:
                local_stop = (cmd.get("process"), cmd.get("process_group_id"))

        if local_stop is not None:
            try:
                stopped_ok = self._terminate_process_group(*local_stop)
            except Exception:
                stopped_ok = False
            with self.lock:
                cmd = self.commands.get(cmd_id)
                if cmd is not None and not self._finalize_stop_state(
                        cmd, stopped_ok):
                    return None
            # 等 reader 提交退出码与尾部输出；超时退回当前快照，不阻塞
            deadline = time.monotonic() + PROCESS_STOP_DECISION_WAIT_SECONDS
            while time.monotonic() < deadline:
                with self.lock:
                    cmd = self.commands.get(cmd_id)
                    if cmd is None or cmd.get("returncode") is not None:
                        break
                time.sleep(0.01)
            with self.lock:
                cmd = self.commands.get(cmd_id)
                if cmd is not None:
                    snapshot.update(self._result_dict(cmd))
                    snapshot["output_lines"] = len(cmd["output"])
                    if snapshot.get("returncode") is None:
                        snapshot["returncode"] = getattr(cmd.get("process"), "returncode", None)

        drop = None
        with self.lock:
            cmd = self.commands.get(cmd_id)
            if cmd is not None:
                if by_user:
                    cmd["_stopped_by_user"] = True
                    cmd["background"] = True  # 确保结果被持久化
                elif not is_external:
                    # 同步工具结果已交付，清理停止窗口内可能发布的磁盘结果。
                    drop = (cmd.get("sessions_dir"), cmd.get("session_id"))
        if drop is not None:
            self._drop_commands([cmd_id], *drop)
        # 外部回调没有终止确认契约，不能把本地 stopped 标记当成远端证据。
        if is_external:
            snapshot["status"] = "unknown"
            snapshot["stop_message"] = "已发出停止请求，尚未收到确认；任务仍在后台跟踪中，完成后会通知结果，请勿重复停止。"
        if stop_cb is not None:
            try:
                stop_cb()
            except Exception:
                snapshot["stop_message"] = "外部任务停止请求失败，无法确认任务已终止。"
        if is_external:
            with self.lock:
                cmd = self.commands.get(cmd_id)
                if cmd is not None:
                    cmd.pop("_stop_in_progress", None)
                    if cmd["status"] == "running":
                        cmd["stop_message"] = snapshot["stop_message"]
                    else:
                        # 只接受 watcher 已确认的终态。
                        snapshot = self._result_dict(cmd)
        return snapshot

    def stop_session_commands(self, session_id: str, by_user: bool = True) -> list:
        """原子操作：终止指定会话所有运行中的命令。
        
        Args:
            session_id: 会话ID。
            by_user: 是否由用户手动停止。True=前端用户停止（保留在Manager中），
                     False=AI停止（直接从Manager中移除）。
            
        Returns:
            list: 已停止的命令快照列表，每个元素包含 id, command, cwd, output_lines。
        """
        stopped = []
        ext_stops = []
        local_stops = []
        with self.lock:
            for cid, cmd in self.commands.items():
                if cmd.get("session_id") != session_id:
                    continue
                if cmd["status"] != "running" or cmd.get("_stop_in_progress"):
                    continue
                if cmd.get("kind") == "external":
                    ext_stops.append(cid)
                else:
                    cmd["_stop_in_progress"] = True
                    local_stops.append((
                        cid, cmd.get("process"), cmd.get("process_group_id")
                    ))

        try:
            local_outcomes = self._terminate_process_groups([
                (process, process_group_id)
                for _cid, process, process_group_id in local_stops
            ])
        except Exception:
            local_outcomes = [False] * len(local_stops)
        with self.lock:
            to_remove = []
            for (cid, _process, _process_group_id), stopped_ok in zip(
                    local_stops, local_outcomes):
                cmd = self.commands.get(cid)
                if cmd is None:
                    continue
                if not self._finalize_stop_state(cmd, stopped_ok):
                    continue
                stopped.append({
                    "id": cmd["id"],
                    "command": cmd["command"],
                    "cwd": cmd["cwd"],
                    "output_lines": len(cmd["output"])
                })
                if by_user:
                    cmd["_stopped_by_user"] = True
                    cmd["background"] = True  # 确保结果被持久化
                else:
                    to_remove.append((cid, cmd.get("sessions_dir"), cmd.get("session_id")))
        for cid, directory, sid in to_remove:
            self._drop_commands([cid], directory, sid)
        for cid in ext_stops:
            snapshot = self.stop_command(cid, by_user=by_user)
            if snapshot and snapshot.get("status") in ("done", "stopped"):
                stopped.append(snapshot)
        return stopped

_CMD_MANAGER = CommandManager()

@register_tool(category="Agent", name_cn="执行命令", risk_level="high")
class Bash:
    def execute(self, command: str, blocking: bool = True, cwd: Optional[str] = None,
                timeout: int = MAX_COMMAND_TIMEOUT_MS,
                description: Optional[str] = None) -> str:
        """执行诊断、测试、构建等有限 Shell 命令；不支持交互输入或常驻程序。
        同步等待最多 20 秒，超时转后台；状态按轮更新，结束后自动返回结果。
        禁止轮询或用延时命令等待。
        长任务保留原生进度；自组织命令或脚本在开始、阶段切换、关键进展、重试、完成或失败时输出简短日志，
        包含当前动作和实际计数或结果，换行并及时刷新；禁止刷屏、虚构进度或输出敏感信息。
        Args:
            command: Shell 命令，支持 &&、; 和 ||。
            blocking: true 最多同步等待 20 秒；false 立即后台执行。
            cwd: 工作目录；省略时使用当前工作区目录。
            timeout: 毫秒，最多 1800000（30 分钟），0 不限；超时终止命令及受管进程组，后台同样生效。
            description: 展示用简短命令说明。
        """
        AUTO_BG_THRESHOLD = 20

        if _is_rm_root_disaster(command):
            return bash_result("Bash", {"status": "not_started"}, message="拒绝执行：已拦截。")
        if _BT_CMD_RE.search(command.strip().lower()):
            return bash_result("Bash", {"status": "not_started"}, message=
                "面板操作命令已拦截，未执行。请让用户通过宝塔 Web 界面手动完成。")

        session_id, sessions_dir = _get_session_context()
        
        if not cwd:
            cwd = DEFAULT_CWD
        
        # 命令始终按有限任务管理；blocking 只控制工具是否同步等待。
        no_wait = False
            
        if blocking:
            cmd_id = None
            try:
                cmd_id, err = _CMD_MANAGER.start_command(
                    command, cwd, session_id=session_id, sessions_dir=sessions_dir,
                    no_wait=no_wait, timeout_ms=timeout)
                if err:
                    return bash_result("Bash", {"status": "stopped" if cmd_id else "not_started"},
                                       command_id=cmd_id, message=err)

                start_time = time.monotonic()

                # 轮询等待命令完成
                while time.monotonic() - start_time < AUTO_BG_THRESHOLD:
                    status_info = _CMD_MANAGER.get_status(cmd_id)
                    if not status_info:
                        return bash_result("Bash", command_id=cmd_id, message="命令记录意外丢失，无法确认执行结果。")

                    if status_info["status"] in ("done", "stopped"):
                        # 领取结果的同时清理磁盘条目，避免下一轮把同一次结束再通知一遍
                        claimed = _CMD_MANAGER.get_status_and_claim_if_finished(cmd_id, limit=None)
                        return bash_result("Bash", claimed or status_info, command_id=cmd_id)

                    # 会话停止则终止子进程 + 返回部分输出(≤1s 响应)
                    _stop_ev = getattr(_CMD_SESSION, 'stop_event', None)
                    if _stop_ev is not None and _stop_ev.is_set():
                        with _CMD_MANAGER.lock:
                            cmd_info = _CMD_MANAGER.commands.get(cmd_id)
                            local_stop = None if not cmd_info else (
                                cmd_info.get("process"),
                                cmd_info.get("process_group_id"),
                            )
                        stopped_ok = (local_stop is None or
                                      _CMD_MANAGER._terminate_process_group(*local_stop))
                        if not stopped_ok:
                            return bash_result("Bash", _CMD_MANAGER.get_status(cmd_id, limit=None),
                                command_id=cmd_id, tool_status="error",
                                message="命令停止失败，进程仍由后台管理器继续跟踪。")
                        partial = _CMD_MANAGER._get_command_output(cmd_id)
                        stopped = _CMD_MANAGER.get_status(cmd_id, limit=None) or {"output": partial}
                        stopped["status"] = "stopped"
                        _CMD_MANAGER._drop_commands([cmd_id], sessions_dir, session_id)
                        return bash_result("Bash", stopped, command_id=cmd_id,
                                           message="命令因会话停止而中止。")

                    if _stop_ev is not None:
                        _stop_ev.wait(0.1)
                    else:
                        time.sleep(1)

                # 超过阈值未完成，自动转为后台执行
                snapshot = _CMD_MANAGER.get_status(cmd_id, limit=None)
                if not snapshot:
                    return bash_result("Bash", command_id=cmd_id, message="命令记录丢失，无法确认执行结果。")
                _CMD_MANAGER.promote_to_background(cmd_id)
                if snapshot["status"] != "running":
                    claimed = _CMD_MANAGER.get_status_and_claim_if_finished(cmd_id, limit=None)
                    return bash_result("Bash", claimed or snapshot, command_id=cmd_id)
                return bash_result("Bash", snapshot, command_id=cmd_id, message=
                    f"已达到 {AUTO_BG_THRESHOLD} 秒前台等待时间上限，转为后台执行。{BACKGROUND_TASK_NOTICE}")

            except Exception as e:
                return bash_result("Bash", {"status": "unknown" if cmd_id else "not_started"},
                                   command_id=cmd_id, message=str(e))
        else:
            # 非阻塞模式：直接以 background=True 启动
            cmd_id, err = _CMD_MANAGER.start_command(
                command, cwd, session_id=session_id, sessions_dir=sessions_dir,
                background=True, no_wait=no_wait, timeout_ms=timeout)
            if err:
                return bash_result("Bash", {"status": "stopped" if cmd_id else "not_started"},
                                   command_id=cmd_id, message=err)
                
            snapshot = _CMD_MANAGER.get_status(cmd_id, limit=None)
            if snapshot and snapshot["status"] in ("done", "stopped"):
                _CMD_MANAGER.get_status_and_claim_if_finished(cmd_id, limit=None)
            return bash_result("Bash", snapshot, command_id=cmd_id, message=
                BACKGROUND_TASK_NOTICE if snapshot and snapshot["status"] == "running" else "")

@register_tool(category="Agent", name_cn="查询命令状态", risk_level="low")
class BashStatus:
    def execute(self, command_id: str, output_priority: str = "bottom",
                reason: Optional[str] = None) -> str:
        """仅自动快照不足以诊断或取证时查询状态和输出，禁止轮询或等待。
        复查须在后续轮次提供新的 reason；切换输出方向或改写相同目的不算新诊断。
        未成功执行的检查可修正后重试。
        Args:
            command_id: Bash 返回的命令 ID。
            output_priority: bottom 显示最新行，top 显示最早行。
            reason: 初查可省略；复查须说明新异常、缺失证据或修复验证目的。
        """
        status_info = _CMD_MANAGER.get_status_and_claim_if_finished(
            command_id, output_priority, limit=None
        )
        if not status_info:
            return bash_result("BashStatus", command_id=command_id,
                               message="未找到命令记录，可能已结束并被清理。")
        return bash_result("BashStatus", status_info, command_id=command_id,
            tool_status="done", output_priority=output_priority,
            message=BACKGROUND_TASK_NOTICE if status_info["status"] == "running" else "")

@register_tool(category="Agent", name_cn="终止后台任务", risk_level="medium")
class BashStop:
    def execute(self, command_id: str) -> str:
        """停止已无必要、重复或有证据确认卡住的后台任务，返回实际状态；暂无输出不等于卡住。
        Args:
            command_id: Bash 返回的命令 ID。
        """
        snapshot = _CMD_MANAGER.stop_command(command_id, by_user=False)
        if snapshot:
            return bash_result("BashStop", snapshot, command_id=command_id,
                tool_status="done" if snapshot.get("status") in ("done", "stopped") else "error",
                message=snapshot.get("stop_message") or (
                    "命令已经结束，无需停止。" if snapshot.get("status") == "done" else ""))
        status_info = _CMD_MANAGER.get_status(command_id, limit=None)
        if status_info and status_info.get("status") == "running":
            return bash_result("BashStop", status_info, command_id=command_id, tool_status="error",
                               message="未能确认停止，命令仍在运行并由后台管理器跟踪。")
        if status_info and status_info.get("status") in ("done", "stopped"):
            return bash_result("BashStop", status_info, command_id=command_id, tool_status="done",
                               message="命令已经结束，无需停止。")
        return bash_result("BashStop", command_id=command_id,
                           message="未找到命令记录，可能已结束并被清理。")
