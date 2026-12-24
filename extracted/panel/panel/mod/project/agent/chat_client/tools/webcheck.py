"""WebCheck：直接访问传入的 HTTP(S) URL，返回页面检查结果。"""

import hashlib
import re
import ssl
import time
import urllib.parse

import requests
from urllib3 import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import HTTPError as Urllib3Error
from urllib3.exceptions import SSLError as Urllib3SSLError
from urllib3.exceptions import TimeoutError as Urllib3TimeoutError
from urllib3.util import Timeout

from typing import Dict, List, Optional

from . import register_tool
from .base import _xml_response
from ..alpha_runtime.tool_result import MultimodalToolResult


def _normalized_url(url):
    """返回可稳定使用的 HTTP(S) URL。"""
    if not isinstance(url, str) or not url or len(url) > 4096:
        return None
    url = url.strip()
    if re.search(r"[\x00-\x1f\x7f]", url):
        return None
    try:
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname
        if scheme not in ("http", "https") or not host:
            return None
        if parsed.username is not None or parsed.password is not None:
            return None
        port = parsed.port
        if port is not None and not 1 <= port <= 65535:
            return None
        if re.search(r"[\s\\]", host):
            return None
        host = host.encode("idna").decode("ascii")
    except (ValueError, UnicodeError):
        return None
    default_port = 443 if scheme == "https" else 80
    host = host.lower()
    netloc = "[{}]".format(host) if ":" in host else host
    if port and port != default_port:
        netloc += ":{}".format(port)
    return urllib.parse.urlunsplit((scheme, netloc, parsed.path or "/", parsed.query, parsed.fragment))


class WebCheckError(Exception):
    """URL 解析或资源限制错误。"""


# ============================================================================
# HTTP 获取（手动重定向 + 大小/时长上限）
# ============================================================================

MAX_RESPONSE_BYTES = 5 * 1024 * 1024   # 5MB
MAX_TOTAL_SECONDS = 30.0               # 总墙钟上限
MAX_REDIRECTS = 5                      # 重定向跳数上限
_CONNECT_TIMEOUT = 10.0
_READ_TIMEOUT = 10.0
# 需跟随的显式重定向状态码（与 requests.is_redirect 语义一致，但显式判定以便单测）。
_REDIRECT_STATI = frozenset({301, 302, 303, 307, 308})

_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

_CACHE_HEADER_KEYS = (
    "cache-control", "expires", "age", "etag", "last-modified",
    "x-cache", "x-cache-status", "cf-cache-status",
)


class _HTTPTransport:
    """按 URL 的主机名和端口直接连接，不使用环境代理。"""

    class _Response:
        """将 urllib3 响应收口为 ``_http_fetch`` 使用的最小接口。"""

        def __init__(self, response, pool, url):
            self._response = response
            self._pool = pool
            self.status_code = response.status
            self.headers = response.headers
            self.url = url

        def iter_content(self, chunk_size=8192):
            yield from self._response.stream(
                amt=chunk_size, decode_content=True)

        def close(self):
            try:
                self._response.close()
            finally:
                self._pool.close()

    def __init__(self, started_at):
        self._deadline = started_at + MAX_TOTAL_SECONDS

    @staticmethod
    def _host_header(host, port, scheme):
        display = "[{}]".format(host) if ":" in host else host
        default_port = 443 if scheme == "https" else 80
        return (display if port == default_port else
                "{}:{}".format(display, port))

    @staticmethod
    def _request_target(parsed):
        target = urllib.parse.urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
        return requests.utils.requote_uri(target)

    def timeout(self):
        """返回当前剩余总预算，连接、读取都不能越过同一截止时间。"""
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise WebCheckError("总时长超过 {} 秒限制".format(int(MAX_TOTAL_SECONDS)))
        return Timeout(
            total=remaining,
            connect=min(_CONNECT_TIMEOUT, remaining),
            read=min(_READ_TIMEOUT, remaining),
        )

    def get(self, url, headers, timeout):
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        request_headers = dict(headers or {})
        request_headers["Host"] = self._host_header(host, port, parsed.scheme)
        pool = None
        try:
            if parsed.scheme == "https":
                pool = HTTPSConnectionPool(
                    host, port=port, maxsize=1, block=True,
                    cert_reqs=ssl.CERT_REQUIRED,
                    ca_certs=requests.certs.where(),
                )
            else:
                pool = HTTPConnectionPool(host, port=port, maxsize=1, block=True)
            response = pool.urlopen(
                "GET", self._request_target(parsed), headers=request_headers,
                redirect=False, preload_content=False, decode_content=True,
                retries=False, timeout=timeout,
            )
            return self._Response(response, pool, url)
        except (OSError, ssl.SSLError, Urllib3Error) as error:
            if pool is not None:
                pool.close()
            if isinstance(error, (ssl.SSLError, Urllib3SSLError)):
                raise requests.exceptions.SSLError(str(error))
            if isinstance(error, Urllib3TimeoutError):
                raise requests.exceptions.Timeout(str(error))
            raise requests.exceptions.ConnectionError(str(error))


