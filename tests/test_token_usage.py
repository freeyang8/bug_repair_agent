"""Usage 归一化与锚点：真实形状 / 旧形状 / None / 消息定位 / 落盘后可反推。"""
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from token_management.usage import (
    UsageAnchor,
    anchorFromMessage,
    findLastUsageAnchor,
    hasUsage,
    normalizeUsage,
)

REAL_USAGE, REAL_META = (
    {"input_tokens": 345, "output_tokens": 22, "total_tokens": 367,
     "input_token_details": {"cache_read": 128}, "output_token_details": {}},
    {"model_name": "deepseek-flash", "finish_reason": "stop", "id": "resp-1"},
)


def test_normalize_real_shape():
    usage = normalizeUsage(REAL_USAGE, REAL_META)
    assert usage["input_tokens"] == 345
    assert usage["cache_read"] == 128
    assert usage["cache_creation"] == 0
    assert usage["input_uncached"] == 217
    assert usage["output_tokens"] == 22
    assert usage["model"] == "deepseek-flash"
    assert usage["model_requested"] is None


def test_normalize_old_shape_from_token_usage():
    response = {
        "model_name": "deepseek-flash",
        "token_usage": {
            "prompt_tokens": 345,
            "completion_tokens": 22,
            "total_tokens": 367,
            "prompt_tokens_details": {"cached_tokens": 128, "cache_write_tokens": None},
            "prompt_cache_hit_tokens": 128,
            "prompt_cache_miss_tokens": 217,
        },
    }
    usage = normalizeUsage({"input_tokens": 345, "output_tokens": 22}, response)
    assert usage["cache_read"] == 128
    assert usage["cache_creation"] == 0  # null → 0
    assert usage["input_uncached"] == 217


def test_normalize_cache_creation_from_token_usage():
    response = {"token_usage": {"prompt_tokens_details": {"cache_write_tokens": 40}}}
    usage = normalizeUsage({"input_tokens": 100, "output_tokens": 5}, response)
    assert usage["cache_creation"] == 40
    assert usage["input_uncached"] == 60


def test_normalize_none_is_all_zero():
    usage = normalizeUsage(None)
    assert usage["input_tokens"] == 0
    assert usage["output_tokens"] == 0
    assert usage["cache_read"] == 0
    assert usage["cache_creation"] == 0
    assert usage["input_uncached"] == 0
    assert usage["model"] is None


def test_normalize_never_negative_uncached():
    usage = normalizeUsage({"input_tokens": 10, "input_token_details": {"cache_read": 30}})
    assert usage["input_uncached"] == 0


def test_has_usage_only_ai_messages():
    ai = AIMessage(content="x", usage_metadata=REAL_USAGE)
    tool = ToolMessage(content="ok", tool_call_id="c1")
    assert hasUsage(ai) is True
    assert hasUsage(tool) is False
    assert hasUsage(HumanMessage(content="h")) is False
    assert hasUsage(AIMessage(content="no usage")) is False


def test_find_last_usage_anchor_skips_tail_message_without_usage():
    messages = [
        HumanMessage(content="hi"),
        AIMessage(content="a", usage_metadata=REAL_USAGE, response_metadata=REAL_META),
        ToolMessage(content="ok", tool_call_id="c1"),
        AIMessage(content="b"),
    ]
    anchor = findLastUsageAnchor(messages)
    assert anchor is not None
    assert anchor.message_index == 1
    assert anchor.input_tokens == 345
    assert anchor.source == "derived"
    assert anchor.model == "deepseek-flash"


def test_find_last_usage_anchor_none_when_no_usage():
    messages = [HumanMessage(content="hi"), AIMessage(content="a"), SystemMessage(content="s")]
    assert findLastUsageAnchor(messages) is None
    assert findLastUsageAnchor([]) is None


def test_tool_message_with_usage_field_is_ignored():
    tool = ToolMessage(content="ok", tool_call_id="c1")
    tool.usage_metadata = REAL_USAGE  # 手工塞进去，仍不算锚点
    assert findLastUsageAnchor([tool]) is None


def test_anchor_from_message_and_timestamp():
    message = AIMessage(
        content="a",
        usage_metadata=REAL_USAGE,
        response_metadata={"model_name": "deepseek-flash", "timestamp": "2026-11-29T06:00:00Z"},
    )
    anchor = anchorFromMessage(7, message)
    assert isinstance(anchor, UsageAnchor)
    assert anchor.message_index == 7
    assert anchor.cache_read == 128
    assert anchor.output_tokens == 22
    assert anchor.timestamp == "2026-11-29T06:00:00Z"


def test_anchor_has_no_fabricated_timestamp():
    message = AIMessage(content="a", usage_metadata=REAL_USAGE, response_metadata=REAL_META)
    assert anchorFromMessage(0, message).timestamp is None


def test_anchor_survives_session_store_roundtrip(tmp_path, monkeypatch):
    """重启后能从消息列表反推锚点。"""
    import session_store

    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path / "sessions")
    messages = [
        HumanMessage(content="hi"),
        AIMessage(content="a", usage_metadata=REAL_USAGE, response_metadata=REAL_META),
        ToolMessage(content="ok", tool_call_id="c1"),
    ]
    session_store.save_messages("tok-roundtrip", messages)
    loaded = session_store.load_messages("tok-roundtrip")
    assert loaded is not None
    anchor = findLastUsageAnchor(loaded)
    assert anchor is not None
    assert anchor.message_index == 1
    assert anchor.input_tokens == 345
    assert anchor.cache_read == 128
