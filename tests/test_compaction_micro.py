"""微压缩：候选计算、阈值、原位替换、持久化、恢复、事件。"""
import json

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

import agent_logging
from agent_logging import telemetry
from compaction import access, config, micro
from compaction.prompts import PLACEHOLDER
from compaction_fakes import install, seed


class RecordingSink:
    def __init__(self):
        self.events = []

    def send(self, events):
        self.events.extend(events)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for key in ("COMPACT_MICROCOMPACT", "MICROCOMPACT_KEEP_RECENT"):
        monkeypatch.delenv(key, raising=False)
    micro._resetMicroForTests()
    yield
    micro._resetMicroForTests()


def _tool(content, call_id, message_id=None, name="tool1"):
    return ToolMessage(
        content=content, tool_call_id=call_id, name=name, id=message_id or f"msg-{call_id}"
    )


def _big_conversation(size=80000):
    return [
        HumanMessage(content="问一", id="h1"),
        AIMessage(
            content="",
            id="a1",
            tool_calls=[{"id": "call_1", "name": "tool1", "args": {"query": "a"}}],
        ),
        ToolMessage(content="x" * size, tool_call_id="call_1", name="tool1", id="t1"),
        HumanMessage(content="问二", id="h2"),
        AIMessage(
            content="",
            id="a2",
            tool_calls=[{"id": "call_2", "name": "tool1", "args": {"query": "b"}}],
        ),
        ToolMessage(content="小结果", tool_call_id="call_2", name="tool1", id="t2"),
    ]


def test_FRi_keep_recent_and_candidates():
    messages = [_tool("a", "call_1"), _tool("b", "call_2"), _tool("c", "call_3"), _tool("d", "call_4")]
    data = micro.FRi(messages, 3)
    assert data["keepSet"] == {messages[1].id, messages[2].id, messages[3].id}
    assert [item["tool_use_id"] for item in data["candidates"]] == ["call_1"]
    # 内容极短时占位符比原文还长，tokensSaved 可以是负数——所以有 20000 的阈值
    assert data["tokensSaved"] < 0

    everything = micro.FRi(messages, 0)
    assert everything["keepSet"] == set()
    assert len(everything["candidates"]) == 4


def test_FRi_skips_placeholder_and_reference():
    messages = [
        _tool(PLACEHOLDER, "call_1"),
        _tool("compact://tool_result/s1/call_2", "call_2"),
        _tool("真实内容", "call_3"),
    ]
    data = micro.FRi(messages, 0)
    assert [item["tool_use_id"] for item in data["candidates"]] == ["call_3"]


def test_FRi_tokens_saved_math():
    content = "y" * 3000
    message = _tool(content, "call_1")
    placeholder_tokens = config.estimateTokens([ToolMessage(content=PLACEHOLDER, tool_call_id="p")])
    data = micro.FRi([message], 0)
    assert data["tokensSaved"] == config.estimateTokens([message]) - placeholder_tokens


def test_Ysl_below_threshold_returns_none():
    messages = [_tool("short", "call_1"), _tool("tiny", "call_2")]
    assert micro.Ysl(messages, 1, session_id="s1") is None


def test_Ysl_replaces_and_reports(tmp_path, monkeypatch):
    install(tmp_path)
    monkeypatch.setenv("MICROCOMPACT_KEEP_RECENT", "1")
    messages = _big_conversation()

    result = micro.Ysl(messages, 1, session_id="s1", trigger="auto")
    assert result is not None
    assert result["toolsCleared"] == 1
    assert result["toolsKept"] == 1
    assert result["keepRecent"] == 1
    assert result["tokensSaved"] >= 20000
    assert result["trigger"] == "auto"
    assert len(result["newMessages"]) == len(messages)


def test_replace_keeps_objects_and_ids():
    messages = [HumanMessage(content="问"), AIMessage(content="答"), _tool("内容", "call_1"), _tool("保留", "call_2")]
    cleared = {messages[2].id}
    refs = {"call_1": "compact://tool_result/s1/call_1"}

    replaced = micro.replaceToolResults(messages, cleared, refs)
    assert replaced[0] is messages[0]
    assert replaced[1] is messages[1]
    assert replaced[3] is messages[3]
    assert replaced[2].id == messages[2].id
    assert replaced[2].tool_call_id == "call_1"
    assert replaced[2].name == "tool1"
    assert replaced[2].content == "compact://tool_result/s1/call_1"
    assert len(replaced) == len(messages)


