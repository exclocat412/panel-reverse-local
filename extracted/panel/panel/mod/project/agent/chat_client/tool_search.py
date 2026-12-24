"""宝塔 AI 本地工具搜索协议。

本模块负责构造模型工具定义、搜索结果装箱和历史加载状态恢复。
它不访问 Registry、模型或网络。
"""

import copy
import json
import logging

from .tool_rank import ToolRank

AI_TOOL_SEARCH_ENABLED = True

BASE_TOOL_IDS = frozenset({
    "Read", "Write", "Edit", "Glob", "Grep", "LS",
    "DeleteFile", "Bash", "BashStatus", "BashStop",
    "ReadOnlyBash", "WebFetch", "WebCheck", "WebSearch", "Skills", "SubAgent", "TodoRead",
    "TodoWrite", "Artifact",
})

MAX_SEARCH_RESULTS = 5
MAX_TOOL_SEARCH_CALLS = 3
MAX_EMPTY_TOOL_SEARCHES = 3
MAX_SEARCH_QUERY_CHARS = 1000
MAX_SEARCH_RESULT_BYTES = 12 * 1024
MAX_SEARCH_DESCRIPTION_CHARS = 2000

_TOOL_RESULT_START = "<toolcall_result>"
_TOOL_RESULT_END = "</toolcall_result>"

