"""回调采集：锚点下标、派生锚点、chat 记账、默认路径不产生额外请求、导出面。"""
import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

import token_management as tm
from fakes import TOOLS, FakeChatModel, build_app
from token_management import tracking
from token_management.context_usage import collectContextData
from token_management.cost import ownCostLedger
from token_management.estimate import Tf
from token_management.usage import normalizeUsage


def configure():
    tm.configureTokenManagement(
        model_requested="deepseek-flash",
        system_prompt="sys",
        tools=TOOLS,
    )


def run_turn(model, session_id="tok-1"):
    cfg = {
        "configurable": {"thread_id": session_id},
        "callbacks": [tm.UsageAnchorHandler(session_id)],
    }
    app = build_app(model)
    return app.invoke({"messages": [("user", "hi")]}, cfg)


def test_callback_anchor_after_normal_turn():
    configure()
    result = run_turn(FakeChatModel(mode="tools_then_done"))
    messages = result["messages"]
    assert [m.type for m in messages] == ["human", "ai", "tool", "ai"]

    anchor = tm.getAnchor("tok-1")
    assert anchor is not None
    assert anchor.source == "callback"
    assert anchor.message_index == 3  # 最后一次调用发送了 human/ai/tool 三条 state 消息

    ledger = collectContextData("tok-1", messages)
    assert ledger["is_total_estimated"] is False
    assert ledger["new_messages_count"] == 0
    assert ledger["anchor"]["source"] == "callback"
    assert ledger["anchor"]["message_index"] == 3


def test_derived_anchor_when_memory_cleared():
    configure()
    result = run_turn(FakeChatModel(mode="tools_then_done"))
    tracking._resetTrackingForTests()  # 模拟进程重启：内存锚点没了
    assert tm.getAnchor("tok-1") is None

    ledger = collectContextData("tok-1", result["messages"])
    assert ledger["is_total_estimated"] is False
    assert ledger["anchor"]["source"] == "derived"
    assert ledger["anchor"]["message_index"] == 3


def test_manual_history_anchor_and_new_messages():
    configure()
    usage = normalizeUsage(
        {"input_tokens": 100, "output_tokens": 5, "total_tokens": 105},
        {"model_name": "deepseek-flash"},
    )
    messages = [
        HumanMessage(content="hi"),
        AIMessage(content="a", usage_metadata=usage, response_metadata={"model_name": "deepseek-flash"}),
        ToolMessage(content="ok", tool_call_id="c1"),
    ]
    tracking._resetTrackingForTests()

    ledger = collectContextData("tok-manual", messages)
    fixed = ledger["fixed"]
    assert ledger["anchor"]["message_index"] == 1
    assert ledger["new_messages_count"] == 1
    assert ledger["messages_tokens"] == max(0, 100 - fixed) + Tf([messages[2]], 3)


def test_chat_usage_is_recorded_in_cost_ledger():
    configure()
    run_turn(FakeChatModel(mode="tools_then_done"))
    snapshot = ownCostLedger("tok-1").snapshot()
    # 两次模型调用，两种响应都带 usage_metadata
    assert snapshot["by_kind"]["chat"]["requests"] == 2
    assert snapshot["totals"]["input_tokens"] > 0
    assert snapshot["totals"]["output_tokens"] > 0


def test_failed_turn_keeps_first_call_in_ledger():
    configure()
    with pytest.raises(ValueError):
        run_turn(FakeChatModel(mode="tools_with_bad"))
    snapshot = ownCostLedger("tok-1").snapshot()
    assert snapshot["by_kind"]["chat"]["requests"] == 1


def test_default_chat_path_makes_no_count_requests():
    configure()
    run_turn(FakeChatModel(mode="tools_then_done"))
    assert tm.getCountStats()["requests"] == 0
    assert tm.getCostStats()["records"] == 2


def test_exports_and_reset():
    names = [
        "Fb", "kM", "nie", "Tf", "dIn", "Can", "GFr", "qFr", "qmo",
        "collectContextData", "ead", "buildContextUsage", "computePluginTokenCost",
        "recordCostState", "ownCostLedger", "globalCostLedger", "normalizeUsage",
        "findLastUsageAnchor", "UsageAnchor", "shouldAutocompact",
        "configureTokenManagement", "getCostStats", "getCountStats", "CATEGORY_NAMES",
        "bytesPerTokenForModel", "estimateText", "estimateContent", "estimateMessages",
        "estimateNewMessages", "stripForCount", "dispatchCountTokens", "countTokensExact",
        "computeContextLedger", "mapContextUsage", "UsageAnchorHandler", "getAnchor",
    ]
    for name in names:
        assert hasattr(tm, name), name
    tm.resetForTests()
    tm.resetForTests()  # 幂等
    assert tm.getAnchor("nothing") is None


def test_configure_token_management_registers_sources():
    configure()
    ledger = collectContextData("tok-cfg", [])
    names = {item["name"]: item["tokens"] for item in ledger["categories"]}
    assert names["system_prompt"] == tm.kM("sys", 3)
    assert names["system_tools"] > 0
    assert names["mcp_tools"] == 0
    assert names["deferred_mcp_tools"] == 0
    assert ledger["model"] == "deepseek-flash"
    assert ledger["model_known"] is True
