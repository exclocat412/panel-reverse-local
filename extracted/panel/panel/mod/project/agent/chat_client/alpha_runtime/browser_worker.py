"""One-shot Playwright worker for Browser WebCheck.

This file is executed as a child process.  It drops to the dedicated
``bt-ai-browser`` account before importing or launching Playwright.
"""

import base64
import ipaddress
import json
import os
import re
import shutil
import sys
import tempfile
import urllib.parse


PROTOCOL_VERSION = 1
WORKER_USER = "bt-ai-browser"
BROWSER_DATA_DIR = "/var/lib/bt-ai-browser"
BROWSER_CACHE_DIR = os.path.join(BROWSER_DATA_DIR, "ms-playwright")
BROWSER_TMP_DIR = "/tmp/bt-ai-browser"
MAX_INPUT_BYTES = 16 * 1024
MAX_SCREENSHOT_BYTES = 2 * 1024 * 1024
MAX_VISIBLE_TEXT = 12000
MAX_EVENTS = 30
MAX_EVENT_TEXT = 600
MAX_SITE_ORIGINS = 16


def _emit(status, error=None, **values):
    result = {"version": PROTOCOL_VERSION, "status": status}
    if error:
        result["error"] = str(error).replace("\x00", "")[:MAX_EVENT_TEXT]
    result.update(values)
    sys.stdout.write(json.dumps(result, ensure_ascii=True, separators=(",", ":")))
    sys.stdout.flush()


def _port(parsed):
    return parsed.port or (443 if parsed.scheme == "https" else 80)


def _normalize_host(value):
    if not isinstance(value, str) or not value or len(value) > 253:
        raise ValueError("origin host invalid")
    host = value.rstrip(".").lower()
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        labels = host.split(".")
        if (any(not label or len(label) > 63 for label in labels)
                or any(re.match(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$", label) is None
                       for label in labels)):
            raise ValueError("origin host invalid")
        return host


def _scope_url_allowed(url, scope):
    try:
        parsed = urllib.parse.urlsplit(url)
        return (parsed.scheme == scope["scheme"]
                and _normalize_host(parsed.hostname) == scope["host"]
                and _port(parsed) == scope["port"]
                and parsed.username is None and parsed.password is None)
    except (ValueError, UnicodeError):
        return False


def _origin_url(target, origin):
    parsed = urllib.parse.urlsplit(target)
    scheme = origin["scheme"]
    host = origin["host"]
    if ":" in host and not host.startswith("["):
        host = "[{}]".format(host)
    port = origin["port"]
    suffix = "" if port == (443 if scheme == "https" else 80) else ":{}".format(port)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    return "{}://{}{}{}".format(scheme, host, suffix, path)


def _validate_origin(value):
    if not isinstance(value, dict):
        raise ValueError("origin invalid")
    required = ("scheme", "host", "address", "port")
    if set(value) != set(required):
        raise ValueError("origin invalid")
    if (value["scheme"] not in ("http", "https")
            or not isinstance(value["address"], str)
            or isinstance(value["port"], bool)
            or not isinstance(value["port"], int)
            or not 1 <= value["port"] <= 65535):
        raise ValueError("origin invalid")
    try:
        return {
            "scheme": value["scheme"],
            "host": _normalize_host(value["host"]),
            "address": str(ipaddress.ip_address(value["address"])),
            "port": value["port"],
        }
    except ValueError:
        raise ValueError("origin host or address invalid")


def _validate_request(value):
    if not isinstance(value, dict) or value.get("version") != PROTOCOL_VERSION:
        raise ValueError("protocol version invalid")
    allowed_keys = {
        "version", "op", "target", "route", "viewport", "timeout",
        "origin", "origins",
    }
    if any(key not in allowed_keys for key in value):
        raise ValueError("request field invalid")
    if value.get("op") != "check" or value.get("route") not in ("origin", "url"):
        raise ValueError("operation or route invalid")
    target = value.get("target")
    if not isinstance(target, str) or len(target) > 4096:
        raise ValueError("target invalid")
    try:
        parsed = urllib.parse.urlsplit(target)
        port = parsed.port
    except (ValueError, UnicodeError):
        raise ValueError("target invalid")
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or (port is not None and not 1 <= port <= 65535)):
        raise ValueError("target invalid")
    viewport = value.get("viewport")
    if (not isinstance(viewport, dict)
            or viewport not in ({"width": 1440, "height": 900},
                                {"width": 390, "height": 844})):
        raise ValueError("viewport invalid")
    timeout = value.get("timeout")
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= 30:
        raise ValueError("timeout invalid")
    if value["route"] == "url":
        if "origin" in value or "origins" in value:
            raise ValueError("url route does not use origin mappings")
        return value
    origin = _validate_origin(value.get("origin"))
    origins = value.get("origins")
    if not isinstance(origins, list) or not 1 <= len(origins) <= MAX_SITE_ORIGINS:
        raise ValueError("origins invalid")
    normalized = [_validate_origin(item) for item in origins]
    if normalized[0] != origin:
        raise ValueError("primary origin invalid")
    if any(item["address"] != origin["address"]
           or item["scheme"] != origin["scheme"]
           or item["port"] != origin["port"] for item in normalized):
        raise ValueError("origin scope invalid")
    if len({(item["scheme"], item["host"], item["port"])
            for item in normalized}) != len(normalized):
        raise ValueError("duplicate origin invalid")
    value["origin"] = origin
    value["origins"] = normalized
    return value


