"""Debug Log 层：默认关闭、单行格式、批量、背压、轮转、latest、drainSync、storageV5。"""
import json
import os
import threading
import time
from pathlib import Path

from agent_logging import config, context, debug_log


class BlockingBackend(debug_log.FileDebugLogBackend):
    """write 阻塞在 gate 上，用来制造积压。"""

    def __init__(self, path):
        super().__init__(path)
        self.gate = threading.Event()
        self.entered = threading.Event()

    def write(self, records):
        self.entered.set()
        self.gate.wait(timeout=5)
        super().write(records)


def make_writer(path, **overrides):
    params = dict(
        flush_interval_ms=50,
        max_buffer_size=10,
        max_file_bytes=4096,
        backlog_bytes_limit=600,
        lag_limit_ms=100,
    )
    params.update(overrides)
    backend = params.pop("backend", None) or debug_log.FileDebugLogBackend(path)
    writer = debug_log.DebugLogWriter(backend=backend, **params)
    debug_log._setWriterForTests(writer)
    return writer, backend


def read_lines(path):
    if not Path(path).exists():
        return []
    return Path(path).read_text(encoding="utf-8").splitlines()


def assert_invariant():
    stats = debug_log.getDebugLogStats()
    assert (
        stats["written"]
        + stats["dropped_backpressure_total"]
        + stats["dropped_after_drain"]
        + stats["dropped_filtered"]
        == stats["produced"]
    ), stats


def test_default_off(tmp_path):
    assert debug_log.logForDebugging("x") is False
    assert debug_log.getDebugLogWriter() is None
    assert not (tmp_path / "home" / "debug").exists()
    assert debug_log.drainSync()["written"] == 0


def test_writes_single_formatted_line(tmp_path):
    config.applyCliFlags(debug=True)
    assert debug_log.logForDebugging("hello") is True
    debug_log.drainSync()
    writer = debug_log.getDebugLogWriter()
    lines = read_lines(writer.backend.path)
    assert len(lines) == 1
    assert debug_log.LINE_RE.match(lines[0])
    assert "[DEBUG] hello" in lines[0]
    assert_invariant()


def test_multiline_normalized(tmp_path):
    config.applyCliFlags(debug=True)
    path = tmp_path / "dbg" / "m.txt"
    make_writer(path, flush_interval_ms=10)
    assert debug_log.logForDebugging("a\r\nb\tc\n\n") is True
    debug_log.drainSync()
    lines = read_lines(path)
    assert len(lines) == 1
    assert "a\\nb\\tc" in lines[0]


def test_level_drop_and_env_override(tmp_path, monkeypatch):
    config.applyCliFlags(debug=True)
    path = tmp_path / "dbg" / "l.txt"
    make_writer(path)
    assert debug_log.logForDebugging("v", {"level": "verbose"}) is False
    assert debug_log.getDebugLogStats()["dropped_level"] == 1
    monkeypatch.setenv("CLAUDE_CODE_DEBUG_LOG_LEVEL", "VERBOSE")
    assert debug_log.logForDebugging("v2", {"level": "verbose"}) is True
    debug_log.drainSync()
    assert "v2" in "\n".join(read_lines(path))


def test_category_filter(tmp_path):
    config.applyCliFlags(debug="tool")
    path = tmp_path / "dbg" / "f.txt"
    make_writer(path)
    assert debug_log.logForDebugging("x", {"category": "api"}) is False
    assert debug_log.logForDebugging("no-category") is False
    assert debug_log.logForDebugging("x", {"category": "tool"}) is True
    debug_log.drainSync()
    assert debug_log.getDebugLogStats()["dropped_filtered"] == 2


def test_correlation_fields_in_line(tmp_path):
    config.applyCliFlags(debug=True)
    path = tmp_path / "dbg" / "c.txt"
    make_writer(path)
    with context.turnScope(context.LogContext("s1", "t1", "x1")):
        debug_log.logForDebugging("m", duration_ms=3, request_id=None)
        debug_log.logForDebugging("m2", {"category": "api"}, duration_ms=4)
    debug_log.drainSync()
    lines = read_lines(path)
    assert lines[0].endswith(" session_id=s1 turn_id=t1 trace_id=x1 duration_ms=3")
    assert lines[1].endswith(" session_id=s1 turn_id=t1 trace_id=x1 duration_ms=4 category=api")


