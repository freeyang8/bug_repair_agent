"""精确计数：数据清理、格式转换、三 Provider、降级链、差分计数。全部不联网。"""
import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

import token_fakes as tf
from token_management import count_tokens as ct
from token_management.cost import _resetCostForTests, ownCostLedger

OPENAI_TOOL = {
    "type": "function",
    "function": {
        "name": "tool1",
        "description": "示例",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
    },
}


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    for key in ("TOKEN_EXACT_METHOD", "TOKEN_EXACT_TIMEOUT_S", "TOKEN_EXACT_MAX_RETRIES"):
        monkeypatch.delenv(key, raising=False)
    ct._resetCountForTests()
    _resetCostForTests()
    yield
    ct._resetCountForTests()
    _resetCostForTests()


class FakeBedrockClient:
    def __init__(self, tokens=331):
        self.tokens = tokens
        self.calls = []

    def count_tokens(self, **kwargs):
        self.calls.append(kwargs)
        return {"inputTokens": self.tokens}


class FlakyCountClient:
    """按预设脚本逐次返回/抛错，用于"某一步失败"的场景。"""

    def __init__(self, results):
        self.results = list(results)
        self.calls = []
        inner = self

        class _Beta:
            class messages:  # noqa: N801
                @staticmethod
                def count_tokens(**kwargs):
                    inner.calls.append(kwargs)
                    item = inner.results.pop(0)
                    if isinstance(item, Exception):
                        raise item
                    return type("Usage", (), {"input_tokens": item})()

        self.beta = _Beta()


def test_strip_for_count_is_recursive_and_pure():
    source = {
        "caller": 1,
        "x": {
            "eager_input_streaming": True,
            "tool_reference": "r",
            "id": "keep",
            "cache_control": {"type": "ephemeral"},
            "nested": [{"signature": "s", "thinking": "t", "text": "ok"}],
        },
    }
    cleaned = ct.Can(source)
    assert cleaned == {"x": {"id": "keep", "nested": [{"text": "ok"}]}}
    # 入参未被修改
    assert source["caller"] == 1
    assert "cache_control" in source["x"]
    assert source["x"]["nested"][0]["signature"] == "s"


def test_to_anthropic_messages():
    messages = [
        SystemMessage(content="sys"),
        HumanMessage(content="hi"),
        AIMessage(
            content="",
            tool_calls=[{"id": "call_1", "name": "tool1", "args": {"query": "a"}}],
        ),
        ToolMessage(content="r1", tool_call_id="call_1"),
        ToolMessage(content="r2", tool_call_id="call_1"),
    ]
    system, converted = ct.toAnthropicMessages(messages)
    assert system == "sys"
    assert [m["role"] for m in converted] == ["user", "assistant", "user"]
    tool_use = converted[1]["content"][0]
    assert tool_use["type"] == "tool_use"
    assert tool_use["id"] == "call_1"
    assert tool_use["name"] == "tool1"
    assert tool_use["input"] == {"query": "a"}
    # 两条连续 ToolMessage 合并进同一条 user 消息
    results = converted[2]["content"]
    assert [block["type"] for block in results] == ["tool_result", "tool_result"]
    assert [block["tool_use_id"] for block in results] == ["call_1", "call_1"]


def test_to_anthropic_tools():
    converted = ct.toAnthropicTools([OPENAI_TOOL])
    assert converted[0]["name"] == "tool1"
    assert converted[0]["input_schema"]["properties"]["query"]["type"] == "string"
    assert ct.toAnthropicTools([]) is None
    assert ct.toAnthropicTools(None) is None


def test_to_openai_messages_and_tools():
    messages = [
        SystemMessage(content="sys"),
        HumanMessage(content="hi"),
        AIMessage(content="", tool_calls=[{"id": "c1", "name": "tool1", "args": {"q": "a"}}]),
        ToolMessage(content="ok", tool_call_id="c1"),
    ]
    converted = ct.toOpenAIMessages(messages)
    assert [m["role"] for m in converted] == ["system", "user", "assistant", "tool"]
    assert converted[2]["tool_calls"][0]["function"]["name"] == "tool1"
    assert converted[3]["tool_call_id"] == "c1"
    assert ct.toOpenAITools([OPENAI_TOOL]) == [OPENAI_TOOL]


def test_to_openai_messages_keeps_reasoning_content():
    message = AIMessage(
        content="",
        additional_kwargs={"reasoning_content": "先想一下"},
        tool_calls=[{"id": "c1", "name": "tool1", "args": {"q": "a"}}],
    )
    converted = ct.toOpenAIMessages([message])[0]
    # 思考模式下不回传 reasoning_content 会 400
    assert converted["reasoning_content"] == "先想一下"
    assert converted["tool_calls"][0]["id"] == "c1"


def test_fallback_disables_thinking(monkeypatch):
    monkeypatch.setenv("TOKEN_EXACT_METHOD", "fallback")
    openai_client = tf.FakeOpenAIClient(prompt_tokens=[10])
    ct.configureExactCounter(openai_client=openai_client)
    assert ct.qFr("deepseek-chat", [HumanMessage(content="hi")]) == 10
    assert openai_client.calls[1]["extra_body"] == {"thinking": {"type": "disabled"}}


def test_anthropic_branch_counts_and_strips(monkeypatch):
    monkeypatch.setenv("TOKEN_EXACT_METHOD", "count_tokens")
    fake = tf.FakeCountTokensClient([331])
    ct.configureExactCounter(anthropic_client=fake)

    message = HumanMessage(
        content=[{"type": "text", "text": "hi", "cache_control": {"type": "ephemeral"}}]
    )
    value = ct.qFr("deepseek-flash", [message], [OPENAI_TOOL])
    assert value == 331
    call = fake.calls[0]
    assert call["model"] == "deepseek-flash"
    assert call["thinking"] == {"type": "disabled"}  # DeepSeek 必须关思考
    assert call["messages"][0]["content"][0] == {"type": "text", "text": "hi"}
    assert call["tools"][0]["name"] == "tool1"


