"""Error Log 层：环形缓冲、挂载前排队与回放、Sink 故障、上报闸门、hard-fail。"""
import pytest

from agent_logging import error_log


def test_ring_capacity_keeps_latest_100():
    for index in range(150):
        error_log.logError(f"e{index}")
    assert len(error_log.zLt) == 100
    recent = error_log.getRecentErrors()
    assert recent[0]["error"]["message"] == "e50"
    assert recent[-1]["error"]["message"] == "e149"


def test_pre_attach_queue_overflow_and_replay():
    received = []
    for index in range(1500):
        error_log.logError(f"e{index}")
    stats = error_log.getErrorLogStats()
    assert stats["queued"] == 1000
    assert stats["dropped_overflow"] == 500
    replayed = error_log.attachErrorLogSink(lambda entry: received.append(entry))
    assert replayed == 1000
    assert received[0]["error"]["message"] == "e500"
    assert received[-1]["error"]["message"] == "e1499"
    error_log.logError("live")
    assert received[-1]["error"]["message"] == "live"
    assert error_log.getErrorLogStats()["delivered"] == 1001


def test_sink_failure_counted():
    def boom(entry):
        raise RuntimeError("sink down")

    error_log.attachErrorLogSink(boom)
    error_log.logError("x")
    stats = error_log.getErrorLogStats()
    assert stats["sink_failures"] == 1
    assert stats["delivered"] == 0


def test_reporting_gate(monkeypatch):
    received = []
    monkeypatch.setenv("DISABLE_ERROR_REPORTING", "1")
    error_log.attachErrorLogSink(lambda entry: received.append(entry))
    error_log.logError("gated")
    stats = error_log.getErrorLogStats()
    assert received == []
    assert stats["gated"] == 1
    assert len(error_log.zLt) == 1


def test_normalize_and_redact():
    entry = error_log.logError(ValueError("token sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ"))
    assert entry["error"]["kind"] == "exception"
    assert entry["error"]["type"] == "ValueError"
    assert entry["error"]["stack"]
    assert "sk-ABCDEFGHIJ" not in entry["error"]["message"]
    assert error_log.logError("plain")["error"]["kind"] == "message"


def test_hard_fail_raises():
    error_log.setHardFail(True)
    try:
        with pytest.raises(ValueError):
            error_log.logError(ValueError("boom"))
    finally:
        error_log.setHardFail(False)


def test_fields_and_source():
    entry = error_log.logError("x", source="tool", tool_use_id="t1")
    assert entry["fields"]["tool_use_id"] == "t1"
    assert entry["source"] == "tool"
    assert entry["error_code"] == "TOOL_ERROR"
    assert entry["process_run_id"]
