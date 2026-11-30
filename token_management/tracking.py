"""回调采集：从 langchain 回调里读真实 API Usage，存成锚点并记进成本账本。

on_chat_model_start 记"这次调用发出去多少条 state 消息"，
on_llm_end 拿 usage_metadata 构造锚点。回调可能在别的线程执行 → 全部加锁。
回调里的任何异常都不许向外抛。
"""
from __future__ import annotations

import threading

from langchain_core.callbacks import BaseCallbackHandler

from agent_logging import logError

from . import context_usage, cost, count_tokens
from .usage import UsageAnchor, normalizeUsage

_lock = threading.RLock()
_anchors: dict[str, UsageAnchor] = {}
_sent_counts: dict[str, int] = {}
_STATS = {"anchors": 0, "callback_errors": 0, "skipped_without_usage": 0}

_EXACT_KEYS = (
    "provider",
    "anthropic_base_url",
    "api_key",
    "anthropic_client",
    "openai_client",
    "bedrock_client",
    "count_extra",
)


def _fail(error) -> None:
    with _lock:
        _STATS["callback_errors"] += 1
    try:
        logError(error, source="token_tracking")
    except Exception:
        pass


def _firstMessage(response):
    try:
        generations = getattr(response, "generations", None) or []
        if generations and generations[0]:
            return getattr(generations[0][0], "message", None)
    except Exception:
        pass
    return None


class UsageAnchorHandler(BaseCallbackHandler):
    """挂在 config["callbacks"] 上，采集 Usage 锚点 + 记账。"""

    def __init__(self, session_id: str):
        self.session_id = str(session_id)

    def on_chat_model_start(self, serialized, messages, *, run_id=None, **kwargs):
        try:
            sent = messages[0] if messages else []
            # state 里没有 system 消息（thought_node 临时拼的那条不算）
            count = sum(1 for message in sent if getattr(message, "type", None) != "system")
            with _lock:
                _sent_counts[str(run_id)] = count
        except Exception as e:  # noqa: BLE001
            _fail(e)

    def on_llm_end(self, response, *, run_id=None, **kwargs):
        try:
            with _lock:
                sent_count = _sent_counts.pop(str(run_id), None)
            message = _firstMessage(response)
            if message is None:
                return
            usage_metadata = getattr(message, "usage_metadata", None)
            if not usage_metadata:
                # 没有 Usage 就不覆盖旧锚点、不记账
                with _lock:
                    _STATS["skipped_without_usage"] += 1
                return
            usage = normalizeUsage(usage_metadata, getattr(message, "response_metadata", None))
            if sent_count is not None:
                anchor = UsageAnchor(
                    message_index=int(sent_count),
                    input_tokens=usage["input_tokens"],
                    cache_read=usage["cache_read"],
                    cache_creation=usage["cache_creation"],
                    output_tokens=usage["output_tokens"],
                    model=usage["model"],
                    source="callback",
                )
                with _lock:
                    _anchors[self.session_id] = anchor
                    _STATS["anchors"] += 1
            cost.recordCostState(
                self.session_id, usage, kind="chat", model=usage["model"]
            )
        except Exception as e:  # noqa: BLE001 - 回调不许把异常抛回图里
            _fail(e)

    def on_llm_error(self, error, *, run_id=None, **kwargs):
        # 失败不记锚点、不记账，但要把 sent_count 清掉
        try:
            with _lock:
                _sent_counts.pop(str(run_id), None)
        except Exception as e:  # noqa: BLE001
            _fail(e)


def getAnchor(session_id) -> UsageAnchor | None:
    with _lock:
        return _anchors.get(str(session_id))


def clearAnchor(session_id) -> None:
    """压缩/重置后清掉内存锚点（下标指向的旧消息列表已不存在）。"""
    with _lock:
        _anchors.pop(str(session_id), None)


def configureTokenManagement(
    *,
    model_requested,
    messages_provider=None,
    system_prompt="",
    tools=(),
    **sources,
) -> None:
    """一次性配置上下文来源与精确计数（server 启动时调用）。"""
    context_usage.configureContextSources(
        model_requested=model_requested,
        messages_provider=messages_provider,
        system_prompt=system_prompt,
        tools=tools,
        **sources,
    )
    context_usage.setAnchorProvider(getAnchor)
    exact_kwargs = {key: value for key, value in sources.items() if key in _EXACT_KEYS}
    if exact_kwargs:
        count_tokens.configureExactCounter(**exact_kwargs)


def getTrackingStats() -> dict:
    with _lock:
        return {
            "anchors": _STATS["anchors"],
            "callback_errors": _STATS["callback_errors"],
            "skipped_without_usage": _STATS["skipped_without_usage"],
            "sessions": len(_anchors),
            "pending_runs": len(_sent_counts),
        }


def _resetTrackingForTests() -> None:
    with _lock:
        _anchors.clear()
        _sent_counts.clear()
        _STATS["anchors"] = 0
        _STATS["callback_errors"] = 0
        _STATS["skipped_without_usage"] = 0
