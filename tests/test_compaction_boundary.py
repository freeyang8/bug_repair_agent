"""压缩结果结构：去重、保留段、原始消息层、可达性校验、Token 账本。"""
import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from compaction import boundary, config
from compaction.boundary import (
    G4n,
    R9n,
    VWe,
    computeMessagesToKeep,
    kOi,
    m9n,
    qho,
    validatePreservedGraph,
)
from compaction.errors import CompactionError
from compaction.prompts import NOTE


def _msg(cls, content, **kwargs):
    return cls(content=content, **kwargs)


def test_r9n_keeps_last_occurrence_order():
    assert R9n(["a", "b", "a", "c", "b"]) == ["a", "c", "b"]
    assert R9n([]) == []
    assert R9n(["x"]) == ["x"]


def test_qho_shapes():
    candidates = [HumanMessage(id="h1", content="a"), AIMessage(id="a1", content="b"), HumanMessage(id="h1", content="a")]
    result = qho(candidates, "boundary-1")
    assert result["preservedMessages"]["uuids"] == ["a1", "h1"]
    assert result["preservedMessages"]["allUuids"] == ["h1", "a1", "h1"]
    assert result["preservedSegment"] == {
        "headUuid": "a1",
        "anchorUuid": "boundary-1",
        "tailUuid": "h1",
    }

    empty = qho([], "boundary-2")
    assert empty["preservedSegment"]["headUuid"] is None
    assert empty["preservedSegment"]["tailUuid"] is None


def test_compute_keep_shifts_to_human_start():
    messages = [
        HumanMessage(content="第一问"),
        AIMessage(content="答一"),
        HumanMessage(content="第二问"),
        AIMessage(content="答二"),
    ]
    kept = computeMessagesToKeep(messages, budgetTokens=7)["messages"]
    assert [m.content for m in kept] == ["第二问", "答二"]

    # 预算为 0 且无附件 → 只留摘要
    assert computeMessagesToKeep(messages, budgetTokens=0)["messages"] == []


def test_compute_keep_media_always_kept():
    image_message = HumanMessage(
        content=[{"type": "text", "text": "看图"}, {"type": "image", "url": "http://x/1.png"}]
    )
    messages = [HumanMessage(content="开"), image_message, AIMessage(content="收")]
    result = computeMessagesToKeep(messages, budgetTokens=0)
    assert image_message in result["messages"]
    assert result["attachments"] == [
        {"message_id": image_message.id, "block_index": 1, "type": "image"}
    ]


def test_compute_keep_tool_attachment_keeps_parent_ai():
    parent = AIMessage(
        content="",
        tool_calls=[{"id": "call_img", "name": "tool1", "args": {}}],
    )
    tool = ToolMessage(
        content=[{"type": "image", "url": "http://x/2.png"}],
        tool_call_id="call_img",
        name="tool1",
    )
    result = computeMessagesToKeep([parent, tool], budgetTokens=0)
    assert result["messages"] == [parent, tool]
    assert result["attachments"][0]["message_id"] == tool.id


def test_compute_keep_skips_old_boundary():
    old = SystemMessage(
        content="旧边界", additional_kwargs={"subtype": "compact_boundary"}
    )
    messages = [old, HumanMessage(content="新问")]
    result = computeMessagesToKeep(messages, budgetTokens=100000)
    assert old not in result["messages"]


def test_m9n_modes():
    closing = AIMessage(content="收尾")
    tool_call = AIMessage(content="", tool_calls=[{"id": "c1", "name": "t", "args": {}}])
    messages = [
        HumanMessage(content="第一问"),
        tool_call,
        ToolMessage(content="结果", tool_call_id="c1", name="t"),
        closing,
        HumanMessage(content="第二问"),
        AIMessage(content="第二答"),
    ]

    only_human = m9n(messages, budgetTokens=100000, mode="messages")
    assert [m.content for m in only_human] == ["第一问", "第二问"]
    assert all(m.id is None for m in only_human)

    with_replies = m9n(messages, budgetTokens=100000, mode="messages_and_replies")
    assert [m.content for m in with_replies] == ["第一问", "收尾", "第二问", "第二答"]

    assert m9n(messages, budgetTokens=100000, mode="off") == []

    short = m9n(messages, budgetTokens=3, mode="messages")
    assert len(short) == 1  # 预算超出即停


def test_vwe_prepends_note():
    messages = [HumanMessage(id=None, content="第一问"), HumanMessage(id=None, content="第二问")]
    result = VWe(messages)
    assert result[0].content.startswith(NOTE)
    assert "第一问" in result[0].content
    assert result[1] is messages[1]
    assert VWe([]) == []


