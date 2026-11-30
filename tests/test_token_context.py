"""上下文分类账本：公式逐项、截断、未知模型、14 类别、精确模式合并。"""
import pytest
from langchain_core.messages import AIMessage, HumanMessage

import token_fakes as tf
from token_management import count_tokens as ct
from token_management.context_usage import (
    CATEGORY_NAMES,
    buildContextUsage,
    collectContextData,
    configureContextSources,
    ead,
    qmo,
    shouldAutocompact,
)
from token_management.cost import _resetCostForTests
from token_management.models import ModelInfo
from token_management.usage import UsageAnchor

OPENAI_TOOL = {
    "type": "function",
    "function": {
        "name": "tool1",
        "description": "示例工具1",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
    },
}

SMALL = ModelInfo(
    context_window=10_000,
    max_output=4_000,
    default_max_output=8_192,
    bytes_per_token=3,
    autocompact_buffer=1_000,
    output_reserve=1_000,
)


def _text(tokens: int) -> str:
    """造一段恰好估算为 tokens 个 token 的 ASCII 文本（3 字节/token）。"""
    return "a" * (tokens * 3)


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    for key in ("TOKEN_EXACT_METHOD", "TOKEN_EXACT_TIMEOUT_S", "TOKEN_EXACT_MAX_RETRIES"):
        monkeypatch.delenv(key, raising=False)
    from token_management.context_usage import _resetContextForTests

    _resetContextForTests()
    ct._resetCountForTests()
    _resetCostForTests()
    yield
    _resetContextForTests()
    ct._resetCountForTests()
    _resetCostForTests()


def test_formula_with_anchor():
    messages = [HumanMessage(content="a"), HumanMessage(content="b"), HumanMessage(content=_text(50))]
    anchor = UsageAnchor(message_index=1, input_tokens=500)
    ledger = qmo(messages, anchor=anchor, fixed_items={"system_prompt": 100}, model_info=SMALL)

    assert ledger["fixed"] == 100
    assert ledger["buffer"] == 2_000
    assert ledger["available"] == 7_900
    assert ledger["new_messages_tokens"] == 50
    assert ledger["new_messages_count"] == 1
    assert ledger["messages_tokens_raw"] == 450  # 500 - 100 + 50
    assert ledger["messages_tokens"] == 450
    assert ledger["total_tokens"] == 550
    assert ledger["is_total_estimated"] is False
    assert ledger["over_limit"] is False
    assert ledger["free_space"] == 7_900 - 450
    assert ledger["percentage"] == round(100 * 550 / 10_000, 1)


def test_truncation_when_over_available():
    messages = [HumanMessage(content="a"), HumanMessage(content="b"), HumanMessage(content=_text(50))]
    anchor = UsageAnchor(message_index=1, input_tokens=20_000)
    ledger = qmo(messages, anchor=anchor, fixed_items={"system_prompt": 100}, model_info=SMALL)

    assert ledger["messages_tokens_raw"] == 19_950
    assert ledger["messages_tokens"] == 7_900
    assert ledger["over_limit"] is True
    assert ledger["free_space"] == 0
    assert ledger["total_tokens"] == 100 + 7_900


def test_max_zero_when_anchor_below_fixed():
    messages = [HumanMessage(content="a"), HumanMessage(content="b"), HumanMessage(content=_text(10))]
    anchor = UsageAnchor(message_index=1, input_tokens=40)
    ledger = qmo(messages, anchor=anchor, fixed_items={"system_prompt": 100}, model_info=SMALL)

    assert ledger["messages_tokens"] == 10
    assert ledger["total_tokens"] == 110


def test_no_anchor_uses_local_estimate_for_everything():
    messages = [HumanMessage(content="hi"), AIMessage(content="done")]
    ledger = qmo(messages, anchor=None, fixed_items={"system_prompt": 100}, model_info=SMALL)

    assert ledger["is_total_estimated"] is True
    assert ledger["anchor"] is None
    from token_management.estimate import Tf

    assert ledger["messages_tokens"] == Tf(messages, 3)
    assert ledger["new_messages_count"] == 2


def test_unknown_model_does_not_truncate():
    messages = [HumanMessage(content=_text(50))]
    anchor = UsageAnchor(message_index=0, input_tokens=20_000)
    ledger = qmo(messages, anchor=anchor, fixed_items={"system_prompt": 100}, model_info=None)

    assert ledger["context_window"] is None
    assert ledger["available"] is None
    assert ledger["percentage"] is None
    assert ledger["over_limit"] is None
    assert ledger["messages_tokens"] == ledger["messages_tokens_raw"] == 19_900