def _cache_headers(headers: Dict) -> Dict:
    return {key: str(headers[key]) for key in _CACHE_HEADER_KEYS
            if key in headers}


def _http_fetch(url: str, headers: Optional[Dict] = None) -> Dict:
    """直接 GET 页面，跟随 HTTP(S) 重定向，限制响应大小和请求时长。"""
    start = time.monotonic()
    transport = _HTTPTransport(start)
    current = url
    redirect_chain: List[str] = []
    request_headers = dict(headers or _DEFAULT_HEADERS)
    for _ in range(MAX_REDIRECTS + 1):
        elapsed = time.monotonic() - start
        if elapsed >= MAX_TOTAL_SECONDS:
            raise WebCheckError("总时长超过 {} 秒限制".format(int(MAX_TOTAL_SECONDS)))
        normalized = _normalized_url(current)
        if normalized is None:
            raise WebCheckError("URL 或重定向地址必须是有效的 HTTP/HTTPS URL")
        current = normalized
        resp = transport.get(
            current, headers=request_headers, timeout=transport.timeout())
        redirect_chain.append(current)
        location = resp.headers.get("Location")
        if resp.status_code in _REDIRECT_STATI and location:
            try:
                current = urllib.parse.urljoin(current, location)
            except (ValueError, UnicodeError):
                raise WebCheckError("重定向地址无法解析")
            finally:
                resp.close()
            continue
        break
    else:
        raise WebCheckError("重定向超过 {} 跳上限".format(MAX_REDIRECTS))

    try:
        body = b""
        for chunk in resp.iter_content(chunk_size=8192):
            if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                raise WebCheckError("响应超过 {} 字节上限".format(MAX_RESPONSE_BYTES))
            body += chunk
            if time.monotonic() - start > MAX_TOTAL_SECONDS:
                raise WebCheckError("总时长超过 {} 秒限制".format(int(MAX_TOTAL_SECONDS)))
        result = {
            "status": resp.status_code,
            "final_url": resp.url or current,
            "redirect_chain": redirect_chain,
            "headers": {key.lower(): value for key, value in resp.headers.items()},
            "body": body,
        }
    finally:
        resp.close()
    return result


# ============================================================================
# 内容提取与稳定指纹
# ============================================================================

def _decode_text(body: bytes, content_type: str) -> str:
    encoding = None
    match = re.search(r"charset=([\w-]+)", (content_type or "").lower())
    if match:
        encoding = match.group(1)
    if not encoding:
        match = re.search(
            rb"<meta[^>]*charset=[\"']?([\w-]+)", body, re.I)
        if match:
            encoding = match.group(1).decode("ascii", errors="ignore")
    if not encoding:
        encoding = "utf-8"
    try:
        return body.decode(encoding)
    except (LookupError, UnicodeDecodeError):
        try:
            return body.decode("gb18030")
        except UnicodeDecodeError:
            return body.decode("utf-8", errors="replace")


def _extract_title(html: str) -> str:
    match = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    if not match:
        return ""
    return re.sub(r"\s+", " ", match.group(1)).strip()