def test_secret_masked(tmp_path):
    config.applyCliFlags(debug=True)
    path = tmp_path / "dbg" / "r.txt"
    make_writer(path)
    debug_log.logForDebugging("token=sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    debug_log.drainSync()
    text = "\n".join(read_lines(path))
    assert "sk-ABCDEFGHIJ" not in text
    assert "sk-***" in text


def test_batch_flush_on_interval(tmp_path):
    config.applyCliFlags(debug=True)
    path = tmp_path / "dbg" / "b.txt"
    make_writer(path, flush_interval_ms=200, max_buffer_size=100)
    for index in range(3):
        assert debug_log.logForDebugging(f"m{index}") is True
    time.sleep(0.05)
    assert read_lines(path) == []
    time.sleep(0.35)
    assert len(read_lines(path)) == 3


def test_batch_flush_on_size(tmp_path):
    config.applyCliFlags(debug=True)
    path = tmp_path / "dbg" / "b2.txt"
    make_writer(path, flush_interval_ms=10 ** 9, max_buffer_size=3)
    for index in range(3):
        debug_log.logForDebugging(f"m{index}")
    deadline = time.time() + 2
    while time.time() < deadline and len(read_lines(path)) < 3:
        time.sleep(0.02)
    assert len(read_lines(path)) == 3


def test_backpressure_bytes(tmp_path):
    config.applyCliFlags(debug=True)
    path = tmp_path / "dbg" / "bp.txt"
    backend = BlockingBackend(path)
    make_writer(path, backend=backend, flush_interval_ms=1, max_buffer_size=100, backlog_bytes_limit=200)
    accepted = 0
    for index in range(40):
        if debug_log.logForDebugging(f"payload-{index:02d}-" + "x" * 40):
            accepted += 1
    stats = debug_log.getDebugLogStats()
    assert accepted > 0
    assert stats["dropped_backpressure_total"] > 0
    backend.gate.set()
    debug_log.drainSync()
    text = read_lines(path)
    markers = [line for line in text if "debug messages not logged:" in line]
    assert markers
    dropped = int(markers[-1].rsplit(":", 1)[1])
    assert dropped == stats["dropped_backpressure_total"]
    assert_invariant()


def test_backpressure_lag(tmp_path):
    config.applyCliFlags(debug=True)
    path = tmp_path / "dbg" / "lag.txt"
    backend = BlockingBackend(path)
    make_writer(path, backend=backend, flush_interval_ms=1, lag_limit_ms=50, backlog_bytes_limit=10 ** 9)
    assert debug_log.logForDebugging("first") is True
    assert backend.entered.wait(2)
    assert debug_log.logForDebugging("queued") is True
    time.sleep(0.15)
    assert debug_log.logForDebugging("late") is False
    backend.gate.set()
    debug_log.drainSync()


def test_rotation(tmp_path):
    config.applyCliFlags(debug=True)
    path = tmp_path / "dbg" / "rot.txt"
    make_writer(path, max_file_bytes=4096, max_buffer_size=10, flush_interval_ms=1, backlog_bytes_limit=10 ** 7)
    for index in range(300):
        debug_log.logForDebugging(f"rotation-payload-{index:04d}-" + "x" * 40)
    debug_log.drainSync()
    assert debug_log.getDebugLogStats()["rotations"] >= 1
    rotated = path.with_name(f"{path.stem}.1{path.suffix}")
    assert rotated.exists()
    for candidate in (path, rotated):
        for line in read_lines(candidate):
            assert debug_log.LINE_RE.match(line), line
    assert any("rotated debug log:" in line for line in read_lines(path))


def test_latest_pointer(tmp_path):
    config.applyCliFlags(debug=True)
    path = tmp_path / "dbg" / "lat.txt"
    make_writer(path, flush_interval_ms=10)
    debug_log.logForDebugging("x")
    debug_log.drainSync()
    latest = config.debugLogsDir() / "latest"
    assert latest.exists() or latest.is_symlink()
    if latest.is_symlink():
        assert Path(os.readlink(latest)).name == path.name
    else:
        assert latest.read_text(encoding="utf-8") == path.name


def test_sync_exit_drain_false(tmp_path):
    config.applyCliFlags(debug=True)
    path = tmp_path / "dbg" / "drain.txt"
    make_writer(path, sync_exit_drain=False, flush_interval_ms=10 ** 9, max_buffer_size=100)
    for index in range(5):
        assert debug_log.logForDebugging(f"m{index}") is True
    debug_log.drainSync()
    lines = read_lines(path)
    assert all("m0" not in line for line in lines)
    assert any("debug messages discarded on exit: 5" in line for line in lines)
    assert debug_log.getDebugLogStats()["dropped_after_drain"] == 5


def test_log_after_drain_counted(tmp_path):
    config.applyCliFlags(debug=True)
    path = tmp_path / "dbg" / "late.txt"
    make_writer(path, flush_interval_ms=10)
    debug_log.logForDebugging("x")
    debug_log.drainSync()
    assert debug_log.logForDebugging("late") is False
    assert debug_log.getDebugLogStats()["dropped_after_drain"] == 1


def test_storage_v5_backend(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_DEBUG_LOG_BACKEND", "storageV5")
    config.applyCliFlags(debug=True)
    assert debug_log.logForDebugging("v5") is True
    debug_log.drainSync()
    run_id = config.getProcessRunId()
    path = config.debugLogsDir() / f"{run_id}.debug.jsonl"
    assert path.exists()
    envelope = json.loads(read_lines(path)[0])
    assert envelope["namespace"] == "log"
    assert envelope["channel"] == "debug"
    assert envelope["sessionId"] == run_id
    assert envelope["message"] == "v5"
