"""全量压缩：写回、模板选择、否决、校验、阈值处置。"""
import pytest
from langchain_core.messages import AIMessage, HumanMessage

import agent_logging
from agent_logging import telemetry, transcript
from compaction import access, compact
from compaction.errors import BlockedError, CompactionError
from compaction.prompts import NOTE, VAS_TEXT
from compaction_fakes import (
    SUMMARY_NO_BLOCK,
    SUMMARY_OK,
    RecordingLLM,
    install,
    make_conversation,
    seed,
)
from fakes import FakeChatModel, build_app
from token_management import tracking
from token_management.usage import UsageAnchor


class RecordingSink:
    def __init__(self):
        self.events = []

    def send(self, events):
        self.events.extend(events)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for key in (
        "COMPACT_AUTO",
        "COMPACT_WINDOW_OVERRIDE",
        "COMPACT_KEEP_RECENT_TOKENS",
        "COMPACT_EARLIER_MESSAGES_MODE",
        "COMPACT_MICROCOMPACT",
        "MICROCOMPACT_KEEP_RECENT",
    ):
        monkeypatch.delenv(key, raising=False)
    from compaction import hooks

    hooks.clearPreCompactHooks()
    compact._resetCompactForTests()
    yield
    hooks.clearPreCompactHooks()
    compact._resetCompactForTests()


def _state(app, session):
    return access.get_messages(session)


def _fingerprint(messages):
    return [(m.type, m.id, m.content) for m in messages]


def test_empty_session(tmp_path):
    install(tmp_path)
    with pytest.raises(CompactionError) as exc_info:
        compact.O_s("empty")
    assert exc_info.value.code == "not_enough_messages"
    assert exc_info.value.message == "Not enough messages to compact."


def test_manual_compact_leaves_only_boundary(tmp_path):
    app, llm, persisted = install(tmp_path)
    seed(app, "s1", make_conversation())

    result = compact.O_s("s1")
    messages = _state(app, "s1")

    assert len(messages) == 1
    assert messages[0].type == "system"
    assert messages[0].additional_kwargs["subtype"] == "compact_boundary"
    metadata = messages[0].additional_kwargs["compactMetadata"]
    assert metadata["trigger"] == "manual"
    assert metadata["isAutoCompact"] is False
    assert result["trigger"] == "manual"
    assert result["messagesKept"] == 0
    assert result["boundaryUuid"] == messages[0].id

    assert len(llm.calls) == 1
    assert "tools" not in llm.calls[0]["kwargs"]
    assert persisted["s1"] == messages
    assert "Summary:" in messages[0].content


def test_summary_request_not_in_transcript(tmp_path):
    app, _, _ = install(tmp_path)
    seed(app, "s1", make_conversation())
    compact.O_s("s1")
    entries = transcript.readTranscript("s1")
    assert [e for e in entries if e.get("type") == "assistant"] == []
    assert any(e.get("type") == "compact_boundary" for e in entries)


def test_keep_recent_and_earlier_messages(tmp_path, monkeypatch):
    app, _, _ = install(tmp_path)
    seed(app, "s1", make_conversation())

    monkeypatch.setenv("COMPACT_KEEP_RECENT_TOKENS", "100000")
    monkeypatch.setenv("COMPACT_EARLIER_MESSAGES_MODE", "messages")
    compact.O_s("s1")

    messages = _state(app, "s1")
    assert messages[0].additional_kwargs["subtype"] == "compact_boundary"
    kept = messages[1:]
    assert kept, "保留段不应为空"
    human_kept = [m for m in kept if m.type == "human"]
    assert human_kept, "保留段里必须有用户消息"
    earlier = [m for m in messages if m.type == "human" and str(m.content).startswith(NOTE)]
    assert earlier, "原始消息层应以 NOTE 开头"


