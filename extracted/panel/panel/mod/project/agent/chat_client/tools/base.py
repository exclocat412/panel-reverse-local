"""
工具返回体系基础模块。

提供统一的 XML 响应格式、内容长度治理、外部存储等核心功能。
参照 CONTEXT_MANAGEMENT_DESIGN.md 中的上下文管理设计模式实现。
"""

import math
import os
import re
import time
import tempfile
from typing import List, Optional, Tuple


# ============================================================================
# 常量定义
# ============================================================================
OTHER_MAX_RETURN_CHARS = 50000  # 大多数工具的字符限制
BASH_MAX_RETURN_CHARS = 30000   # Bash/命令类工具的字符限制

# 工具默认工作目录：模型不传 path/cwd 时的落点。运维对象以网站文件为主，钉在站点根。
DEFAULT_CWD = '/www/wwwroot'
# 截断预览配置
HEAD_BYTES = 3000   # 头部保留字节数
TAIL_BYTES = 1000   # 尾部保留字节数

# 预览大小（字节）
PREVIEW_SIZE_BYTES = HEAD_BYTES + TAIL_BYTES  # 3000 + 1000 = 4000 字节


def require_absolute_path(path: str, field: str = "path") -> str:
    """文件修改工具只接受绝对路径，确保执行目标与 Harness 观察目标一致。"""
    if not isinstance(path, str) or not path or not os.path.isabs(path):
        raise ValueError("{} must be an absolute path".format(field))
    return path


def display_path(path: str) -> str:
    """把路径清理成可安全显示的文本；无法解码的字节替换为 U+FFFD。

    只做显示清理，不承诺路径可回用；需要原始字节路径时应避免经过结果文本。
    """
    if not isinstance(path, str):
        return path
    return path.encode("utf-8", errors="surrogateescape").decode(
        "utf-8", errors="replace")


def coerce_args(schema: dict, args: dict, required: Optional[List[str]] = None) -> dict:
    """按 Schema 校验工具参数，并仅转换无歧义的基础类型值。"""
    if not isinstance(args, dict):
        raise ValueError("工具参数必须是对象")
    if not isinstance(schema, dict):
        if args:
            raise ValueError("未知参数: {}".format(", ".join(sorted(args))))
        return args

    if schema and "type" not in schema and "properties" not in schema:
        schema = {
            "type": "object",
            "properties": schema,
            "required": required or [],
            "additionalProperties": False,
        }
    elif "properties" not in schema and required is not None:
        schema = {
            "type": "object",
            "properties": schema,
            "required": required,
            "additionalProperties": False,
        }
    return _coerce_value(schema, args, "工具参数")


def _allows_null(schema) -> bool:
    """该 property schema 是否接受 JSON null。"""
    if not isinstance(schema, dict):
        return False
    types = schema.get("type")
    if isinstance(types, list):
        return "null" in types
    return types == "null"


def _coerce_value(schema: dict, value, name: str):
    if not isinstance(schema, dict):
        return value
    types = schema.get("type")
    types = types if isinstance(types, list) else [types]
    types = [item for item in types if isinstance(item, str)]
    if not types:
        return value

    if len(types) == 1:
        try:
            return _coerce_type(schema, value, name, types[0])
        except ValueError as exc:
            if str(exc):
                raise
            raise ValueError("参数 {} 必须是 {}".format(name, types[0]))
    for typ in types:
        try:
            return _coerce_type(schema, value, name, typ)
        except ValueError:
            continue
    raise ValueError("参数 {} 必须是 {}".format(name, " 或 ".join(types)))


def _coerce_type(schema: dict, value, name: str, typ: str):
    if typ == "object":
        if not isinstance(value, dict):
            raise ValueError()
        properties = schema.get("properties")
        properties = properties if isinstance(properties, dict) else {}
        required = schema.get("required") or []
        missing = sorted(key for key in required if key not in value)
        if missing:
            raise ValueError("缺少必选参数: {}".format(", ".join(missing)))
        additional = schema.get("additionalProperties", True)
        unknown = sorted(key for key in value if key not in properties)
        if additional is False and unknown:
            raise ValueError("未知参数: {}".format(", ".join(unknown)))
        if isinstance(additional, dict):
            for key in unknown:
                value[key] = _coerce_value(additional, value[key], key)
        for key, property_schema in properties.items():
            if key not in value:
                continue
            current = value[key]
            # 可选参数显式传 null 视为省略：Python 无法区分二者，走默认值更稳（DeepSeek/Qwen 会填 null）
            if current is None and key not in required and not _allows_null(property_schema):
                del value[key]
                continue
            value[key] = _coerce_value(property_schema, current, key)
        return value

    if typ == "array":
        if not isinstance(value, list):
            raise ValueError()
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(value):
                value[index] = _coerce_value(item_schema, item, "{}[{}]".format(name, index))
        return value

    if typ == "string":
        if not isinstance(value, str):
            raise ValueError()
        return value

    if typ == "integer":
        if isinstance(value, bool):
            raise ValueError()
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            if math.isfinite(value) and value.is_integer():
                return int(value)
            raise ValueError()
        if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value):
            return int(value)
        raise ValueError()

    if typ == "number":
        if isinstance(value, bool):
            raise ValueError()
        if isinstance(value, (int, float)):
            if math.isfinite(value):
                return value
            raise ValueError()
        if isinstance(value, str):
            try:
                converted = float(value)
            except ValueError:
                raise ValueError()
            if math.isfinite(converted):
                return converted
        raise ValueError()

    if typ == "boolean":
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.lower() in ("true", "false"):
            return value.lower() == "true"
        raise ValueError()

    if typ == "null" and value is None:
        return value
    raise ValueError()


