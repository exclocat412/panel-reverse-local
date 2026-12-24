"""
429文案映射。
"""

RATE_LIMIT_HINTS = (
    ("当前无任何可用资源", "暂无可用 AI 点数,请充值或接入第三方 AI 服务后继续使用"),
    ("当前使用量已达到上限", "今日可用次数已用完，请稍后再试或获取资源包"),
    ("团队套餐本周额度已用完", "团队套餐本周可用额度已用完，且个人余额也不足，请充值或等额度刷新"),
    ("团队套餐 5 小时额度已用完", "团队套餐 5 小时额度已用完，且个人余额也不足，请稍后重试或充值"),
    ("资源包扣费暂时不可用", "服务暂时不可用，请稍后重试"),
)


def is_non_retryable_429(error) -> bool:
    """文案命中已知标记的 429 不退避重试。"""
    text = str(error)
    return any(marker in text for marker, _ in RATE_LIMIT_HINTS)


def rate_limit_message(error) -> str:
    text = str(error)
    for marker, message in RATE_LIMIT_HINTS:
        if marker in text:
            return message
    return "接口调用频率超限:{}".format(error)
