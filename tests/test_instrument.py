"""执行边界打点：三层落点、关联字段、失败路径（工具异常 / 模型异常 / 递归触顶）。"""
import time

import pytest
from langgraph.errors import GraphRecursionError

import agent_logging
from agent_logging import config, context, instrument, telemetry, transcript
from fakes import FakeChatModel, build_app


class RecordingSink:
    def __init__(self):
        self.events = []

    def send(self, events):
        self.events.extend(events)


@pytest.fixture()
def sink():
    recorder = RecordingSink()
    telemetry.setTelemetrySink(recorder)
    return recorder


def run_turn(model, session_id="s1", trace_id="trace-0001", recursion_limit=None):
    instrument.recordSessionMetadata(session_id, {"model": "deepseek:deepseek-chat"})
    started = time.perf_counter()
    ctx = instrument.startTurn(session_id, trace_id=trace_id)
    cfg = {"configurable": {"thread_id": session_id}, **instrument.buildRunConfig(ctx)}
    if recursion_limit is not None:
        cfg["recursion_limit"] = recursion_limit
    app = build_app(model)
    with context.turnScope(ctx):
        try:
            instrument.recordUserInput(session_id, "hi")
            result = app.invoke({"messages": [("user", "hi")]}, cfg)
            instrument.recordCheckpoint(
                session_id, "session_store", f"sessions/{session_id}.json", len(result["messages"])
            )
        except Exception as exc:
            instrument.recordTurnAborted(
                ctx, exc, duration_ms=int((time.perf_counter() - started) * 1000)
            )
            raise
        instrument.recordTurnEnd(
            ctx,
            duration_ms=int((time.perf_counter() - started) * 1000),
            message_count=len(result["messages"]),
        )
        return result


def types_of(session_id="s1"):
    return [entry["type"] for entry in transcript.readTranscript(session_id)]


def test_normal_turn_transcript_sequence(sink):
    run_turn(FakeChatModel(mode="tools_then_done"))
    entries = transcript.readTranscript("s1")
    assert [entry["type"] for entry in entries] == [
        "session_metadata",
        "turn",
        "user",
        "assistant",
        "tool_result",
        "assistant",
        "checkpoint",
        "turn",
    ]
    assistants = [entry for entry in entries if entry["type"] == "assistant"]
    assert len(assistants[0]["message"]["tool_calls"]) == 1
    assert assistants[1]["message"]["tool_calls"] == []
    tool_result = [entry for entry in entries if entry["type"] == "tool_result"][0]
    assert tool_result["message"]["tool_call_id"] == "call_ok_1"
    assert tool_result["message"]["is_error"] is False
    assert tool_result["message"]["delivered_to_model"] is True
    assert entries[-1]["message"]["event"] == "end"


def test_normal_turn_telemetry(sink):
    run_turn(FakeChatModel(mode="tools_then_done"))
    names = [event["event"] for event in sink.events]
    assert "user_input_accepted" in names
    assert "permission_decided" in names
    assert "model_query_succeeded" in names
    assert "tool_exec_succeeded" in names
    assert names[-1] == "turn_succeeded"
    turn_ids = {event["turn_id"] for event in sink.events if "turn_id" in event}
    assert len(turn_ids) == 1
    tool_event = next(event for event in sink.events if event["event"] == "tool_exec_succeeded")
    assert tool_event["tool_use_id"] == "call_ok_1"
    model_event = next(event for event in sink.events if event["event"] == "model_query_succeeded")
    assert model_event["request_id"]
    assert isinstance(model_event["duration_ms"], int)
    assert model_event["total_tokens"] == 15
    permission = next(event for event in sink.events if event["event"] == "permission_decided")
    assert permission["decision"] == "allow"
    assert permission["reason"] == "no_permission_system"
    assert permission["success"] is True