def _format_file_size(byte_size: int) -> str:
    """
    将字节大小转换为人类可读的字符串格式（KB、MB、GB）。

    参数:
        byte_size: 字节数。

    返回:
        格式化后的大小字符串，如 '12.5KB'、'3.2MB' 等。
    """
    if byte_size < 1024:
        return f"{byte_size}B"
    elif byte_size < 1024 * 1024:
        return f"{byte_size / 1024:.1f}KB"
    elif byte_size < 1024 * 1024 * 1024:
        return f"{byte_size / (1024 * 1024):.1f}MB"
    else:
        return f"{byte_size / (1024 * 1024 * 1024):.1f}GB"


# ============================================================================
# 辅助函数
# ============================================================================

def calculate_utf8_size(content: str) -> int:
    """
    计算字符串的 UTF-8 编码字节大小。

    参数:
        content: 要测量的字符串。

    返回:
        字符串 UTF-8 编码后的字节数。
    """
    return len(content.encode("utf-8"))


def build_truncated_preview(
    content: str,
    max_chars: int = OTHER_MAX_RETURN_CHARS,
    head_bytes: int = HEAD_BYTES,
    tail_bytes: int = TAIL_BYTES,
) -> Tuple[str, int]:
    """
    构建带有字符数限制和头尾字节保留的截断预览。

    当内容超过 max_chars（字符数）时，返回包含头部 head_bytes 和尾部 tail_bytes 的预览，
    中间以截断占位符填充。

    参数:
        content: 原始内容字符串。
        max_chars: 允许的最大字符数（默认 50K，适用于大多数工具）。
        head_bytes: 从开头保留的字节数。
        tail_bytes: 从结尾保留的字节数。

    返回:
        一个元组 (preview_string, total_chars):
        - preview_string: 截断后的预览内容，包含占位符。
        - total_chars: 原始内容的字符总数。
    """
    total_chars = len(content)

    # 如果内容在字符限制内，直接返回
    if total_chars <= max_chars:
        return content, total_chars

    # 编码为字节以进行精确的字节级切片
    encoded = content.encode("utf-8")
    total_bytes = len(encoded)

    # 提取头部内容（处理 UTF-8 多字节字符边界）
    head_end = head_bytes
    # 如果处于多字节字符中间，向前调整
    while head_end < len(encoded) and (encoded[head_end] & 0xC0) == 0x80:
        head_end -= 1
    head_part = encoded[:head_end].decode("utf-8", errors="ignore")

    # 提取尾部内容（处理 UTF-8 多字节字符边界）
    tail_start = len(encoded) - tail_bytes
    # 如果处于多字节字符中间，向后调整
    while tail_start > 0 and (encoded[tail_start] & 0xC0) == 0x80:
        tail_start += 1
    tail_part = encoded[tail_start:].decode("utf-8", errors="ignore")

    # 构建包含总字符数的占位符
    placeholder = "\n...[Truncated, total {total} characters]...\n".format(total=total_chars)

    # 组装预览
    preview = f"{head_part}{placeholder}{tail_part}"
    return preview, total_chars


def safe_write_atomic(file_path: str, content: str) -> bool:
    """
    使用临时文件 + 重命名的方式原子化写入文件内容。

    这确保文件要么完全写入，要么不存在，
    避免部分写入导致数据损坏。

    参数:
        file_path: 目标文件路径。
        content: 要写入的内容。

    返回:
        如果写入成功返回 True，否则返回 False。
    """
    dir_path = os.path.dirname(file_path)

    # 确保目录存在
    try:
        os.makedirs(dir_path, exist_ok=True)
    except OSError:
        return False

    # 先写入临时文件，然后重命名以实现原子性
    temp_path = file_path + ".tmp"
    try:
        with open(temp_path, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())  # 确保数据已刷新到磁盘

        # 原子化重命名（在 Windows 上需要先删除已存在的文件）
        if os.path.exists(file_path):
            os.replace(temp_path, file_path)
        else:
            os.rename(temp_path, file_path)

        return True
    except OSError:
        # 失败时清理临时文件
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except OSError:
            pass
        return False


