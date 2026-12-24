"""Coding Harness 工具作用域配置。"""

VALID_FILE_SAFETY_MODES = frozenset(
    {"off", "observe", "protect"}
)

# WebCheck 按普通内置工具启用，不再登记为 Harness 托管工具。
# 保留登记表与既有调用入口，避免改动服务端、CLI 和工具注册表。
HARNESS_TOOLS = {}
HARNESS_TOOL_NAMES = frozenset(name.lower() for name in HARNESS_TOOLS)


def filter_coding_harness_tools(tools, harness_config, is_subagent=False):
    """仅过滤登记为 Harness 托管的工具；普通内置工具沿用输入集合。"""
    filtered = [
        item for item in (tools or [])
        if str(item).lower() not in HARNESS_TOOL_NAMES
    ]
    if is_subagent:
        return filtered
    config = harness_config if isinstance(harness_config, dict) else {}
    if (config.get("enabled") is True
            and config.get("file_safety_mode") in ("observe", "protect")):
        filtered.extend(
            name for name, ready in HARNESS_TOOLS.items() if ready(config)
        )
    return filtered


def resolve_coding_harness_config(service_config, template_type, template_id,
                                  skill_agent_id=None):
    """仅主 agent_aics 启用项目追踪与文件保护。"""
    raw = service_config if isinstance(service_config, dict) else {}
    enabled = (
        raw.get("enabled") is True
        and template_type == "prompt"
        and template_id == "agent_aics"
        and not skill_agent_id
    )
    if not enabled:
        return {
            "enabled": False,
            "file_safety_mode": "off",
        }

    file_safety_mode = raw.get("file_safety_mode", "off")
    if file_safety_mode not in VALID_FILE_SAFETY_MODES:
        file_safety_mode = "off"

    return {
        "enabled": True,
        "file_safety_mode": file_safety_mode,
    }
