import json
from typing import Any, Dict, List, Optional


class QwenNanny:
    """qwen处理。处理 Qwen 的重复工具调用错误。"""

    MAX_ERRORS = 3
    ERROR_CODE = "internalerror.algo.invalidparameter"
    ERROR_TEXT = "repetitive tool calls detected in the conversation history"

    def __init__(self):
        self.strict = False
        self.errors = 0

    def prepare(self, messages: List[Dict[str, Any]]):
        """开始请求；严格模式下折叠重复调用。"""
        self.errors = 0
        return self._fold(messages) if self.strict else messages

    def retry(
        self, error: Exception, messages: List[Dict[str, Any]]
    ) -> Optional[List[Dict[str, Any]]]:
        """目标错误返回重试消息，其他错误返回 None，第三次原样抛出。"""
        if not self._match(error):
            return None
        self.errors += 1
        if self.errors >= self.MAX_ERRORS:
            raise error
        self.strict = True
        return self._fold(messages)

    @classmethod
    def _match(cls, error: Exception) -> bool:
        text = str(error).lower()
        return cls.ERROR_CODE in text and cls.ERROR_TEXT in text

    @staticmethod
    def _key(call: Dict[str, Any]):
        """工具名和原始参数组成重复判断键。"""
        function = call.get("function")
        if not isinstance(function, dict):
            return None
        name = function.get("name")
        arguments = function.get("arguments")
        if not isinstance(name, str) or not name:
            return None
        if not isinstance(arguments, str):
            try:
                arguments = json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
            except (TypeError, ValueError):
                arguments = str(arguments)
        return name, arguments

    @classmethod
    def _fold(cls, messages: List[Dict[str, Any]]):
        """连续重复只保留最旧调用及其结果，不修改输入。"""
        groups = []
        index = 0
        while index < len(messages):
            message = messages[index]
            if message.get("role") == "assistant" and message.get("tool_calls"):
                results = []
                following = index + 1
                while (following < len(messages)
                       and messages[following].get("role") == "tool"):
                    results.append(messages[following])
                    following += 1
                groups.append({
                    "tool": True,
                    "message": message,
                    "results": results,
                    "remove": set(),
                })
                index = following
                continue
            groups.append({"tool": False, "message": message})
            index += 1

        # 只处理相邻轮次中的直接重复，删除后轮、保留最旧轮。
        for index in range(len(groups) - 1):
            current = groups[index]
            following = groups[index + 1]
            if not current["tool"] or not following["tool"]:
                continue
            keys = {
                key for key in (
                    cls._key(call)
                    for call in current["message"].get("tool_calls", [])
                ) if key is not None
            }
            for call_index, call in enumerate(following["message"].get("tool_calls", [])):
                if cls._key(call) in keys:
                    following["remove"].add(call_index)

        folded = []
        for group in groups:
            if not group["tool"] or not group["remove"]:
                folded.append(group["message"])
                if group["tool"]:
                    folded.extend(group["results"])
                continue

            message = group["message"]
            calls = [
                call for index, call in enumerate(message.get("tool_calls", []))
                if index not in group["remove"]
            ]
            call_ids = {
                call.get("id") for call in calls if call.get("id") is not None
            }
            if calls:
                clean = dict(message)
                clean["tool_calls"] = calls # noqa
                folded.append(clean)
                folded.extend(
                    result for result in group["results"]
                    if result.get("tool_call_id") in call_ids
                )
                continue

            content = message.get("content")
            if content not in (None, "", []):
                clean = dict(message)
                clean.pop("tool_calls", None)
                folded.append(clean)

        return folded