def persist_tool_result(tool_name: str, content: str) -> Optional[str]:
    """
    将完整的工具结果持久化到外部文件。

    文件存储路径: /tmp/bt_agent_tmp/tool_result/{tool_name}_{timestamp}.txt

    参数:
        tool_name: 产生结果的工具名称。
        content: 要持久化的完整内容。

    返回:
        如果持久化成功，返回文件路径；否则返回 None。
    """
    # 使用固定存储路径
    storage_dir = "/tmp/bt_agent_tmp/tool_result"
    timestamp = int(time.time() * 1000)  # 毫秒精度
    filename = f"{tool_name}_{timestamp}.txt"
    file_path = os.path.join(storage_dir, filename)

    if safe_write_atomic(file_path, content):
        return file_path

    return None


def process_tool_return(
    tool_name: str,
    content: str,
    max_chars: int = OTHER_MAX_RETURN_CHARS,
) -> str:
    """
    处理工具返回内容，执行长度治理。

    检查内容是否超过 max_chars。如果超过：
    1. 生成截断预览（头部 + 尾部字节）。
    2. 将完整内容持久化到外部存储。
    3. 追加关于外部存储的通知。

    参数:
        tool_name: 工具名称。
        content: 原始工具输出。
        max_chars: 允许的最大字符数（默认 50K，BashTool 使用 30K）。

    返回:
        处理后的内容（原始内容或带通知的截断内容）。
    """
    # 清理代理字符（Windows 上 os.listdir 等可能产生含 surrogate 的文件名），
    # 避免后续 UTF-8 编码时抛出 UnicodeEncodeError
    content = content.encode("utf-8", errors="surrogateescape").decode("utf-8", errors="replace")

    content_chars = len(content)

    # max_chars <= 0 表示不限制（永不截断）
    if max_chars <= 0:
        return content

    # 检查内容是否超过字符限制
    if content_chars <= max_chars:
        return content

    # 使用工具的特定限制生成截断预览
    preview, total_chars = build_truncated_preview(content, max_chars=max_chars)

    # 计算原始内容的字节大小
    original_size_bytes = calculate_utf8_size(content)

    # 将完整内容持久化到外部存储
    file_path = persist_tool_result(tool_name, content)

    # 构建最终预览和通知（类似 CONTEXT_MANAGEMENT_DESIGN.md 格式）
    if file_path:
        notice = (
            f"\n\nOutput too large ({_format_file_size(original_size_bytes)}). "
            f"Full output saved to: {file_path}\n\n"
            f"Preview (first {_format_file_size(PREVIEW_SIZE_BYTES)}):\n"
            f"{preview}"
        )
    else:
        # 如果持久化失败，仍显示截断消息
        notice = (
            f"\n\nOutput too large ({_format_file_size(original_size_bytes)}). "
            f"Full output could not be saved to external storage.\n\n"
            f"Preview (first {_format_file_size(PREVIEW_SIZE_BYTES)}):\n"
            f"{preview}"
        )

    return notice


# ============================================================================
# XML 响应生成
# ============================================================================

def _xml_response(
    tool_name: str,
    status: str,
    content: str,
    max_chars: int = OTHER_MAX_RETURN_CHARS,
) -> str:
    """
    生成标准化的工具执行 XML 响应。

    所有工具必须使用此函数返回结果。响应包含：
    - tool_name: 执行工具的名称。
    - status: 执行状态（如 'done'、'error'、'running'）。
    - content: 工具输出内容（自动进行长度治理处理）。

    参数:
        tool_name: 工具名称（必填）。
        status: 执行状态字符串。
        content: 工具输出内容。
        max_chars: 允许的最大字符数（默认 50K，BashTool 使用 30K）。

    返回:
        格式化的 XML 响应字符串。
    """
    # 处理内容长度治理
    processed_content = process_tool_return(
        tool_name=tool_name,
        content=content,
        max_chars=max_chars,
    )

    # 构建包含显式工具名的 XML 响应
    return (
        f"\n<tool>"
        f"\n<tool_name>{tool_name}</tool_name>"
        f"\n<toolcall_status>{status}</toolcall_status>"
        f"\n<toolcall_result>"
        f"\n{processed_content}"
        f"\n</toolcall_result>"
        f"\n</tool>\n"
    )
