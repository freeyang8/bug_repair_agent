"""摘要提示词：文案、三套模板、对话渲染、工具策略。"""
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from compaction import prompts
from compaction.prompts import (
    BOUNDARY_EPILOGUE,
    BOUNDARY_PREAMBLE,
    EAS_TEXT,
    HEADER,
    HRi,
    Ihe,
    L4N_TEXT,
    NOTE,
    PLACEHOLDER,
    SUMMARY_FORMAT,
    TOOL_BAN_END,
    TRUNCATION_META,
    VAS_TEXT,
    Eas,
    compactToolPolicy,
    l4n,
    renderConversation,
    vas,
)


def _conversation_messages():
    return [
        HumanMessage(content="帮我修 bug"),
        AIMessage(content="", tool_calls=[{"id": "call_1", "name": "tool1", "args": {"query": "a"}}]),
        ToolMessage(content="ok", tool_call_id="call_1", name="tool1"),
        AIMessage(content="修好了"),
    ]


def test_header_content():
    assert HEADER.startswith("CRITICAL: Respond with TEXT ONLY.")
    assert "Tool calls will be REJECTED" in HEADER
    assert TOOL_BAN_END in HEADER
    assert Ihe in HEADER
    for section in (
        "<analysis>",
        "</analysis>",
        "<summary>",
        "</summary>",
        "1.Primary Request and Intent",
        "6.All user messages",
        "9.Optional Next Step",
    ):
        assert section in SUMMARY_FORMAT
    assert SUMMARY_FORMAT in HEADER


def test_templates_shape():
    for builder in (l4n, vas):
        messages = builder("对话内容")
        assert len(messages) == 2
        assert isinstance(messages[0], SystemMessage)
        assert isinstance(messages[1], HumanMessage)
        assert messages[0].content == HEADER

    recompact = Eas("旧摘要", "新对话")
    assert len(recompact) == 2
    assert isinstance(recompact[1], HumanMessage)


def test_template_bodies():
    assert L4N_TEXT in l4n("x")[1].content
    assert VAS_TEXT in vas("x")[1].content

    body = Eas("旧摘要内容", "新对话内容")[1].content
    assert EAS_TEXT in body
    assert "<earlier_summary>\n旧摘要内容\n</earlier_summary>" in body
    assert "<conversation>\n新对话内容\n</conversation>" in body


def test_custom_instructions():
    body = l4n("x", customInstructions="保留 X")[1].content
    assert "保留 X" in body
    assert "Additional instructions:" in body
    assert "保留 X" in Eas("旧", "x", customInstructions="保留 X")[1].content
    assert "保留 X" in vas("x", customInstructions="保留 X")[1].content


def test_render_conversation_prefixes():
    rendered = renderConversation(_conversation_messages())
    assert "[user] 帮我修 bug" in rendered
    assert "[assistant] 修好了" in rendered
    assert "[tool_use id=call_1 name=tool1] {\"query\":\"a\"}" in rendered
    assert "[tool_result id=call_1 name=tool1]\nok" in rendered


def test_render_conversation_strips_large_tool_results():
    big = ToolMessage(content="z" * 3000, tool_call_id="call_9", name="tool1")
    rendered = renderConversation([big], stripNonEssential=True)
    assert "[tool result omitted: 3000 chars]" in rendered
    assert "z" * 10 not in rendered

    kept = renderConversation([big], stripNonEssential=False)
    assert "z" * 3000 in kept


def test_render_conversation_handles_block_content():
    human = HumanMessage(content=[{"type": "text", "text": "第一段"}, {"type": "text", "text": "第二段"}])
    rendered = renderConversation([human])
    assert "第一段" in rendered and "第二段" in rendered


def test_compact_tool_policy_always_false():
    assert compactToolPolicy("tool1", {}) is False
    assert compactToolPolicy() is False
    assert compactToolPolicy("a", "b", "c") is False


def test_copy_constants():
    assert NOTE.startswith("This conversation was compacted.")
    assert "word for word" in NOTE
    assert TRUNCATION_META == "[earlier conversation truncated for compaction retry]"
    assert PLACEHOLDER.startswith("[Older tool result cleared by microcompact")
    assert HRi.startswith("旧的 tool_result 可能已经被替换为占位符")
    assert BOUNDARY_PREAMBLE.startswith("This session is being continued")
    assert BOUNDARY_EPILOGUE.startswith("Please continue the conversation")
    assert prompts.OMIT_THRESHOLD_CHARS == 2000