def test_precompact_hook_blocks_without_touching_state(tmp_path):
    from compaction import hooks

    app, llm, persisted = install(tmp_path)
    seed(app, "s1", make_conversation())
    before = _fingerprint(_state(app, "s1"))

    hooks.registerPreCompactHook(lambda payload: {"blockedBy": "policy"})
    with pytest.raises(CompactionError) as exc_info:
        compact.O_s("s1")

    assert exc_info.value.code == "precompact_blocked"
    assert exc_info.value.message == "Compaction blocked by PreCompact hook: policy"
    assert _fingerprint(_state(app, "s1")) == before
    assert llm.calls == []
    assert persisted == {}


def test_validation_failure_does_not_write_back(tmp_path, monkeypatch):
    app, _, persisted = install(tmp_path)
    seed(app, "s1", make_conversation())
    before = _fingerprint(_state(app, "s1"))

    def boom(result):
        raise CompactionError("dangling_preserved_graph")

    monkeypatch.setattr(compact, "validatePreservedGraph", boom)
    with pytest.raises(CompactionError) as exc_info:
        compact.O_s("s1")
    assert exc_info.value.code == "dangling_preserved_graph"
    assert _fingerprint(_state(app, "s1")) == before
    assert persisted == {}


def test_recompaction_uses_earlier_summary(tmp_path):
    app, llm, _ = install(tmp_path)
    seed(app, "s1", make_conversation())
    compact.O_s("s1")

    cfg = {"configurable": {"thread_id": "s1"}}
    app.update_state(cfg, {"messages": [HumanMessage(content="第三问")]}, as_node="tools")

    result = compact.O_s("s1")
    prompt = llm.calls[1]["messages"][1].content
    assert "<earlier_summary>" in prompt
    assert "用户叫小明" in prompt  # 上一次摘要被带进新请求
    assert result["compactMetadata"]["isRecompaction"] is True


def test_auto_uses_vas_template(tmp_path):
    app, llm, _ = install(tmp_path)
    seed(app, "s1", make_conversation())
    result = compact.O_s("s1", {"isAutoCompact": True, "trigger": "auto"})
    prompt = llm.calls[0]["messages"][1].content
    assert VAS_TEXT in prompt
    assert result["trigger"] == "auto"
    assert result["compactMetadata"]["isAutoCompact"] is True


def test_manual_uses_l4n_template(tmp_path):
    app, llm, _ = install(tmp_path)
    seed(app, "s1", make_conversation())
    compact.O_s("s1")
    prompt = llm.calls[0]["messages"][1].content
    assert "Summarize the ENTIRE conversation below." in prompt
    assert "<earlier_summary>" not in prompt


def test_hook_custom_instructions_reach_prompt(tmp_path):
    from compaction import hooks

    app, llm, _ = install(tmp_path)
    seed(app, "s1", make_conversation())
    hooks.registerPreCompactHook(lambda payload: {"newCustomInstructions": "保留用户姓名"})
    compact.O_s("s1", {"customInstructions": "原始指令"})
    assert "保留用户姓名" in llm.calls[0]["messages"][1].content
    assert "原始指令" not in llm.calls[0]["messages"][1].content