def _body_summary(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text[:400] + ("..." if len(text) > 400 else "")


def _summarize(route: str, request_url: str, fetch: Dict) -> Dict:
    body = fetch.get("body") or b""
    headers = fetch.get("headers") or {}
    content_type = headers.get("content-type", "")
    text = _decode_text(body, content_type)
    title = _extract_title(text) if "text/html" in content_type.lower() else ""
    body_hash = "sha256:" + hashlib.sha256(body).hexdigest()
    title_hash = ("sha256:" + hashlib.sha256(title.encode("utf-8")).hexdigest()
                  if title else "")
    return {
        "route": route,
        "request_url": request_url,
        "final_url": fetch.get("final_url", request_url),
        "redirect_chain": fetch.get("redirect_chain") or [],
        "status": fetch.get("status"),
        "title": title,
        "content_type": content_type,
        "cache_headers": _cache_headers(headers),
        "body_hash": body_hash,
        "title_hash": title_hash,
        "body_summary": _body_summary(text),
    }


def _stable_fingerprint(results: List[Dict]) -> str:
    """只根据页面结果生成稳定投影，不读取项目状态。"""
    parts = []
    for item in results:
        parts.append("|".join([
            item.get("route", ""),
            item.get("final_url", ""),
            str(item.get("status", "")),
            item.get("body_hash", ""),
            item.get("title_hash", ""),
        ]))
    payload = "\n".join(parts)
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _browser_fingerprint(results: List[Dict]) -> str:
    """浏览器稳定投影不包含截图、临时目录或 Worker 运行信息。"""
    parts = []
    for item in results:
        parts.append("|".join([
            item.get("route", ""),
            item.get("final_url", ""),
            item.get("visible_text_hash", ""),
            item.get("console_fingerprint", ""),
            item.get("network_fingerprint", ""),
        ]))
    return "sha256:" + hashlib.sha256(
        "\n".join(parts).encode("utf-8")).hexdigest()


def _run_browser_checks(client, target: str, http_results: List[Dict],
                        viewport):
    if client is None:
        return [], "unavailable", None
    browser_results = []
    fallback_status = "unavailable"
    fallback_error = None
    seen = set()
    for item in http_results:
        route = item.get("route")
        if route != "url" or route in seen or "error" in item:
            continue
        seen.add(route)
        try:
            result = client.check(
                target, route=route, viewport=viewport, timeout=20,
            )
        except Exception as error:
            result = {"browser_status": "failed", "error": str(error)}
        if not isinstance(result, dict):
            result = {"browser_status": "failed", "error": "Browser Worker 返回格式无效"}
        status = result.get("browser_status")
        if status == "available":
            browser_results.append(result)
        elif status in ("failed", "not_installed", "unavailable"):
            if status == "failed" or fallback_status == "unavailable":
                fallback_status = status
                fallback_error = result.get("error")
    if browser_results:
        return browser_results, "available", fallback_error
    return [], fallback_status, fallback_error


# ============================================================================
# 路由编排
# ============================================================================

def _run_route(route: str, request_url: str) -> Dict:
    """执行单路由；任何失败都降级为结构化 error 项，不抛给模型。"""
    try:
        fetch = _http_fetch(request_url)
    except WebCheckError as exc:
        return {"route": route, "request_url": request_url, "error": str(exc)}
    except requests.exceptions.SSLError as exc:
        return {"route": route, "request_url": request_url,
                "error": "TLS 错误未忽略：{}".format(str(exc))}
    except requests.exceptions.Timeout:
        return {"route": route, "request_url": request_url, "error": "请求超时"}
    except (requests.exceptions.RequestException, Urllib3Error, OSError) as exc:
        return {"route": route, "request_url": request_url,
                "error": "请求失败：{}".format(str(exc))}
    return _summarize(route, request_url, fetch)


def _overall_status(results: List[Dict]) -> str:
    errors = sum(1 for item in results if "error" in item)
    if errors == len(results):
        return "failed"
    if errors == 0:
        return "passed"
    return "partial"


def _not_executed(reason: str, recovery: Optional[str] = None) -> str:
    """统一表达未发起有效检查，避免模型把门禁或参数问题解释为站点故障。"""
    details = (
        "check_execution: not_executed\n"
        "check_reason: {}\n"
        "check_note: 请求未执行；此结果不代表站点故障或修改未生效。".format(
            reason)
    )
    if recovery:
        details += "\nrecovery: {}".format(recovery)
    return _xml_response("WebCheck", "error", details)


def _format_result(url: str, results: List[Dict],
                   viewport_note: str,
                   check_status: str,
                   browser_results=None, browser_status="unavailable",
                   browser_error=None) -> str:
    execution = "complete" if check_status == "passed" else check_status
    lines = [
        "target: {}".format(url),
        "check_execution: {}".format(execution),
    ]
    if check_status == "failed":
        lines.append(
            "check_note: 未取得有效页面结果；请求失败不等同于站点故障，"
            "也不能证明修改未生效")
    elif check_status == "partial":
        lines.append(
            "check_note: 仅部分路线取得有效页面结果；结论只适用于成功路线")
    elif any(item.get("status") in (401, 403) for item in results):
        lines.append(
            "check_note: 页面要求鉴权；当前结果仅反映未登录访问状态，"
            "不能判断登录后的页面是否正常")
    elif any(item.get("status", 0) >= 400 for item in results):
        lines.append(
            "check_note: 已取得 HTTP 错误响应；检查本身已完成，"
            "但该响应不能单独证明代码修改失败")
    for item in results:
        if "error" in item:
            lines.append("- route={} ERROR: {}".format(
                item.get("route", ""), item["error"]))
            continue
        lines.append("- route={} status={} final_url={}".format(
            item.get("route", ""), item.get("status"), item.get("final_url")))
        chain = item.get("redirect_chain") or []
        if len(chain) > 1:
            lines.append("  redirects: {}".format(" -> ".join(chain)))
        if item.get("title"):
            lines.append("  title: {}".format(item["title"]))
        if item.get("content_type"):
            lines.append("  content_type: {}".format(item["content_type"]))
        if item.get("cache_headers"):
            cache = ", ".join("{}={}".format(k, v)
                              for k, v in item["cache_headers"].items())
            lines.append("  cache: {}".format(cache))
        if item.get("body_summary"):
            lines.append("  body: {}".format(item["body_summary"]))
    for item in browser_results or []:
        lines.append("- browser_route={} final_url={}".format(
            item.get("route", ""), item.get("final_url", "")))
        if item.get("title"):
            lines.append("  browser_title: {}".format(item["title"]))
        if item.get("visible_text"):
            visible = re.sub(r"\s+", " ", item["visible_text"]).strip()
            lines.append("  visible_text: {}".format(
                visible[:2000] + ("..." if len(visible) > 2000 else "")))
        for key in ("console_errors", "page_errors", "failed_requests", "blocked_requests"):
            values = item.get(key) or []
            if values:
                lines.append("  {}: {}".format(key, " | ".join(values[:10])))
    verification_level = "browser" if browser_results else "http"
    browser_coverage = "not_run"
    if browser_results:
        browser_coverage = (
            "partial" if any(item.get("browser_coverage") == "partial"
                             for item in browser_results) else "full")
    lines.append("verification_level: {}".format(verification_level))
    lines.append("browser_status: {}".format(browser_status))
    if browser_results:
        lines.append("browser_coverage: {}".format(browser_coverage))
        if browser_coverage == "partial":
            lines.append(
                "browser_note: 部分资源或非只读请求被阻断；其余页面结果仍可用于验证")
    if browser_error and browser_status != "available":
        lines.append("browser_error: {}".format(str(browser_error)[:600]))
    if viewport_note:
        lines.append("note: {}".format(viewport_note))
    return "\n".join(lines)


# ============================================================================
# WebCheck 工具
# ============================================================================

@register_tool(category="网络", name_cn="网页检查", risk_level="low")
def WebCheck(url, viewport=None) -> str:
    """检查指定页面是否可访问、内容是否呈现在页面上时使用。直接访问传入 URL，返回 HTTP 状态、最终地址和内容摘要；浏览器可用时补充渲染文本、截图和页面错误。
    verification_level=http 表示仅完成 HTTP 检查。
    Args:
        url: 必填，完整的 HTTP/HTTPS 地址，可包含端口、路径和查询参数。
        viewport: desktop、mobile 或 default，默认 desktop。
    """
    if viewport not in (None, "desktop", "default", "mobile"):
        return _not_executed("viewport 必须是 desktop、mobile 或 default")
    url = _normalized_url(url)
    if url is None:
        return _not_executed("url 必须是完整的 HTTP/HTTPS 地址")
    results = [_run_route("url", url)]
    try:
        from ..alpha_runtime.browser_client import BrowserWorkerClient
        browser_client = BrowserWorkerClient(enabled=True)
    except Exception:
        browser_client = None
    viewport_note = ""
    status = _overall_status(results)
    fingerprint = _stable_fingerprint(results)
    browser_results, browser_status, browser_error = _run_browser_checks(
        browser_client, url, results, viewport)
    if not browser_results and viewport == "mobile":
        viewport_note = "Browser Worker 不可用，mobile viewport 未执行，仅完成 HTTP 检查"
    verification_level = "http"
    browser_coverage = "not_run"
    if browser_results:
        verification_level = "browser"
        browser_coverage = (
            "partial" if any(item.get("browser_coverage") == "partial"
                             for item in browser_results) else "full")
        browser_part = _browser_fingerprint(browser_results)
        fingerprint = "sha256:" + hashlib.sha256(
            (fingerprint + "\n" + browser_part).encode("utf-8")).hexdigest()

    text = _format_result(url, results,
                          viewport_note, status, browser_results,
                          browser_status, browser_error)
    persistent = _xml_response("WebCheck", "done", text)
    image_blocks = []
    for item in browser_results:
        screenshot_url = item.get("screenshot_url")
        if screenshot_url:
            image_blocks.append({
                "type": "image_url",
                "image_url": {"url": screenshot_url},
            })
    if image_blocks:
        guard = _xml_response(
            "WebCheck", "done",
            "target: {}\nverification_level: {}\nbrowser_coverage: {}\n"
            "stable_fingerprint: {}".format(
                url, verification_level, browser_coverage,
                fingerprint))
        return MultimodalToolResult(persistent, image_blocks, guard_text=guard) # noqa
    guard = _xml_response(
        "WebCheck", "done", text + "\nstable_fingerprint: " + fingerprint)
    return MultimodalToolResult(persistent, [], guard_text=guard) # noqa
