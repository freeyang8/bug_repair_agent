"""Usage 归一化与锚点。

API 返回的输入 token 是**含缓存命中**的总量：input_tokens = 未命中 + 命中。
记账必须拆成四个桶，不能整体按未命中价计。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

# 两种返回形状：新形状在 usage_metadata.input_token_details，旧形状在 token_usage
_MODEL_KEYS = ("model_name", "model")
_TIME_KEYS = ("timestamp", "created_at", "created")


@dataclass(frozen=True)
class UsageAnchor:
    """一次 API 调用的 Usage 锚点。

    message_index = 该次调用发送的 state 消息条数
                  = 承载这次 Usage 的 AIMessage 在 state 列表里的下标
    """

    message_index: int
    input_tokens: int
    cache_read: int = 0
    cache_creation: int = 0
    output_tokens: int = 0
    model: str | None = None
    timestamp: str | None = None
    source: str = "derived"


def _toInt(value) -> int:
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _firstInt(*values) -> int:
    for value in values:
        if value is None or isinstance(value, bool):
            continue
        if isinstance(value, int):
            return value
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return 0


def _get(mapping, key, default=None):
    if isinstance(mapping, dict):
        return mapping.get(key, default)
    return getattr(mapping, key, default)


def normalizeUsage(usage_metadata: dict | None, response_metadata: dict | None = None) -> dict:
    """把两种 Usage 形状归一到统一字典；None 不抛，返回全 0。"""
    usage = usage_metadata or {}
    response = response_metadata or {}

    input_tokens = _toInt(_get(usage, "input_tokens"))
    output_tokens = _toInt(_get(usage, "output_tokens"))

    input_details = _get(usage, "input_token_details") or {}
    output_details = _get(usage, "output_token_details") or {}
    token_usage = _get(response, "token_usage") or {}
    prompt_details = _get(token_usage, "prompt_tokens_details") or {}

    cache_read = _firstInt(
        _get(input_details, "cache_read"),
        _get(token_usage, "prompt_cache_hit_tokens"),
    )
    cache_creation = _firstInt(
        _get(input_details, "cache_creation"),
        _get(prompt_details, "cache_write_tokens"),
    )
    reasoning = _firstInt(_get(output_details, "reasoning"))

    model = None
    for key in _MODEL_KEYS:
        value = _get(response, key)
        if value:
            model = str(value)
            break

    input_uncached = max(0, input_tokens - cache_read - cache_creation)
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "cache_read": cache_read,
        "cache_creation": cache_creation,
        "reasoning": reasoning,
        "input_uncached": input_uncached,
        "model": model,
        "model_requested": None,
    }


def hasUsage(message) -> bool:
    """只有带 usage_metadata 的 AI 消息才算 Usage 载体。"""
    if message is None:
        return False
    if getattr(message, "type", None) != "ai":
        return False
    return bool(getattr(message, "usage_metadata", None))


def anchorFromMessage(index: int, message) -> UsageAnchor:
    """从一条 AIMessage 构造锚点；时间只认 response_metadata 里已有的，不编造。"""
    usage = normalizeUsage(
        getattr(message, "usage_metadata", None),
        getattr(message, "response_metadata", None),
    )
    response = getattr(message, "response_metadata", None) or {}
    timestamp = None
    for key in _TIME_KEYS:
        value = _get(response, key)
        if value:
            timestamp = str(value)
            break
    return UsageAnchor(
        message_index=int(index),
        input_tokens=usage["input_tokens"],
        cache_read=usage["cache_read"],
        cache_creation=usage["cache_creation"],
        output_tokens=usage["output_tokens"],
        model=usage["model"],
        timestamp=timestamp,
        source="derived",
    )


def findLastUsageAnchor(messages) -> UsageAnchor | None:
    """从末尾找第一条带 usage_metadata 的 AIMessage。"""
    sequence = list(messages or [])
    for index in range(len(sequence) - 1, -1, -1):
        message = sequence[index]
        if hasUsage(message):
            return anchorFromMessage(index, message)
    return None


def anchorToDict(anchor: UsageAnchor | None) -> dict | None:
    return asdict(anchor) if anchor is not None else None