def test_results_are_recorded_in_cost_ledger(tmp_path):
    import token_management as tm

    app, llm, _ = install(tmp_path)
    seed(app, "s1", make_conversation())
    llm.outcomes = [
        AIMessage(
            content=SUMMARY_OK,
            usage_metadata={"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
            response_metadata={"model_name": "deepseek-flash"},
        )
    ]
    compact.O_s("s1")
    snapshot = tm.ownCostLedger("s1").snapshot()
    assert snapshot["by_kind"]["compact"]["requests"] == 1
    assert snapshot["by_kind"]["compact"]["input_tokens"] == 100


def test_before_turn_levels(tmp_path, monkeypatch):
    monkeypatch.setenv("COMPACT_WINDOW_OVERRIDE", "100000")

    app, llm, _ = install(tmp_path, counter=lambda sid, messages: 80000)
    seed(app, "s1", make_conversation())
    assert compact.beforeTurn("s1")["level"] == "warn"

    app, _, _ = install(tmp_path, counter=lambda sid, messages: 88000)
    seed(app, "s1", make_conversation())
    info = compact.beforeTurn("s1")
    assert info["level"] == "compact"
    assert info["compaction"] is not None
    assert info["compaction"]["trigger"] == "auto"


def test_before_turn_blocked_does_not_call_model(tmp_path, monkeypatch):
    monkeypatch.setenv("COMPACT_WINDOW_OVERRIDE", "100000")
    app, llm, _ = install(tmp_path, counter=lambda sid, messages: 98000)
    seed(app, "s1", make_conversation())

    with pytest.raises(BlockedError) as exc_info:
        compact.beforeTurn("s1")
    assert exc_info.value.code == "context_blocked"
    assert exc_info.value.message == "Context window blocked: 98000 >= 97000"
    assert llm.calls == []


def test_auto_compact_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("COMPACT_WINDOW_OVERRIDE", "100000")
    monkeypatch.setenv("COMPACT_AUTO", "0")
    app, llm, _ = install(tmp_path, counter=lambda sid, messages: 88000)
    seed(app, "s1", make_conversation())
    info = compact.beforeTurn("s1")
    assert info["level"] == "compact"
    assert info["compaction"] is None
    assert llm.calls == []


def test_auto_compact_failure_is_not_fatal(tmp_path, monkeypatch):
    monkeypatch.setenv("COMPACT_WINDOW_OVERRIDE", "100000")
    sink = RecordingSink()
    telemetry.setTelemetrySink(sink)

    llm = RecordingLLM([SUMMARY_NO_BLOCK, SUMMARY_NO_BLOCK])
    app, _, _ = install(tmp_path, summary_llm=llm, counter=lambda sid, messages: 88000)
    seed(app, "s1", make_conversation())

    info = compact.beforeTurn("s1")
    assert info["compaction"] is None
    assert info["level"] == "compact"
    agent_logging.flushTelemetry()
    assert any(event.get("event") == "compact_failed" for event in sink.events)


def test_conversation_continues_after_compaction(tmp_path):
    model = FakeChatModel(mode="done")
    app = build_app(model)
    persisted = {}
    access.configureCompaction(
        agent=app,
        config_for=lambda sid: {"configurable": {"thread_id": sid}},
        llm=RecordingLLM([SUMMARY_OK]),
        persist=lambda sid, messages: persisted.__setitem__(sid, list(messages)),
        model="deepseek-chat",
        counter=lambda sid, messages: 100,
    )
    seed(app, "s1", make_conversation())
    compact.O_s("s1")

    cfg = {"configurable": {"thread_id": "s1"}}
    result = app.invoke({"messages": [("user", "继续")]}, cfg)

    assert result["messages"][0].additional_kwargs["subtype"] == "compact_boundary"
    seen = model.seen[-1]
    assert seen[0].type == "system"  # thought_node 临时拼的 SYSTEM_PROMPT
    assert seen[1].type == "system"
    assert seen[1].additional_kwargs["subtype"] == "compact_boundary"
    assert seen[-1].type == "human"


def test_compaction_clears_token_anchor(tmp_path):
    import token_management as tm

    app, _, _ = install(tmp_path)
    seed(app, "s1", make_conversation())
    tracking._anchors["s1"] = UsageAnchor(message_index=0, input_tokens=500)
    assert tm.getAnchor("s1") is not None

    compact.O_s("s1")
    assert tm.getAnchor("s1") is None


def test_status_shape(tmp_path, monkeypatch):
    monkeypatch.setenv("COMPACT_WINDOW_OVERRIDE", "100000")
    app, _, _ = install(tmp_path, counter=lambda sid, messages: 88000)
    seed(app, "s1", make_conversation())

    status = compact.status("s1")
    assert status["thresholds"]["contextWindow"] == 100000
    assert status["level"] == "compact"
    assert status["tokens"] == 88000
    assert status["lastCompaction"] is None
    assert status["placeholders"] is False
    assert status["hint"] is None