def test_fallback_to_openai_when_anthropic_fails(monkeypatch):
    monkeypatch.setenv("TOKEN_EXACT_METHOD", "auto")
    anthropic_client = tf.FakeCountTokensClient([1], fail_times=1)
    openai_client = tf.FakeOpenAIClient(prompt_tokens=[10])
    ct.configureExactCounter(
        anthropic_client=anthropic_client, openai_client=openai_client
    )

    value = ct.qFr("deepseek-chat", [HumanMessage(content="Hi, how are you?")])
    assert value == 10
    assert anthropic_client.calls  # 先试过免费路径
    assert openai_client.calls[0] == {"with_options": {"timeout": 10.0, "max_retries": 1}}
    assert openai_client.calls[1]["max_tokens"] == 1
    snapshot = ownCostLedger(ct.GLOBAL_COST_SESSION).snapshot()
    assert snapshot["by_kind"]["count_tokens"]["requests"] == 1
    assert snapshot["totals"]["cost"] > 0


def test_all_branches_fail_returns_none(monkeypatch):
    monkeypatch.setenv("TOKEN_EXACT_METHOD", "auto")
    ct.configureExactCounter(
        anthropic_client=tf.FakeCountTokensClient([], fail_times=99),
        openai_client=tf.FakeOpenAIClient(fail_times=99),
    )
    assert ct.qFr("deepseek-flash", [HumanMessage(content="hi")]) is None
    stats = ct.getCountStats()
    assert stats["failures"] >= 1
    assert stats["requests"] >= 2


def test_forced_fallback_skips_anthropic(monkeypatch):
    monkeypatch.setenv("TOKEN_EXACT_METHOD", "fallback")
    anthropic_client = tf.FakeCountTokensClient([331])
    openai_client = tf.FakeOpenAIClient(prompt_tokens=[10])
    ct.configureExactCounter(
        anthropic_client=anthropic_client, openai_client=openai_client
    )
    assert ct.qFr("deepseek-flash", [HumanMessage(content="hi")]) == 10
    assert anthropic_client.calls == []
    assert ct.getCountStats()["by_method"]["fallback"] == 1


def test_bedrock_branch():
    bedrock = FakeBedrockClient(331)
    ct.configureExactCounter(provider="bedrock", bedrock_client=bedrock)
    assert ct.qFr("anthropic.claude-x", [HumanMessage(content="hi")]) == 331
    assert bedrock.calls[0]["modelId"] == "anthropic.claude-x"
    assert "messages" in bedrock.calls[0]["input"]


def test_env_overrides_timeout_and_retries(monkeypatch):
    monkeypatch.setenv("TOKEN_EXACT_METHOD", "fallback")
    monkeypatch.setenv("TOKEN_EXACT_MAX_RETRIES", "2")
    monkeypatch.setenv("TOKEN_EXACT_TIMEOUT_S", "3.5")
    openai_client = tf.FakeOpenAIClient(prompt_tokens=[10])
    ct.configureExactCounter(openai_client=openai_client)
    assert ct.qFr("deepseek-flash", [HumanMessage(content="hi")]) == 10
    assert openai_client.calls[0]["with_options"] == {"timeout": 3.5, "max_retries": 2}


def test_differential_count_math_and_cache(monkeypatch):
    monkeypatch.setenv("TOKEN_EXACT_METHOD", "count_tokens")
    fake = tf.FakeCountTokensClient([30, 56, 298, 331])
    ct.configureExactCounter(anthropic_client=fake)

    categories = {"system_prompt": "sys", "system_tools": [OPENAI_TOOL]}
    result = ct.differentialCount(
        "deepseek-flash", [HumanMessage(content="hi")], categories=categories
    )
    assert result["baseline"] == 30
    assert result["categories"]["system_prompt"] == 56  # 26 + baseline 30
    assert result["categories"]["system_tools"] == 268
    assert result["messages"] == 7  # 331 - 56 - 268
    assert result["total"] == 331
    assert result["requests"] == 4
    assert result["failed"] == []
    assert ct.getCountStats()["requests"] == 4

    again = ct.differentialCount(
        "deepseek-flash", [HumanMessage(content="hi")], categories=categories
    )
    assert again["requests"] == 0  # 同一内容命中进程内缓存
    assert again["total"] == 331
    assert ct.getCountStats()["cache_hits"] >= 4


def test_differential_count_empty_category_costs_nothing():
    client = tf.FakeCountTokensClient([30, 331])
    ct.configureExactCounter(anthropic_client=client)
    result = ct.differentialCount(
        "deepseek-flash", [HumanMessage(content="hi")],
        categories={"system_prompt": "", "system_tools": []},
    )
    # 空类别不发请求（只有 baseline + 全量两次）；模板开销并入 system_prompt，
    # 保证"各类别相加 == total"，不把 30 tokens 的聊天模板算进 messages
    assert result["categories"] == {"system_prompt": 30, "system_tools": 0}
    assert result["requests"] == 2
    assert result["messages"] == 301
    assert result["total"] == 331


def test_differential_count_marks_failed_category():
    client = FlakyCountClient([30, RuntimeError("boom"), 331])
    ct.configureExactCounter(anthropic_client=client)
    result = ct.differentialCount(
        "deepseek-flash", [HumanMessage(content="hi")],
        categories={"system_prompt": "sys"},
    )
    assert result["categories"]["system_prompt"] is None
    assert "system_prompt" in result["failed"]
    assert result["messages"] is None
    assert result["total"] == 331