def test_tool_failure_path(sink):
    with pytest.raises(ValueError):
        run_turn(FakeChatModel(mode="tools_with_bad"))
    entries = transcript.readTranscript("s1")
    assert [entry["type"] for entry in entries] == [
        "session_metadata",
        "turn",
        "user",
        "assistant",
        "tool_result",
        "tool_result",
        "turn",
    ]
    results = [entry for entry in entries if entry["type"] == "tool_result"]
    assert results[1]["message"]["tool_call_id"] == "call_bad_1"
    assert results[1]["message"]["is_error"] is True
    assert results[1]["message"]["delivered_to_model"] is False
    aborted = entries[-1]["message"]
    assert aborted["event"] == "aborted"
    assert aborted["error_code"] == "TOOL_ERROR"
    names = [event["event"] for event in sink.events]
    assert "tool_exec_failed" in names
    assert names[-1] == "turn_failed"
    failed = next(event for event in sink.events if event["event"] == "tool_exec_failed")
    assert failed["success"] is False
    assert failed["tool_use_id"] == "call_bad_1"
    assert agent_logging.getRecentErrors()


def test_model_failure_path(sink):
    with pytest.raises(RuntimeError):
        run_turn(FakeChatModel(mode="raise_on_1st"))
    names = [event["event"] for event in sink.events]
    assert "model_query_failed" in names
    assert names[-1] == "turn_failed"
    failed = next(event for event in sink.events if event["event"] == "model_query_failed")
    assert failed["error_code"] == "MODEL_API_ERROR"
    turn_failed = next(event for event in sink.events if event["event"] == "turn_failed")
    assert turn_failed["error_code"] == "MODEL_API_ERROR"
    sources = {entry["source"] for entry in agent_logging.getRecentErrors()}
    assert sources & {"model", "agent"}


def test_recursion_limit_path(sink):
    with pytest.raises(GraphRecursionError):
        run_turn(FakeChatModel(mode="tools_forever"), recursion_limit=8)
    turn_failed = [event for event in sink.events if event["event"] == "turn_failed"]
    assert turn_failed and turn_failed[-1]["error_code"] == "GRAPH_RECURSION_ERROR"
    entries = transcript.readTranscript("s1")
    assert entries[-1]["message"]["error_code"] == "GRAPH_RECURSION_ERROR"


def test_debug_lines_have_request_id(tmp_path, sink):
    config.applyCliFlags(debug=True)
    run_turn(FakeChatModel(mode="tools_then_done"))
    agent_logging.drainSync()
    writer = agent_logging.getDebugLogWriter()
    lines = writer.backend.path.read_text(encoding="utf-8").splitlines()
    assert all(agent_logging.getDebugLogWriter() is not None for _ in [0])
    from agent_logging import debug_log

    assert all(debug_log.LINE_RE.match(line) for line in lines)
    started = [line for line in lines if "model request started" in line]
    received = [line for line in lines if "model response received" in line]
    assert started and received
    request_id = started[0].split("request_id=")[1].split(" ")[0]
    assert f"request_id={request_id}" in received[0]
    text = "\n".join(lines)
    for needle in ("turn started", "tool call started name=tool_ok", "node started name=thought"):
        assert needle in text
    assert "category=api" in text
    assert "category=tool" in text


def test_debug_off_by_default(tmp_path, sink):
    run_turn(FakeChatModel(mode="tools_then_done"))
    assert not (tmp_path / "home" / "debug").exists()
    assert agent_logging.getDebugLogWriter() is None


def test_compact_boundary(sink):
    instrument.recordCompactBoundary("s1", trigger="manual", pre_tokens=100, post_tokens=10)
    agent_logging.flushTelemetry()
    assert "compact_boundary" in types_of()
    assert [event["event"] for event in sink.events] == ["compact_succeeded"]
    instrument.recordCompactBoundary(
        "s1", trigger="manual", pre_tokens=100, post_tokens=10, error=ValueError("x")
    )
    agent_logging.flushTelemetry()
    assert sink.events[-1]["event"] == "compact_failed"
    assert sink.events[-1]["success"] is False
    assert any(entry["source"] == "agent" for entry in agent_logging.getRecentErrors())


def test_session_events(sink):
    instrument.recordSessionMetadata("s1")
    instrument.recordSessionMetadata("s1")
    instrument.recordSessionEvent("s1", "reset")
    agent_logging.flushTelemetry()
    entries = transcript.readTranscript("s1")
    assert [entry["type"] for entry in entries] == ["session_metadata", "session_event"]
    assert entries[-1]["message"]["event"] == "reset"
    assert [event["event"] for event in sink.events] == ["session_reset"]
