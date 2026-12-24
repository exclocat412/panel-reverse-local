# coding: utf-8
"""
Token 估算工具函数集合

提供与模型无关的 token 估算工具，避免在业务类中直接实现计算逻辑，
保持 chat_client 核心代码整洁。
"""
import json
import math
import re
from typing import List, Dict, Any


_CJK_RE = re.compile(
    r'[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]'
)
_ASCII_WORD_RE = re.compile(r'[A-Za-z0-9_]+')
_NON_ASCII_RE = re.compile(r'[^\x00-\x7f]')
_TOKEN_SAFETY_FACTOR = 1.15


def estimate_text_tokens(text: str) -> int:
    """
    保守估算 Qwen/DeepSeek 常见分词下的单段文本 token 数。

    中文按字符计数；英文、数字和代码标识符按约 3.5 字符/token；
    JSON/代码标点单独计入。最终统一增加 15% 安全余量，避免启发式
    低估。精确计费仍以模型 API 返回的 usage 为准。
    """
    if not isinstance(text, str) or not text:
        return 0

    cjk_count = len(_CJK_RE.findall(text))
    # 一遍遍历同时累计词数与字符数，不再先建 match 列表再走两遍
    ascii_word_tokens = 0
    ascii_word_chars = 0
    for match in _ASCII_WORD_RE.finditer(text):
        length = match.end() - match.start()
        ascii_word_chars += length
        ascii_word_tokens += max(1, math.ceil(length / 3.5))
    # 逐字符 Python 循环换成一次正则扫描；纯 ASCII 直接短路
    ascii_chars = (len(text) if text.isascii()
                   else len(text) - len(_NON_ASCII_RE.findall(text)))
    ascii_other_count = max(0, ascii_chars - ascii_word_chars)
    unicode_other_count = max(0, len(text) - ascii_chars - cjk_count)

    # 常用汉字在两类模型中通常接近 1 token/字；1.2 再叠加全局余量。
    # ASCII 标点/空白按 0.75；emoji、罕见文字等非 ASCII 字符按 1.75，
    # 防止它们在模型词表中拆成多个 token 时被低估。
    estimated = (
        cjk_count * 1.2
        + ascii_word_tokens
        + ascii_other_count * 0.75
        + unicode_other_count * 1.75
    )
    return max(1, math.ceil(estimated * _TOKEN_SAFETY_FACTOR))


def estimate_message_tokens(messages: List[Dict[str, Any]]) -> int:
    """
    估算消息列表的 token 数。

    支持 content 为字符串或列表（包含 text/image 等 block）的消息格式，
    并会统计 reasoning_content、tool_calls 等字段。
    """
    # OpenAI-compatible chat 模板存在 role/分隔符等固定开销。
    total_tokens = 2

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        total_tokens += 4
        content = msg.get('content', '')
        if isinstance(content, str):
            total_tokens += estimate_text_tokens(content)
        elif isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get('type') == 'text':
                    total_tokens += estimate_text_tokens(item.get('text', ''))
                elif isinstance(item, str):
                    total_tokens += estimate_text_tokens(item)

        total_tokens += estimate_text_tokens(str(msg.get('role', '')))
        total_tokens += estimate_text_tokens(str(msg.get('name', '')))

        reasoning_content = msg.get('reasoning_content', '')
        if reasoning_content:
            total_tokens += estimate_text_tokens(reasoning_content)

        tool_calls = msg.get('tool_calls', [])
        if isinstance(tool_calls, list) and tool_calls:
            total_tokens += estimate_text_tokens(
                json.dumps(tool_calls, ensure_ascii=False, separators=(',', ':'))
            )

        tool_call_id = msg.get('tool_call_id', '')
        if tool_call_id:
            total_tokens += estimate_text_tokens(tool_call_id)

    return total_tokens


def estimate_request_tokens(messages, tools=None, raw_image_count=0,
                            image_allowance=1000):
    """保守估算完整请求输入；Base64 不按普通文本重复计数。"""
    total = estimate_message_tokens(messages)
    if tools:
        total += estimate_text_tokens(
            json.dumps(tools, ensure_ascii=False, separators=(',', ':'))
        )
    if raw_image_count > 0:
        total += int(raw_image_count) * int(image_allowance)
    return total
