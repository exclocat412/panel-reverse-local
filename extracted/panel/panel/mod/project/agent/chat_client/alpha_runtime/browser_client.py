"""Browser WebCheck 的受限一次性 Worker 客户端。"""

import base64
import hashlib
import ipaddress
import json
import os
import re
import secrets
import signal
import shutil
import subprocess
import time
import urllib.parse


PROTOCOL_VERSION = 1
MAX_REQUEST_BYTES = 16 * 1024
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_SCREENSHOT_BYTES = 2 * 1024 * 1024
MAX_VISIBLE_TEXT = 12000
MAX_EVENT_TEXT = 600
MAX_EVENTS = 30
MAX_SITE_ORIGINS = 16
VIEWPORTS = {
    "default": {"width": 1440, "height": 900},
    "desktop": {"width": 1440, "height": 900},
    "mobile": {"width": 390, "height": 844},
}
CGROUP_ROOT = "/sys/fs/cgroup"
CGROUP_MEMORY_MAX = 512 * 1024 * 1024
CGROUP_PIDS_MAX = 256
BROWSER_LOCK_PATH = \
    "/var/lib/bt-ai-browser/browser_worker.lock"
BROWSER_WORKER_PATH = \
    "/var/lib/bt-ai-browser/browser_worker.py"


class BrowserWorkerError(Exception):
    pass


def _clip_text(value, limit):
    if not isinstance(value, str):
        return ""
    return value.replace("\x00", "")[:limit]


def _fingerprint(values):
    payload = "\n".join(sorted(values)).encode("utf-8")
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _validate_http_url(value):
    if not isinstance(value, str) or not value or len(value) > 4096:
        raise BrowserWorkerError("浏览器目标 URL 无效")
    try:
        parsed = urllib.parse.urlsplit(value)
        host = parsed.hostname
        port = parsed.port
    except (ValueError, UnicodeError):
        raise BrowserWorkerError("浏览器目标 URL 无法解析")
    if parsed.scheme not in ("http", "https") or not host:
        raise BrowserWorkerError("浏览器目标必须是 HTTP/HTTPS URL")
    if parsed.username is not None or parsed.password is not None:
        raise BrowserWorkerError("浏览器目标 URL 不允许包含 userinfo")
    if port is not None and not 1 <= port <= 65535:
        raise BrowserWorkerError("浏览器目标端口无效")
    return value