def test_koi_structure():
    messages = [HumanMessage(id="h1", content="问"), AIMessage(id="a1", content="答")]
    kept = [messages[1]]
    result = kOi(
        messages,
        "Summary:\n要点",
        trigger="manual",
        messagesToKeep=kept,
        attachments=[],
        preTokens=100,
    )

    assert result["boundaryMarker"] is result["projection"][0]
    assert result["boundaryMarker"].additional_kwargs["subtype"] == "compact_boundary"
    assert result["compactMetadata"]["preservedSegment"]["anchorUuid"] == result["boundaryMarker"].id
    assert result["compactMetadata"]["preservedSegment"]["headUuid"] == "a1"
    assert result["compactMetadata"]["trigger"] == "manual"
    assert result["compactMetadata"]["keptCount"] == 1
    assert result["compactMetadata"]["droppedCount"] == 1
    assert result["summaryMessages"] == [result["boundaryMarker"]]
    assert result["replacement"] is result["boundaryMarker"]

    content = result["boundaryMarker"].content
    assert content.startswith("This session is being continued")
    assert "Summary:\n要点" in content


def test_validate_passes_for_normal_result():
    messages = [
        HumanMessage(id="h1", content="问"),
        AIMessage(id="a1", content="", tool_calls=[{"id": "c1", "name": "t", "args": {}}]),
        ToolMessage(id="t1", content="ok", tool_call_id="c1"),
    ]
    result = kOi(messages, "Summary:\nx", messagesToKeep=messages)
    validatePreservedGraph(result)  # 不抛


def test_validate_rejects_unknown_uuid():
    messages = [HumanMessage(id="h1", content="问")]
    result = kOi(messages, "Summary:\nx", messagesToKeep=messages)
    result["compactMetadata"]["preservedMessages"]["uuids"].append("ghost")
    with pytest.raises(CompactionError) as exc_info:
        validatePreservedGraph(result)
    assert exc_info.value.code == "dangling_preserved_graph"


def test_validate_rejects_orphan_tool_message():
    messages = [HumanMessage(id="h1", content="问")]
    result = kOi(messages, "Summary:\nx", messagesToKeep=messages)
    orphan = ToolMessage(id="orphan", content="ok", tool_call_id="missing")
    result["projection"].append(orphan)
    with pytest.raises(CompactionError) as exc_info:
        validatePreservedGraph(result)
    assert exc_info.value.code == "dangling_preserved_graph"


def test_validate_rejects_duplicate_ids():
    messages = [HumanMessage(id="h1", content="问")]
    result = kOi(messages, "Summary:\nx", messagesToKeep=messages)
    result["projection"].append(HumanMessage(id="h1", content="重复"))
    with pytest.raises(CompactionError):
        validatePreservedGraph(result)


def test_g4n_ten_fields():
    messages = [HumanMessage(id="h1", content="问")]
    result = kOi(messages, "Summary:\n要点", messagesToKeep=messages)
    post = G4n(result)
    expected = {
        "postCompactSummaryTokens",
        "postCompactKeptTokens",
        "postCompactSkillListTokens",
        "postCompactMcpInstructionsTokens",
        "postCompactDeferredToolsTokens",
        "postCompactAgentListTokens",
        "postCompactFilesTokens",
        "postCompactPlanTokens",
        "postCompactHooksTokens",
        "postCompactRestTokens",
    }
    assert set(post) == expected
    assert post["postCompactSummaryTokens"] > 0
    assert post["postCompactMcpInstructionsTokens"] == 0
    assert post["postCompactRestTokens"] == 0


def test_g4n_counts_hook_text():
    messages = [HumanMessage(id="h1", content="问")]
    result = kOi(
        messages,
        "Summary:\nx",
        messagesToKeep=messages,
        hookResults=[{"newCustomInstructions": "保留姓名", "userDisplayMessage": "已压缩"}],
    )
    assert G4n(result)["postCompactHooksTokens"] > 0


def test_earlier_messages_enter_projection():
    messages = [HumanMessage(id="h1", content="问")]
    earlier = [HumanMessage(id=None, content=f"{NOTE}\n\n第一问")]
    result = kOi(
        messages,
        "Summary:\nx",
        messagesToKeep=messages,
        earlierMessages=earlier,
        earlierMode="messages",
    )
    assert result["projection"][1].content == earlier[0].content
    assert result["projection"][1].id  # 进 state 前补了唯一 id
    assert result["compactMetadata"]["earlierMessages"]["mode"] == "messages"
    assert result["compactMetadata"]["earlierMessages"]["count"] == 1
    validatePreservedGraph(result)


def test_keep_defaults_come_from_config(monkeypatch):
    messages = [HumanMessage(content="问"), AIMessage(content="答")]
    monkeypatch.setenv("COMPACT_KEEP_RECENT_TOKENS", "100000")
    assert computeMessagesToKeep(messages)["messages"] == messages
    monkeypatch.setenv("COMPACT_KEEP_RECENT_TOKENS", "0")
    assert computeMessagesToKeep(messages)["messages"] == []
    assert config.keepRecentTokens() == 0
