"""本地估算：bytes-per-token、kM、nie、Tf、dIn。"""
from types import SimpleNamespace

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from token_management.estimate import (
    IMAGE_TOKENS,
    NON_TEXT_BLOCK_TOKENS,
    Tf,
    bytesPerTokenForModel,
    dIn,
    kM,
    nie,
)

# 与 agent_loop.py 里的原文一致（不要 import agent_loop：会触发 load_dotenv）
SYSTEM_PROMPT = "你是一个智能助手，会思考、调用工具、可观察工具返回结果并对任务进行调整。"


def test_bytes_per_token_for_model():
    assert bytesPerTokenForModel("claude-x") == 4
    assert bytesPerTokenForModel("claude-sonnet-4") == 4
    assert bytesPerTokenForModel("deepseek-flash") == 3
    assert bytesPerTokenForModel(None) == 4
    assert bytesPerTokenForModel("") == 4
    assert bytesPerTokenForModel("gpt-unknown") == 3


def test_kM_ceil_utf8_bytes():
    assert kM("abc", 3) == 1
    assert kM("abcd", 3) == 2
    assert kM("", 3) == 0
    assert kM(None, 3) == 0
    assert kM("你好", 3) == 2  # 6 字节 / 3
    assert kM("你", 3) == 1  # 3 字节 / 3


def test_nie_text_blocks_equal_plain_text():
    assert nie("hello") == nie([{"type": "text", "text": "hello"}])


def test_nie_tool_use_block():
    expected = kM("t", 3) + nie({"q": "x"}, 3)
    assert nie([{"type": "tool_use", "name": "t", "input": {"q": "x"}}]) == expected


def test_nie_image_and_document_constants():
    assert nie([{"type": "image"}]) == IMAGE_TOKENS
    assert nie([{"type": "image_url", "image_url": {"url": "http://x"}}]) == IMAGE_TOKENS
    assert nie([{"type": "document"}]) == NON_TEXT_BLOCK_TOKENS
    assert nie([{"type": "document", "text": "hello"}]) == kM("hello", 3)


def test_nie_tool_result_and_dict():
    assert nie([{"type": "tool_result", "content": "ok"}]) == kM("ok", 3)
    assert nie({"a": 1}) == kM('{"a":1}', 3)
    assert nie(None) == 0
    assert nie(123) == kM("123", 3)


def test_Tf_all_message_types_deterministic():
    human = HumanMessage(content="你好")
    ai = AIMessage(
        content="我来处理",
        tool_calls=[{"id": "c1", "name": "tool1", "args": {"query": "x"}}],
    )
    tool = ToolMessage(content="ok", tool_call_id="c1")
    system = SystemMessage(content="sys")

    assert Tf([human], 3) == kM("你好", 3)
    assert Tf([ai], 3) == kM("我来处理", 3) + kM("tool1", 3) + nie({"query": "x"}, 3)
    assert Tf([tool], 3) == kM("ok", 3)
    assert Tf([system], 3) == kM("sys", 3)
    assert Tf([], 3) == 0


def test_Tf_is_additive():
    messages = [
        HumanMessage(content="你好"),
        AIMessage(content="", tool_calls=[{"id": "c1", "name": "tool1", "args": {"q": "a"}}]),
        ToolMessage(content="ok", tool_call_id="c1"),
        AIMessage(content="done"),
    ]
    assert Tf(messages, 3) == sum(Tf([m], 3) for m in messages)


def test_dIn_uses_explicit_anchor():
    messages = [
        HumanMessage(content="hi"),
        AIMessage(content="回复"),
        ToolMessage(content="ok", tool_call_id="c1"),
        AIMessage(content="done"),
    ]
    anchor = SimpleNamespace(message_index=1)
    tokens, count = dIn(messages, 3, anchor=anchor)
    assert count == 2
    assert tokens == Tf(messages[2:], 3)


def test_dIn_without_anchor_estimates_everything():
    messages = [HumanMessage(content="hi"), AIMessage(content="done")]
    tokens, count = dIn(messages, 3)
    assert count == 2
    assert tokens == Tf(messages, 3)


def test_calibration_system_prompt_is_36():
    """把第 0 节的实测值钉住：108 字节 / 3 = 36。"""
    assert len(SYSTEM_PROMPT.encode("utf-8")) == 108
    assert kM(SYSTEM_PROMPT, 3) == 36