def test_build_context_usage_structure():
    configureContextSources(
        model_requested="deepseek-flash",
        system_prompt="sys",
        tools=[OPENAI_TOOL],
        mcp_tools=[
            {"name": "mcp_a", "content": "aaa"},
            {"name": "mcp_b", "content": "bbbb"},
        ],
    )
    ledger = collectContextData("ctx-1", [HumanMessage(content="hi")])
    usage = buildContextUsage(ledger)

    required = {
        "model", "total_tokens", "raw_max_tokens", "percentage", "over_limit",
        "categories", "mcp_tools", "memory_files", "agents", "skills",
    }
    assert required <= set(usage)
    assert [item["name"] for item in usage["categories"]] == list(CATEGORY_NAMES)
    assert [item["name"] for item in usage["mcp_tools"]] == ["mcp_a", "mcp_b"]
    assert usage["memory_files"] == []
    assert usage["agents"] == []
    assert usage["skills"] == []
    assert usage["raw_max_tokens"] == 1_000_000
    assert usage["model"] == "deepseek-flash"
    assert usage["model_requested"] == "deepseek-flash"
    assert usage["effective_max_tokens"] == 1_000_000 - 13_000 - 8_192
    assert usage["is_total_estimated"] is True


def test_named_entries_increase_fixed():
    configureContextSources(model_requested="deepseek-flash", system_prompt="sys")
    before = collectContextData("ctx-2", [])["fixed"]
    configureContextSources(
        mcp_tools=[{"name": "mcp_a", "content": "aaa"}, {"name": "mcp_b", "content": "bbbb"}]
    )
    after = collectContextData("ctx-2", [])
    assert after["fixed"] > before
    usage = buildContextUsage(after)
    assert len(usage["mcp_tools"]) == 2
    assert sum(item["tokens"] for item in usage["mcp_tools"]) == after["fixed"] - before


def test_fourteen_categories_always_present():
    configureContextSources(model_requested="deepseek-flash")
    ledger = collectContextData("ctx-3", [])
    assert len(ledger["categories"]) == 14
    assert [item["name"] for item in ledger["categories"]] == list(CATEGORY_NAMES)
    assert CATEGORY_NAMES[:10] == (
        "system_prompt", "system_tools", "mcp_tools", "mcp_instructions",
        "deferred_mcp_tools", "deferred_system_tools", "agents", "memory_files",
        "skills", "slash_commands",
    )


def test_should_autocompact():
    assert shouldAutocompact({"messages_tokens": 8_000, "available": 7_900}) is True
    assert shouldAutocompact({"messages_tokens": 100, "available": 7_900}) is False
    assert shouldAutocompact({"messages_tokens": 100, "available": None}) is False
    assert shouldAutocompact({"messages_tokens": 6_000, "available": 7_900}) is False
    assert shouldAutocompact({"messages_tokens": 6_000, "available": 7_000}, threshold=0.85) is True


def test_collect_uses_anchor_from_messages():
    configureContextSources(model_requested="deepseek-flash", system_prompt="sys", tools=[OPENAI_TOOL])
    messages = [
        HumanMessage(content="hi"),
        AIMessage(
            content="a",
            usage_metadata={"input_tokens": 500, "output_tokens": 10, "total_tokens": 510},
            response_metadata={"model_name": "deepseek-flash"},
        ),
    ]
    ledger = collectContextData("ctx-4", messages)
    assert ledger["is_total_estimated"] is False
    assert ledger["anchor"]["message_index"] == 1
    assert ledger["anchor"]["source"] == "derived"
    assert ledger["new_messages_count"] == 0


def test_exact_mode_uses_differential_count():
    configureContextSources(model_requested="deepseek-flash", system_prompt="sys", tools=[OPENAI_TOOL])
    fake = tf.FakeCountTokensClient([30, 36, 298, 331])
    ct.configureExactCounter(anthropic_client=fake)

    ledger = collectContextData("ctx-5", [HumanMessage(content="hi")], exact=True)
    usage = buildContextUsage(ledger)
    assert ledger["count_method"] == "count_tokens"
    assert ledger["count_requests"] == 4
    assert ledger["is_total_estimated"] is False
    assert usage["categories"][0]["method"] == "exact_count"
    assert usage["categories"][0]["tokens"] == 36  # 6 + baseline 30
    assert usage["categories"][1]["tokens"] == 268
    messages_entry = next(i for i in usage["categories"] if i["name"] == "messages")
    assert messages_entry["method"] == "exact_count"
    assert messages_entry["tokens"] == 331 - 36 - 268
    assert ledger["total_tokens"] == 331


def test_exact_mode_falls_back_when_total_fails():
    configureContextSources(model_requested="deepseek-flash", system_prompt="sys")
    ct.configureExactCounter(anthropic_client=tf.FakeCountTokensClient([], fail_times=99))
    ledger = collectContextData("ctx-6", [HumanMessage(content="hi")], exact=True)
    assert ledger["is_total_estimated"] is True
    assert ledger["count_method"] == "local_estimate"


def test_ead_is_subset_of_build():
    configureContextSources(model_requested="deepseek-flash", system_prompt="sys")
    ledger = collectContextData("ctx-7", [])
    base = ead(ledger)
    full = buildContextUsage(ledger)
    for key, value in base.items():
        assert full[key] == value
    assert "mcp_tools" not in base