def _normalize_host(value):
    if not isinstance(value, str) or not value or len(value) > 253:
        raise BrowserWorkerError("origin host 无效")
    host = value.rstrip(".").lower()
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        labels = host.split(".")
        if (any(not label or len(label) > 63 for label in labels)
                or any(re.match(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$", label) is None
                       for label in labels)):
            raise BrowserWorkerError("origin host 无效")
        return host


def _validate_origin(origin):
    if not isinstance(origin, dict):
        raise BrowserWorkerError("origin 路由缺少受信任映射")
    scheme = origin.get("scheme") or "http"
    host = origin.get("host")
    address = origin.get("address")
    port = origin.get("port") or (443 if scheme == "https" else 80)
    if scheme not in ("http", "https"):
        raise BrowserWorkerError("origin scheme 无效")
    if not isinstance(address, str) or not address or len(address) > 64:
        raise BrowserWorkerError("origin address 无效")
    try:
        address = str(ipaddress.ip_address(address))
    except ValueError:
        raise BrowserWorkerError("origin address 无效")
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise BrowserWorkerError("origin port 无效")
    return {
        "scheme": scheme,
        "host": _normalize_host(host),
        "address": address,
        "port": port,
    }


def _validate_site_origins(origin, allowed_origins):
    primary = _validate_origin(origin)
    values = [primary] if allowed_origins is None else allowed_origins
    if not isinstance(values, (list, tuple)) or not 1 <= len(values) <= MAX_SITE_ORIGINS:
        raise BrowserWorkerError("站点 origin 列表无效")
    result = []
    seen = set()
    for value in values:
        item = _validate_origin(value)
        if (item["address"] != primary["address"]
                or item["scheme"] != primary["scheme"]
                or item["port"] != primary["port"]):
            raise BrowserWorkerError("站点 origin 超出受信任地址或协议")
        key = (item["scheme"], item["host"], item["port"])
        if key not in seen:
            seen.add(key)
            result.append(item)
    primary_key = (primary["scheme"], primary["host"], primary["port"])
    if not result or (result[0]["scheme"], result[0]["host"], result[0]["port"]) != primary_key:
        raise BrowserWorkerError("主 origin 必须位于站点列表首位")
    return primary, result


def build_browser_request(target, route="origin", viewport=None, timeout=20,
                          origin=None, allowed_origins=None):
    if route not in ("origin", "url"):
        raise BrowserWorkerError("browser route 必须是 origin 或 url")
    viewport_name = str(viewport or "default").lower()
    if viewport_name not in VIEWPORTS:
        raise BrowserWorkerError("viewport 必须是 desktop、mobile 或 default")
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= 30:
        raise BrowserWorkerError("browser timeout 必须是 1-30 秒的整数")
    request = {
        "version": PROTOCOL_VERSION,
        "op": "check",
        "target": _validate_http_url(target),
        "route": route,
        "viewport": dict(VIEWPORTS[viewport_name]),
        "timeout": timeout,
    }
    if route == "origin":
        request["origin"], request["origins"] = _validate_site_origins(origin, allowed_origins)
    raw = json.dumps(request, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_REQUEST_BYTES:
        raise BrowserWorkerError("浏览器请求超过大小上限")
    return request, raw


def _minimal_env():
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "PYTHONIOENCODING": "utf-8",
    }
    if os.name == "nt" and os.environ.get("SystemRoot"):
        env["SystemRoot"] = os.environ["SystemRoot"]
    return env


def _terminate_process(process):
    try:
        if os.name != "nt":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except (OSError, ProcessLookupError):
        pass


def _write_limit(path, value):
    with open(path, "w", encoding="ascii") as handle:
        handle.write(str(value))


def _attach_cgroup(pid):
    """在发送请求前将阻塞于 stdin 的 Worker 放入独立 cgroup v2。"""
    if os.name == "nt":
        return None
    if not os.path.isfile(os.path.join(CGROUP_ROOT, "cgroup.controllers")):
        raise BrowserWorkerError("Browser Worker 需要 cgroup v2 资源隔离")
    task_path = os.path.join(CGROUP_ROOT, "bt-ai-browser-{}".format(pid))
    try:
        os.mkdir(task_path, 0o755)
        _write_limit(os.path.join(task_path, "memory.max"), CGROUP_MEMORY_MAX)
        swap_path = os.path.join(task_path, "memory.swap.max")
        if os.path.isfile(swap_path):
            _write_limit(swap_path, 0)
        _write_limit(os.path.join(task_path, "pids.max"), CGROUP_PIDS_MAX)
        _write_limit(os.path.join(task_path, "cgroup.procs"), pid)
        return task_path
    except (OSError, ValueError) as error:
        _cleanup_cgroup(task_path)
        raise BrowserWorkerError("Browser Worker 无法建立资源隔离：{}".format(error))


def _cleanup_cgroup(task_path):
    if not task_path:
        return
    try:
        kill_path = os.path.join(task_path, "cgroup.kill")
        if os.path.isfile(kill_path):
            _write_limit(kill_path, 1)
    except OSError:
        pass
    try:
        os.rmdir(task_path)
    except OSError:
        pass


class _BrowserProcess:
    """统一直接 cgroup 与 systemd transient unit 的进程生命周期。"""

    def __init__(self, process, cgroup_path=None, systemd_unit=None,
                 systemctl_path=None):
        self.process = process
        self.cgroup_path = cgroup_path
        self.systemd_unit = systemd_unit
        self.systemctl_path = systemctl_path
        self.isolated = bool(cgroup_path or systemd_unit)

    def communicate(self, raw, timeout):
        return self.process.communicate(raw, timeout=timeout)

    def terminate(self):
        if self.systemd_unit and self.systemctl_path:
            try:
                subprocess.run(
                    [self.systemctl_path, "kill", "--kill-who=all",
                     "--signal=SIGKILL", self.systemd_unit],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, timeout=5,
                    env=_minimal_env(), check=False)
            except (OSError, subprocess.SubprocessError):
                pass
        _terminate_process(self.process)

    def cleanup(self):
        _cleanup_cgroup(self.cgroup_path)

    def stop_and_drain(self):
        self.terminate()
        try:
            self.communicate(None, timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass


class BrowserLauncher:
    """只用固定命令启动受限 Worker；隔离不可建立时失败关闭。"""

    def __init__(self, worker_user="bt-ai-browser"):
        self.worker_user = worker_user

    @staticmethod
    def _popen(command, worker_path):
        kwargs = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "cwd": os.path.dirname(worker_path),
            "env": _minimal_env(),
        }
        if os.name != "nt":
            kwargs["start_new_session"] = True
        return subprocess.Popen(command, **kwargs)

    def _launch_direct(self, command, worker_path):
        process = self._popen(command, worker_path)
        cgroup_path = None
        try:
            cgroup_path = _attach_cgroup(process.pid)
            return _BrowserProcess(process, cgroup_path=cgroup_path)
        except BaseException:
            _terminate_process(process)
            process.communicate()
            _cleanup_cgroup(cgroup_path)
            raise

    def _systemd_command(self, command, timeout):
        systemd_run = shutil.which("systemd-run")
        systemctl = shutil.which("systemctl")
        if not systemd_run or not systemctl:
            raise BrowserWorkerError("systemd transient unit 不可用")
        unit = "bt-ai-browser-{}-{}.service".format(os.getpid(), secrets.token_hex(4))
        return unit, systemctl, [
            systemd_run,
            "--quiet", "--pipe", "--wait", "--collect",
            "--service-type=exec", "--unit={}".format(unit),
            "--property=User={}".format(self.worker_user),
            "--property=MemoryMax={}".format(CGROUP_MEMORY_MAX),
            "--property=MemorySwapMax=0",
            "--property=TasksMax={}".format(CGROUP_PIDS_MAX),
            "--property=KillMode=control-group",
            "--property=RuntimeMaxSec={}".format(timeout + 5),
            "--setenv=PYTHONIOENCODING=utf-8",
            "--setenv=LANG=C.UTF-8",
        ] + command

    def _launch_systemd(self, command, worker_path, timeout):
        unit, systemctl, systemd_command = self._systemd_command(command, timeout)
        process = self._popen(systemd_command, worker_path)
        return _BrowserProcess(process, systemd_unit=unit, systemctl_path=systemctl)

    def launch(self, command, worker_path, timeout):
        if os.name == "nt":
            raise BrowserWorkerError("Browser Worker 需要 Linux 资源隔离")
        try:
            return self._launch_direct(command, worker_path)
        except (OSError, BrowserWorkerError) as direct_error:
            try:
                return self._launch_systemd(command, worker_path, timeout)
            except (OSError, BrowserWorkerError) as systemd_error:
                raise BrowserWorkerError(
                    "Browser Worker 无法建立资源隔离：direct={}；systemd={}".format(
                        direct_error, systemd_error))


class _BrowserSlot:
    """跨进程串行化浏览器任务，保证全局最多一个 Worker。"""

    def __init__(self, path=BROWSER_LOCK_PATH):
        self.path = path
        self.handle = None

    def acquire(self, timeout):
        if os.name == "nt":
            return
        try:
            import fcntl
            self.handle = open(self.path, "a+b")
        except (ImportError, OSError) as error:
            raise BrowserWorkerError("Browser Worker 全局锁不可用：{}".format(error))
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(self.handle.fileno(),
                            fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    self.release()
                    raise BrowserWorkerError("Browser Worker 正在被其他任务使用")
                time.sleep(0.05)
            except OSError as error:
                self.release()
                raise BrowserWorkerError("Browser Worker 全局锁不可用：{}".format(error))

    def release(self):
        if self.handle is None:
            return
        try:
            import fcntl
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        except (ImportError, OSError):
            pass
        try:
            self.handle.close()
        finally:
            self.handle = None


def _events(value):
    if not isinstance(value, list):
        return []
    events = {
        _clip_text(item, MAX_EVENT_TEXT)
        for item in value[:MAX_EVENTS]
        if isinstance(item, str) and item
    }
    return sorted(item for item in events if item)


def normalize_browser_response(response, expected_route):
    if not isinstance(response, dict) or response.get("version") != PROTOCOL_VERSION:
        raise BrowserWorkerError("浏览器 Worker 响应协议无效")
    status = response.get("status")
    if status in ("not_installed", "failed"):
        return {
            "browser_status": status,
            "error": _clip_text(response.get("error"), MAX_EVENT_TEXT)
            or "Browser Worker 不可用",
        }
    if status != "available" or response.get("route") != expected_route:
        raise BrowserWorkerError("浏览器 Worker 响应状态无效")
    identity = response.get("worker")
    if (not isinstance(identity, dict) or identity.get("sandbox") is not True
            or identity.get("user") != "bt-ai-browser"
            or identity.get("uid") in (None, 0, "0")):
        raise BrowserWorkerError("浏览器 Worker 未通过低权限/Sandbox 校验")
    limits = identity.get("limits")
    required_limits = ("cpu", "file_size", "open_files", "processes", "memory")
    if not isinstance(limits, dict) or any(limits.get(key) is not True
                                           for key in required_limits):
        raise BrowserWorkerError("浏览器 Worker 未通过资源限制校验")

    screenshot_url = None
    screenshot = response.get("screenshot")
    if screenshot is not None:
        if not isinstance(screenshot, str) or len(screenshot) > MAX_SCREENSHOT_BYTES * 2:
            raise BrowserWorkerError("浏览器截图超过上限")
        try:
            screenshot_bytes = base64.b64decode(screenshot, validate=True)
        except (ValueError, TypeError):
            raise BrowserWorkerError("浏览器截图编码无效")
        if (not screenshot_bytes or len(screenshot_bytes) > MAX_SCREENSHOT_BYTES
                or not screenshot_bytes.startswith(b"\x89PNG\r\n\x1a\n")):
            raise BrowserWorkerError("浏览器截图内容无效")
        screenshot_url = "data:image/png;base64," + screenshot

    visible_text = _clip_text(response.get("visible_text"), MAX_VISIBLE_TEXT)
    console_errors = _events(response.get("console_errors"))
    page_errors = _events(response.get("page_errors"))
    failed_requests = _events(response.get("failed_requests"))
    blocked_requests = _events(response.get("blocked_requests"))
    return {
        "browser_status": "available",
        "route": expected_route,
        "final_url": _clip_text(response.get("final_url"), 4096),
        "title": _clip_text(response.get("title"), 500),
        "visible_text": visible_text,
        "visible_text_hash": _fingerprint([visible_text]),
        "console_errors": console_errors,
        "page_errors": page_errors,
        "failed_requests": failed_requests,
        "blocked_requests": blocked_requests,
        "browser_coverage": "partial" if blocked_requests else "full",
        "console_fingerprint": _fingerprint(console_errors + page_errors),
        "network_fingerprint": _fingerprint(failed_requests + blocked_requests),
        "screenshot_url": screenshot_url,
    }


class BrowserWorkerClient:
    """只调用仓库内固定 Worker；不从模型或服务配置接收命令。"""

    def __init__(self, enabled=False, worker_path=None, python_executable=None,
                 launcher=None, lock_path=None):
        self.enabled = enabled is True
        self.worker_path = worker_path or BROWSER_WORKER_PATH
        self.python_executable = python_executable or os.path.join(
            "/var/lib/bt-ai-browser", "venv", "bin", "python3")
        self.launcher = launcher or BrowserLauncher()
        self.lock_path = lock_path or BROWSER_LOCK_PATH

    def check(self, target, route="origin", viewport=None, timeout=20,
              origin=None, allowed_origins=None):
        if not self.enabled:
            return {"browser_status": "unavailable", "error": "Browser WebCheck 未启用"}
        if not os.path.isfile(self.worker_path):
            return {"browser_status": "not_installed", "error": "Browser Worker 未安装"}
        if (not os.path.isfile(self.python_executable)
                or not os.access(self.python_executable, os.X_OK)):
            return {"browser_status": "not_installed", "error": "Browser Worker 运行环境未安装"}
        _request, raw = build_browser_request(
            target, route=route, viewport=viewport, timeout=timeout,
            origin=origin, allowed_origins=allowed_origins)
        slot = _BrowserSlot(self.lock_path)
        try:
            slot.acquire(timeout + 5)
            return self._check_locked(raw, route, timeout)
        except BrowserWorkerError as error:
            return {"browser_status": "failed", "error": str(error)}
        finally:
            slot.release()

    def _check_locked(self, raw, route, timeout):
        command = [self.python_executable, self.worker_path]
        try:
            process = self.launcher.launch(command, self.worker_path, timeout)
        except (OSError, BrowserWorkerError) as error:
            return {"browser_status": "failed", "error": str(error)}
        try:
            stdout, _stderr = process.communicate(raw, timeout=timeout + 5)
        except subprocess.TimeoutExpired:
            process.stop_and_drain()
            return {"browser_status": "failed", "error": "Browser Worker 超时"}
        except BaseException:
            process.stop_and_drain()
            raise
        finally:
            process.cleanup()
        if len(stdout) > MAX_RESPONSE_BYTES:
            return {"browser_status": "failed", "error": "Browser Worker 响应超过上限"}
        if not stdout:
            return {"browser_status": "failed", "error": "Browser Worker 未返回结果"}
        try:
            response = json.loads(stdout.decode("utf-8"))
            identity = response.get("worker") if isinstance(response, dict) else None
            if isinstance(identity, dict):
                limits = identity.get("limits")
                if isinstance(limits, dict):
                    limits["memory"] = process.isolated
                    limits["processes"] = process.isolated
            return normalize_browser_response(response, route)
        except (ValueError, UnicodeDecodeError, BrowserWorkerError) as error:
            return {"browser_status": "failed", "error": str(error)}