TOOL_SEARCH_SCHEMA = {
    "type": "function",
    "function": {
        "name": "ToolSearch",
        "description": (
            "搜索宝塔面板及服务器管理的专用能力工具。"
            "当前 Schema 已提供的直连工具无需通过本工具搜索；本工具只索引未直连的面板和服务器能力，"
            "搜索无匹配不表示直连工具不存在。"
            "每个用户请求最多调用 3 次；应使用具体查询并复用已有结果。"
            "仅在任务需要查询、诊断或操作真实管理对象，且当前任务中没有覆盖‘目标对象 + 动作’的有效结果时调用；"
            "已有结果必须复用，不因继续调查、补充参数或验证而重复搜索。"
            "适用对象包括："
            "网站、域名、DNS、SSL、代理与日志；"
            "数据库、缓存、备份与迁移；"
            "FTP 与存储；"
            "Web 服务、语言运行环境、应用、进程、Docker 与计划任务；"
            "监控告警；"
            "防火墙、端口、SSH、WAF 与安全审计；"
            "系统、网络、磁盘、用户、权限、软件包；"
            "邮件及面板设置、账号、API 与插件。"
            "搜索结果存在匹配能力时，使用 ToolInvoke 并原样传入 tool_id。"
            "纯知识、方案文档、普通开发仓库和通用网页操作不使用本工具；"
            "基础工具不得替代已有专用能力。"
        ),
        "strict": False,
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "描述所需工具能力的非空查询。",
                    "maxLength": MAX_SEARCH_QUERY_CHARS,
                },
                "limit": {
                    "type": "integer",
                    "description": "最大匹配数量，范围为 1 到 5。",
                    "minimum": 1,
                    "maximum": MAX_SEARCH_RESULTS,
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
}

TOOL_INVOKE_SCHEMA = {
    "type": "function",
    "function": {
        "name": "ToolInvoke",
        "description": (
            "仅调用当前可见上下文中由 ToolSearch 返回并已加载的能力工具。"
            "tool_id 必须原样取自搜索结果，禁止猜测、拼接或调用未搜索到的工具；"
            "arguments 必须遵循搜索结果中的 input_schema。"
        ),
        "strict": False,
        "parameters": {
            "type": "object",
            "properties": {
                "tool_id": {
                    "type": "string",
                    "description": "需要调用的能力工具 ID。",
                },
                "arguments": {
                    "type": "object",
                    "description": "传递给目标工具的参数。",
                },
            },
            "required": ["tool_id", "arguments"],
            "additionalProperties": False,
        },
    },
}


class ToolSearch(object):
    """管理 ToolSearch 协议、结果装箱和历史加载状态。"""

    @staticmethod
    def build_model_tools(all_tools):
        """返回基础工具定义，并在末尾追加两个固定内部工具。"""
        tools = []
        for schema in all_tools or []:
            function = schema.get("function") if isinstance(schema, dict) else None
            name = function.get("name") if isinstance(function, dict) else None
            if name in BASE_TOOL_IDS:
                tools.append(copy.deepcopy(schema))
        tools.append(copy.deepcopy(TOOL_SEARCH_SCHEMA))
        tools.append(copy.deepcopy(TOOL_INVOKE_SCHEMA))
        return tools

    @staticmethod
    def _has_word_match(words, text):
        """判断查询词是否与目标文本存在分词交集。"""
        text_words = set(ToolRank.split_words(text))
        return any(word in text_words for word in words)

    @classmethod
    def score_tool(cls, query, words, tool):
        """使用旧的确定性字段权重为一个工具评分。"""
        if not isinstance(tool, dict):
            return 0
        query = ToolRank.normalize_text(query)
        if not query:
            return 0
        query_compact = query.replace(" ", "")
        tool_id = ToolRank.normalize_text(tool.get("tool_id", ""))
        tool_id_compact = tool_id.replace(" ", "")
        name = ToolRank.normalize_text(tool.get("name", ""))
        category = ToolRank.normalize_text(tool.get("category", ""))
        description = tool.get("description", "")
        score = 0

        if tool_id == query or tool_id_compact == query_compact:
            score += 100
        elif tool_id.startswith(query) or tool_id_compact.startswith(query_compact):
            score += 60
        if name == query:
            score += 50
        elif query in name:
            score += 35
        if query == category or query in category:
            score += 20
        if cls._has_word_match(words, description):
            score += 10

        parameters = tool.get("input_schema", {})
        properties = (parameters.get("properties", {})
                      if isinstance(parameters, dict) else {})
        if cls._has_word_match(
                words, " ".join(str(key) for key in properties)):
            score += 8
        return score

    @staticmethod
    def make_error(message):
        """构造统一的搜索参数错误结果。"""
        return {"status": False, "msg": message}

    @staticmethod
    def validate_search_args(query, limit=MAX_SEARCH_RESULTS):
        """校验 ToolSearch 的查询和数量参数。"""
        if not isinstance(query, str) or not ToolRank.normalize_text(query):
            return "query 必须是非空字符串"
        if len(query) > MAX_SEARCH_QUERY_CHARS:
            return "query 长度不能超过 %d 个字符" % MAX_SEARCH_QUERY_CHARS
        if (isinstance(limit, bool) or not isinstance(limit, int) or
                not 1 <= limit <= MAX_SEARCH_RESULTS):
            return "limit 必须是 1 到 %d 的整数" % MAX_SEARCH_RESULTS
        return None

    @staticmethod
    def validate_invoke_args(tool_id, arguments):
        """校验 ToolInvoke 的工具 ID 和外层参数对象。"""
        if not isinstance(tool_id, str) or not tool_id.strip():
            return "tool_id 必须是非空字符串"
        if not isinstance(arguments, dict):
            return "arguments 必须是对象"
        return None

    @staticmethod
    def make_search_result(query, matches, truncated=False, omitted=0):
        """构造版本固定的 ToolSearch 成功结果。"""
        return {
            "contract_version": 1,
            "status": True,
            "query": query,
            "matches": matches,
            "truncated": bool(truncated),
            "omitted": max(0, int(omitted)),
        }

    @staticmethod
    def _json_bytes(value):
        """返回对象紧凑 JSON 的 UTF-8 字节数。"""
        return len(json.dumps(
            value, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8"))

    @staticmethod
    def _make_match(tool_id, tool, already_loaded=False):
        """构造搜索匹配项，参数定义始终保持完整。"""
        if already_loaded:
            return {
                "tool_id": tool_id,
                "name": tool.get("name", "") or tool_id,
                "already_loaded": True,
            }, False
        schema = tool.get("input_schema", {})
        if not isinstance(schema, dict):
            schema = {}
        description = tool.get("description", "")
        if not isinstance(description, str):
            description = str(description)
        description_truncated = len(description) > MAX_SEARCH_DESCRIPTION_CHARS
        return {
            "tool_id": tool_id,
            "name": tool.get("name", "") or tool_id,
            "description": description[:MAX_SEARCH_DESCRIPTION_CHARS],
            "category": tool.get("category", ""),
            "risk_level": tool.get("risk_level", "low"),
            "input_schema": copy.deepcopy(schema),
            "schema_truncated": False,
            "already_loaded": False,
        }, description_truncated

    @classmethod
    def search_tools(cls, query, tools, limit=MAX_SEARCH_RESULTS,
                     loaded_ids=None):
        """搜索工具目录，并返回大小受控的合法 JSON 对象。"""
        error = cls.validate_search_args(query, limit)
        if error:
            return cls.make_error(error)
        # 固定一次目录快照，保证排序失败后的旧评分仍能遍历相同工具。
        tools = list(tools or [])
        try:
            ranked = ToolRank.rank_tools(query, tools)
        except Exception as error:
            # 索引异常不应中断工具发现，退回原有的确定性线性评分。
            logging.warning("工具排序失败，已回退到旧评分: %s", error)
            words = ToolRank.split_words(query)
            ranked = []
            for tool in tools or []:
                if not isinstance(tool, dict):
                    continue
                score = cls.score_tool(query, words, tool)
                if score > 0:
                    ranked.append((score, str(tool.get("tool_id", "")), tool))
            ranked.sort(key=lambda item: (-item[0], item[1]))

        loaded = set(loaded_ids or [])
        matches = []
        truncated = False
        omitted = 0
        for index, (_, tool_id, tool) in enumerate(ranked):
            if len(matches) >= limit:
                break
            match, match_truncated = cls._make_match(
                tool_id, tool, already_loaded=tool_id in loaded
            )
            trial = cls.make_search_result(
                query, matches + [match], truncated or match_truncated, omitted
            )
            if cls._json_bytes(trial) > MAX_SEARCH_RESULT_BYTES:
                truncated = True
                omitted = min(limit - len(matches), len(ranked) - index)
                break
            matches.append(match)
            truncated = truncated or match_truncated

        result = cls.make_search_result(query, matches, truncated, omitted)
        if omitted and not matches:
            result["msg"] = "搜索结果已达到大小限制，已停止追加后续工具"
        return result

    @staticmethod
    def _content_text(content):
        """提取工具消息中的文本内容。"""
        if isinstance(content, str):
            return content
        if not isinstance(content, list):
            return ""
        parts = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "\n".join(parts)

    @classmethod
    def _search_payload(cls, content):
        """从内部工具响应中解析搜索结果对象。"""
        text = cls._content_text(content)
        if "<tool_name>ToolSearch</tool_name>" not in text:
            return None
        start = text.find(_TOOL_RESULT_START)
        end = text.find(_TOOL_RESULT_END, start + len(_TOOL_RESULT_START))
        if start < 0 or end < 0:
            return None
        raw = text[start + len(_TOOL_RESULT_START):end].strip()
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    @classmethod
    def find_loaded_tool_ids(cls, messages):
        """从模型可见消息中找出仍带完整参数定义的能力工具。"""
        search_call_ids = set()
        for message in messages or []:
            if (not isinstance(message, dict) or
                    message.get("role") != "assistant"):
                continue
            for call in message.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                function = call.get("function", {})
                if (isinstance(function, dict) and
                        function.get("name") == "ToolSearch"):
                    call_id = call.get("id")
                    if call_id:
                        search_call_ids.add(call_id)

        loaded = set()
        for message in messages or []:
            if (not isinstance(message, dict) or
                    message.get("role") != "tool" or
                    message.get("tool_call_id") not in search_call_ids):
                continue
            payload = cls._search_payload(message.get("content"))
            if not payload or payload.get("status") is not True:
                continue
            for match in payload.get("matches") or []:
                if not isinstance(match, dict):
                    continue
                tool_id = match.get("tool_id")
                schema = match.get("input_schema")
                if (isinstance(tool_id, str) and tool_id and
                        isinstance(schema, dict) and
                        not match.get("schema_truncated", False)):
                    loaded.add(tool_id)
        return loaded