def _drop_privileges():
    if os.name != "posix":
        raise RuntimeError("Browser Worker requires Linux")
    import pwd
    try:
        account = pwd.getpwnam(WORKER_USER)
    except KeyError:
        raise LookupError("dedicated user {} is not installed".format(WORKER_USER))
    if os.geteuid() == 0:
        os.setgroups([])
        os.setgid(account.pw_gid)
        os.setuid(account.pw_uid)
    if os.geteuid() == 0 or os.geteuid() != account.pw_uid:
        raise RuntimeError("Browser Worker is not running as {}".format(WORKER_USER))
    return account


def _apply_limits(timeout):
    import resource
    resource.setrlimit(resource.RLIMIT_CPU, (timeout + 5, timeout + 5))
    resource.setrlimit(resource.RLIMIT_FSIZE, (8 * 1024 * 1024, 8 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_NOFILE, (256, 256))
    return {"cpu": True, "file_size": True, "open_files": True}


def _event_text(value):
    return str(value).replace("\x00", "")[:MAX_EVENT_TEXT]


def _run_browser(request, account, work_dir, limits):
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import TimeoutError as PlaywrightTimeout
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise LookupError("Playwright is not installed for {}".format(WORKER_USER))

    route_name = request["route"]
    target = request["target"]
    network_scopes = request.get("origins", [])
    navigation_url = (_origin_url(target, request["origin"])
                      if route_name == "origin" else target)
    timeout_ms = request["timeout"] * 1000
    profile_dir = os.path.join(work_dir, "profile")
    os.makedirs(profile_dir)
    console_errors = []
    page_errors = []
    failed_requests = []
    blocked_requests = []

    def append(items, text):
        if len(items) < MAX_EVENTS:
            items.append(_event_text(text))

    def allow_request(url, method="GET"):
        try:
            parsed = urllib.parse.urlsplit(url)
        except (ValueError, UnicodeError):
            return False
        if parsed.scheme in ("data", "blob", "about"):
            return True
        return (method in ("GET", "HEAD", "OPTIONS")
                and ((route_name == "url" and parsed.scheme in ("http", "https"))
                     or any(_scope_url_allowed(url, scope)
                            for scope in network_scopes)))

    with sync_playwright() as playwright:
        launch_args = [
            "--disable-background-networking",
            "--disable-default-apps",
            "--disable-dev-shm-usage",
            "--disable-sync",
            "--no-first-run",
        ]
        resolver_rules = ["MAP {} {}".format(scope["host"], scope["address"])
                          for scope in network_scopes]
        if resolver_rules:
            launch_args.append("--host-resolver-rules=" + ",".join(resolver_rules))
        context = playwright.chromium.launch_persistent_context(
            profile_dir,
            headless=True,
            chromium_sandbox=True,
            accept_downloads=False,
            ignore_https_errors=False,
            service_workers="block",
            viewport=request["viewport"],
            args=launch_args,
        )
        try:
            page = context.pages[0] if context.pages else context.new_page()

            def route_handler(route):
                if allow_request(route.request.url, route.request.method):
                    route.continue_()
                else:
                    append(blocked_requests, "BLOCKED {} {}".format(
                        route.request.method, route.request.url))
                    route.abort("blockedbyclient")

            context.route("**/*", route_handler)
            page.on("console", lambda message: append(
                console_errors, message.text)
                    if message.type == "error" else None)
            page.on("pageerror", lambda error: append(page_errors, error))
            page.on("requestfailed", lambda req: append(
                failed_requests, "{} {}".format(req.method, req.url)))
            page.on("response", lambda response: append(
                failed_requests, "HTTP {} {}".format(response.status, response.url))
                    if response.status >= 400 else None)
            page.on("download", lambda download: download.cancel())
            if hasattr(context, "route_web_socket"):
                context.route_web_socket("**/*", lambda websocket: websocket.close())

            page.goto(navigation_url, wait_until="domcontentloaded", timeout=timeout_ms)
            try:
                page.wait_for_load_state("networkidle", timeout=min(3000, timeout_ms))
            except PlaywrightTimeout:
                pass
            final_url = page.url
            if not allow_request(final_url):
                raise RuntimeError("final URL left the authorized browser scope")
            title = page.title()[:500]
            try:
                visible_text = page.locator("body").inner_text(timeout=1000)
            except PlaywrightError:
                visible_text = ""
            visible_text = str(visible_text).replace("\x00", "")[:MAX_VISIBLE_TEXT]
            screenshot = page.screenshot(
                type="png", full_page=False, animations="disabled")
            if len(screenshot) > MAX_SCREENSHOT_BYTES:
                raise RuntimeError("screenshot exceeds size limit")
        finally:
            context.close()

    return {
        "version": PROTOCOL_VERSION,
        "status": "available",
        "route": route_name,
        "worker": {
            "uid": os.geteuid(),
            "user": account.pw_name,
            "sandbox": True,
            "limits": limits,
        },
        "final_url": final_url,
        "title": title,
        "visible_text": visible_text,
        "console_errors": console_errors,
        "page_errors": page_errors,
        "failed_requests": failed_requests,
        "blocked_requests": blocked_requests,
        "screenshot": base64.b64encode(screenshot).decode("ascii"),
    }


def main():
    raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        _emit("failed", "request exceeds size limit")
        return 2
    try:
        request = _validate_request(json.loads(raw.decode("utf-8")))
    except (ValueError, UnicodeDecodeError) as error:
        _emit("failed", error)
        return 2
    try:
        account = _drop_privileges()
    except LookupError as error:
        _emit("not_installed", error)
        return 0
    except (OSError, RuntimeError) as error:
        _emit("failed", error)
        return 1

    work_dir = None
    try:
        limits = _apply_limits(request["timeout"])
        work_dir = tempfile.mkdtemp(prefix="bt-ai-browser-", dir=BROWSER_TMP_DIR)
        os.environ.clear()
        os.environ.update({
            "HOME": work_dir,
            "TMPDIR": work_dir,
            "XDG_CACHE_HOME": os.path.join(work_dir, "cache"),
            "XDG_CONFIG_HOME": os.path.join(work_dir, "config"),
            "PATH": "/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "PLAYWRIGHT_BROWSERS_PATH": BROWSER_CACHE_DIR,
        })
        result = _run_browser(request, account, work_dir, limits)
        sys.stdout.write(json.dumps(result, ensure_ascii=True, separators=(",", ":")))
        sys.stdout.flush()
        return 0
    except LookupError as error:
        _emit("not_installed", error)
        return 0
    except Exception as error:
        _emit("failed", error)
        return 1
    finally:
        if work_dir:
            shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
