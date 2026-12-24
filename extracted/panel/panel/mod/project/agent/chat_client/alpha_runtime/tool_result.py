"""Agent Harness 内部工具结果类型。

普通工具继续返回字符串。只有需要把额外信息交给下一次模型请求的工具，才返回
``MultimodalToolResult``；其中的 Base64 不进入会话持久化、SSE 或 ToolGuard
指纹。聊天回放所需的副本由 Agent 通过现有展示文件通道单独落盘。
"""

import copy
from typing import Dict, Iterable, List, Optional


class MultimodalToolResult:
    """文本持久化与临时模型块的双通道结果。"""

    __slots__ = ("persistent_text", "guard_text", "transient_model_blocks")

    def __init__(self, persistent_text: str, transient_model_blocks: Iterable[Dict],
                 guard_text: Optional[str] = None):
        if not isinstance(persistent_text, str):
            raise TypeError("persistent_text must be str")
        if guard_text is not None and not isinstance(guard_text, str):
            raise TypeError("guard_text must be str or None")
        blocks = []
        for block in transient_model_blocks or []:
            if not isinstance(block, dict) or block.get("type") != "image_url":
                raise ValueError("transient_model_blocks only accepts image_url blocks")
            image_url = block.get("image_url")
            if not isinstance(image_url, dict) or not isinstance(image_url.get("url"), str):
                raise ValueError("image_url block requires image_url.url")
            blocks.append(copy.deepcopy(block))
        self.persistent_text = persistent_text
        self.guard_text = guard_text if guard_text is not None else persistent_text
        self.transient_model_blocks = blocks

    def copy_blocks(self) -> List[Dict]:
        return copy.deepcopy(self.transient_model_blocks)


def split_tool_result(result):
    """返回 ``(persistent_text, guard_text, transient_blocks)``。"""
    if isinstance(result, MultimodalToolResult):
        return result.persistent_text, result.guard_text, result.copy_blocks()
    if isinstance(result, str):
        return result, result, []
    raise TypeError("tool result must be str or MultimodalToolResult")
