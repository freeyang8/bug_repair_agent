"""输出管线：截断、ANSI、解码、哨兵、脱敏。"""
import pytest

from shell_runtime.output import (
    OutputBuffer,
    decodeOutput,
    formatResult,
    stripAnsi,
)


def test_strip_ansi():
    assert stripAnsi("\x1b[31mred\x1b[0m text") == "red text"


def test_decode_utf8_then_gbk():
    assert decodeOutput("中文".encode("utf-8")) == "中文"
    assert decodeOutput("中文".encode("gbk")) == "中文"
    assert decodeOutput(b"\xff\xfe\x00bad") != ""


def test_buffer_keeps_head_and_tail():
    buffer = OutputBuffer(head_chars=10, tail_chars=10)
    buffer.feed("A" * 100)
    assert buffer.total_chars == 100
    assert buffer.head_text == "A" * 10
    assert buffer.tail_text == "A" * 10


def test_format_result_small_output():
    out = OutputBuffer()
    out.feed("hello\n")
    err = OutputBuffer()
    text = formatResult(out, err, exit_code=0, duration_ms=12, max_chars=30_000, head_ratio=0.6)
    assert "Exit code: 0" in text
    assert "12 ms" in text
    assert "hello" in text


def test_format_result_stderr_section():
    out = OutputBuffer()
    out.feed("ok\n")
    err = OutputBuffer()
    err.feed("boom\n")
    text = formatResult(out, err, exit_code=1, duration_ms=5, max_chars=30_000, head_ratio=0.6)
    assert "[stderr]" in text
    assert "boom" in text


def test_format_result_truncates_with_hint():
    out = OutputBuffer()
    out.feed("H" * 5000 + "M" * 5000 + "T" * 5000)
    text = formatResult(out, OutputBuffer(), exit_code=0, duration_ms=1, max_chars=1000, head_ratio=0.6)
    assert "truncated" in text
    assert "TaskOutput" in text
    assert "H" in text and "T" in text


def test_no_truncation_when_under_limit():
    out = OutputBuffer()
    out.feed("short")
    text = formatResult(out, OutputBuffer(), exit_code=0, duration_ms=1, max_chars=1000, head_ratio=0.6)
    assert "truncated" not in text


def test_sentinel_extraction():
    buffer = OutputBuffer()
    buffer.feed("done\n\n__BRA_CWD_abc123__C:/work/dir\n")
    value, remaining = buffer.extractSentinel("__BRA_CWD_abc123__")
    assert value == "C:/work/dir"
    assert "__BRA_CWD" not in remaining
    assert "done" in remaining


def test_sentinel_missing_returns_none():
    buffer = OutputBuffer()
    buffer.feed("no sentinel here")
    assert buffer.extractSentinel("__BRA_CWD_zzz__") == (None, None)


def test_sentinel_survives_truncation():
    """哨兵在输出的最后，即使中间被丢弃也必须能摘出来。"""
    buffer = OutputBuffer(head_chars=64, tail_chars=64)
    buffer.feed("X" * 10_000)
    buffer.feed("\n__BRA_CWD_n1__/tmp/x\n")
    value, _ = buffer.extractSentinel("__BRA_CWD_n1__")
    assert value == "/tmp/x"


def test_redact_masks_secret_values(monkeypatch):
    from agent_logging import redact as redact_module
    from shell_runtime.manager import _redact

    monkeypatch.setenv("DEMO_API_KEY", "supersecret-value-123")
    redact_module.loadSecretValues()
    assert "supersecret-value-123" not in _redact("token=supersecret-value-123")


def test_raw_sink_stops_at_cap(tmp_path):
    from shell_runtime.manager import _RawSink

    sink = _RawSink(tmp_path / "raw.log", 10)
    sink.write("0123456789ABCDEF")
    sink.close()
    assert sink.read_text() == "0123456789"
