"""Telemetry 层：事件目录、success 规则、allowlist、采样、flush、Sink 回环。"""
import json

import pytest

from agent_logging import config, redact, telemetry


class RecordingSink:
    def __init__(self):
        self.events = []
        self.fail = False

    def send(self, events):
        if self.fail:
            raise RuntimeError("sink down")
        self.events.extend(events)


@pytest.fixture()
def sink():
    recorder = RecordingSink()
    telemetry.setTelemetrySink(recorder)
    return recorder


def test_emit_and_flush(sink):
    assert telemetry.emit("model_query_succeeded", {"duration_ms": 5, "session_id": "s1"}) is True
    result = telemetry.flushTelemetry()
    assert result["flushed"] == 1
    event = sink.events[0]
    for key in ("event", "timestamp", "success", "process_run_id", "duration_ms", "session_id"):
        assert key in event
    assert event["success"] is True


def test_failure_events_and_success_conflicts(sink):
    telemetry.emit("tool_exec_failed", {})
    telemetry.emit("turn_succeeded", {"success": False})
    telemetry.flushTelemetry()
    failed, ok = sink.events
    assert failed["success"] is False
    assert ok["success"] is True
    stats = telemetry.getTelemetryStats()
    assert stats["unknown_events"] == 0
    assert stats["success_conflicts"] == 1


def test_allowlist_drops_paths_and_code(sink):
    telemetry.emit("tool_exec_succeeded", {"file_path": "E:/x.py", "code": "print(1)", "tool_name": "tool_ok"})
    telemetry.flushTelemetry()
    event = sink.events[0]
    assert "file_path" not in event
    assert "code" not in event
    assert event["tool_name"] == "tool_ok"
    assert telemetry.getTelemetryStats()["fields_dropped"] == 2


def test_typed_safe_error_has_no_message(sink):
    telemetry.emit("error_logged", redact.toSafeError(ValueError("sk-secret msg")))
    telemetry.flushTelemetry()
    event = sink.events[0]
    assert set(event) <= {"event", "timestamp", "success", "process_run_id", "error_type", "error_module", "error_code"}
    assert "secret" not in json.dumps(event, ensure_ascii=False)


def test_unknown_event_rejected(sink):
    assert telemetry.emit("not_an_event", {}) is False
    assert telemetry.getTelemetryStats()["unknown_events"] == 1
    assert sink.events == []


def test_sampling(monkeypatch, sink):
    monkeypatch.setenv("TELEMETRY_SAMPLE_RATE", "0")
    assert telemetry.emit("turn_succeeded", {"trace_id": "trace-abc"}) is False
    assert telemetry.getTelemetryStats()["sampled_out"] == 1
    monkeypatch.setenv("TELEMETRY_SAMPLE_RATE", "1")
    assert telemetry.emit("turn_succeeded", {"trace_id": "trace-abc"}) is True
    monkeypatch.setenv("TELEMETRY_SAMPLE_RATE", "0.5")
    baseline = telemetry.getTelemetryStats()["sampled_out"]
    outcomes = [telemetry.emit("turn_succeeded", {"trace_id": "trace-same"}) for _ in range(10)]
    assert len(set(outcomes)) == 1
    telemetry.flushTelemetry()
    delta = telemetry.getTelemetryStats()["sampled_out"] - baseline
    assert delta in (0, 10)


def test_sink_failure_is_counted_and_requeued(sink):
    sink.fail = True
    telemetry.emit("turn_succeeded", {})
    result = telemetry.flushTelemetry()
    assert result["flushed"] == 0
    assert telemetry.getTelemetryStats()["sink_failures"] == 1
    assert telemetry.getTelemetryStats()["queued"] == 1
    sink.fail = False
    assert telemetry.flushTelemetry()["flushed"] == 1


def test_error_sink_breaks_loop(sink):
    error_sink = telemetry.TelemetryErrorSink()
    error_sink({"source": "telemetry", "error": {"kind": "message"}, "error_code": "X"})
    telemetry.flushTelemetry()
    assert sink.events == []
    error_sink(
        {
            "source": "tool",
            "error": {"kind": "exception", "type": "ValueError", "module": "builtins"},
            "error_code": "TOOL_ERROR",
            "fields": {"session_id": "s1"},
        }
    )
    telemetry.flushTelemetry()
    assert sink.events[0]["event"] == "error_logged"
    assert sink.events[0]["error_type"] == "ValueError"
    assert sink.events[0]["source"] == "tool"


def test_local_sink_writes_jsonl(tmp_path):
    sink = telemetry.LocalJsonlTelemetrySink(tmp_path / "telemetry")
    telemetry.setTelemetrySink(sink)
    telemetry.emit("process_started", {"model": "deepseek:deepseek-chat"})
    telemetry.flushTelemetry()
    files = list((tmp_path / "telemetry").glob("*.jsonl"))
    assert len(files) == 1
    line = files[0].read_text(encoding="utf-8").splitlines()[0]
    assert json.loads(line)["event"] == "process_started"
    assert config.getProcessRunId()
