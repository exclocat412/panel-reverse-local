import json


def default_monitor_config():
    """Empty selections are resolved to the first available devices."""
    return {"network": [], "disk": []}


def _normalize_list(value):
    if value is None:
        return []
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return []
        try:
            value = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            value = [value]
    if not isinstance(value, (list, tuple, set)):
        return []

    result = []
    for item in value:
        if item is None:
            continue
        item = str(item).strip()
        if item and item not in result:
            result.append(item)
    return result


def normalize_monitor_config(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            value = {}
    if not isinstance(value, dict):
        value = {}
    return {
        "network": _normalize_list(value.get("network", [])),
        "disk": _normalize_list(value.get("disk", [])),
    }


def parse_node_monitor_config(node):
    if not isinstance(node, dict):
        return default_monitor_config()
    return normalize_monitor_config(node.get("monitor_config", {}))


def disk_identifier(disk):
    if not isinstance(disk, dict):
        return ""
    for key in ("path", "filesystem", "device", "name"):
        value = disk.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def resolve_monitor_config(data, config):
    """Resolve empty device selections to the first available NIC and disk."""
    config = normalize_monitor_config(config)
    network = data.get("network", {}) if isinstance(data, dict) else {}
    disk = data.get("disk", []) if isinstance(data, dict) else []
    if not config["network"] and isinstance(network, dict) and network:
        config["network"] = [str(next(iter(network)))]
    if not config["disk"] and isinstance(disk, list):
        for item in disk:
            identifier = disk_identifier(item)
            if identifier:
                config["disk"] = [identifier]
                break
    return config

