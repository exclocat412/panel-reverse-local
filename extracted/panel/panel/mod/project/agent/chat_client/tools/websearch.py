import requests

from . import register_tool
from .base import _xml_response

DEFAULT_TIMEOUT = 30
DEFAULT_COUNT = 3
MAX_QUERY_CHARS = 128
MAX_COUNT = 10


@register_tool(category="网络", name_cn="联网搜索", risk_level="low",
               parameter_constraints={"count": {"minimum": 1, "maximum": MAX_COUNT}})
class WebSearch:
    """需要查找未知来源、确认事实或获取时效性信息时使用；返回标题、URL、日期和数百字摘要，不读取正文。
    已知 URL 读正文用 WebFetch；验证项目页面用 WebCheck；不要用 WebFetch 抓搜索页替代。
    Args:
        query: 搜索词，最长 128 字符，用关键词组合；支持 site:、-site:、-词、"短语"、lang:、after:、before:。
        count: 返回条数，1-10，默认 3；条数越多占用上下文越多。
    """

    def execute(self, query: str, count: int = DEFAULT_COUNT, **kwargs) -> str:
        config = kwargs.get("_agent_config") or {}
        provider = config.get("provider")
        if provider and provider != "BaoTa":
            return _xml_response("WebSearch", "error", "联网搜索仅支持官方渠道")

        base_url = str(config.get("base_url") or "").rstrip("/")
        headers = dict(config.get("default_headers") or {})
        if not base_url:
            return _xml_response("WebSearch", "error", "缺少官方渠道配置，无法搜索")

        query = (query or "").strip()
        if not query:
            return _xml_response("WebSearch", "error", "query 不能为空")
        if len(query) > MAX_QUERY_CHARS:
            return _xml_response("WebSearch", "error", "query 最长 {} 个字符".format(MAX_QUERY_CHARS))
        if not isinstance(count, int) or isinstance(count, bool):
            count = DEFAULT_COUNT
        count = max(1, min(count, MAX_COUNT))

        try:
            response = requests.post(
                base_url + "/tools/search",
                json={"query": query, "count": count},
                headers=headers,
                timeout=DEFAULT_TIMEOUT,
            )
        except requests.Timeout:
            return _xml_response("WebSearch", "error", "搜索请求超时")
        except requests.RequestException as exc:
            return _xml_response("WebSearch", "error", "搜索请求失败: {}".format(exc))

        if response.status_code == 429:
            detail = ""
            try:
                error_payload = response.json()
                if isinstance(error_payload, dict):
                    detail = error_payload.get("detail") or error_payload.get("msg") or ""
            except ValueError:
                pass
            return _xml_response("WebSearch", "error", detail or "搜索请求过于频繁，请稍后重试")
        if not response.ok:
            return _xml_response("WebSearch", "error",
                                 "搜索服务返回错误（HTTP {}）".format(response.status_code))

        try:
            data = response.json()
        except ValueError:
            return _xml_response("WebSearch", "error", "搜索服务返回了无法解析的内容")

        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list) or not results:
            return _xml_response("WebSearch", "done", "未找到相关结果")

        lines = ["搜索结果（{} 条）：".format(len(results))]
        for index, item in enumerate(results, 1):
            if not isinstance(item, dict):
                continue
            lines.append("")
            lines.append("{}. {}".format(index, item.get("title") or "(无标题)"))
            if item.get("url"):
                lines.append("   URL: {}".format(item["url"]))
            if item.get("date"):
                lines.append("   日期: {}".format(item["date"]))
            summary = item.get("summary") or item.get("snippet")
            if summary:
                lines.append("   摘要: {}".format(summary))
        return _xml_response("WebSearch", "done", "\n".join(lines))