def test_persist_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("BUG_REPAIR_AGENT_HOME", str(tmp_path / "home"))
    ref = micro.persist("原始内容", "call_9", session_id="s1", message_id="m1")
    assert ref == "compact://tool_result/s1/call_9"

    path = micro._resultPath("s1", "call_9")
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["content"] == "原始内容"
    assert payload["tool_use_id"] == "call_9"
    assert payload["message_id"] == "m1"

    assert micro.persist("", "call_x", session_id="s1") is None
    assert micro.persist(None, "call_x", session_id="s1") is None


def test_persist_failure_returns_none(tmp_path, monkeypatch):
    blocked = tmp_path / "blocked"
    blocked.write_text("我是文件，不是目录", encoding="utf-8")
    monkeypatch.setattr(micro, "_resultPath", lambda sid, tid: blocked / "x.json")
    assert micro.persist("内容", "call_1", session_id="s1") is None


def test_maybe_microcompact_updates_state_and_emits(tmp_path, monkeypatch):
    app, _, persisted = install(tmp_path)
    messages = _big_conversation()
    seed(app, "s1", messages)
    monkeypatch.setenv("MICROCOMPACT_KEEP_RECENT", "1")

    sink = RecordingSink()
    telemetry.setTelemetrySink(sink)

    result = micro.maybeMicrocompact("s1")
    assert result is not None
    assert result["toolsCleared"] == 1
    assert result["toolsKept"] == 1

    state = access.get_messages("s1")
    assert len(state) == len(messages)
    assert state[2].id == messages[2].id
    assert str(state[2].content).startswith("compact://tool_result/")
    assert state[5].id == messages[5].id
    assert state[5].content == "小结果"

    assert "s1" in persisted
    assert len(persisted["s1"]) == len(messages)

    agent_logging.flushTelemetry()
    event = next(e for e in sink.events if e["event"] == "tengu_time_based_microcompact")
    for key in ("tools_cleared", "tools_kept", "keep_recent", "tokens_saved", "trigger"):
        assert key in event
    assert event["tools_cleared"] == 1

    # 已是占位符 / 引用 → 再调不再触发
    assert micro.maybeMicrocompact("s1") is None


def test_hint_sets_trigger(tmp_path, monkeypatch):
    app, _, _ = install(tmp_path)
    seed(app, "s1", _big_conversation())
    monkeypatch.setenv("MICROCOMPACT_KEEP_RECENT", "1")

    micro.hint("s1")
    result = micro.maybeMicrocompact("s1")
    assert result is not None
    assert result["trigger"] == "context_hint"
    assert micro.consumeHint("s1") is False


def test_restore_puts_content_back(tmp_path, monkeypatch):
    app, _, _ = install(tmp_path)
    messages = _big_conversation()
    seed(app, "s1", messages)
    monkeypatch.setenv("MICROCOMPACT_KEEP_RECENT", "1")

    result = micro.maybeMicrocompact("s1")
    tool_use_id = result["candidates"][0]["tool_use_id"]
    assert micro.restoreToolResult("s1", tool_use_id) is True

    state = access.get_messages("s1")
    assert state[2].content == messages[2].content
    assert state[2].id == messages[2].id
    assert micro.restoreToolResult("s1", "does-not-exist") is False


def test_restore_missing_message_returns_false(tmp_path, monkeypatch):
    app, _, _ = install(tmp_path)
    seed(app, "s1", [HumanMessage(content="问")])
    monkeypatch.setenv("BUG_REPAIR_AGENT_HOME", str(tmp_path / "home"))
    micro.persist("内容", "call_missing", session_id="s1")
    assert micro.restoreToolResult("s1", "call_missing") is False


def test_human_and_ai_untouched(tmp_path, monkeypatch):
    app, _, _ = install(tmp_path)
    messages = _big_conversation()
    seed(app, "s1", messages)
    monkeypatch.setenv("MICROCOMPACT_KEEP_RECENT", "1")

    before = [(m.type, m.id, m.content) for m in messages if m.type in ("human", "ai")]
    micro.maybeMicrocompact("s1")
    after = [
        (m.type, m.id, m.content) for m in access.get_messages("s1") if m.type in ("human", "ai")
    ]
    assert before == after


def test_disabled_returns_none(tmp_path, monkeypatch):
    app, _, _ = install(tmp_path)
    seed(app, "s1", _big_conversation())
    monkeypatch.setenv("COMPACT_MICROCOMPACT", "0")
    assert micro.maybeMicrocompact("s1") is None


def test_threshold_constant():
    assert micro.Cfo == 20000
