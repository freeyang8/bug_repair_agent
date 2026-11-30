"""退出刷盘：顺序、幂等、封口、atexit 兜底。"""
import json
import os
import subprocess
import sys
from pathlib import Path

import agent_logging
from agent_logging import config

ROOT = Path(__file__).resolve().parent.parent


def test_shutdown_flush_writes_everything(tmp_path):
    config.applyCliFlags(debug=True)
    agent_logging.startup()
    for index in range(5):
        assert agent_logging.logForDebugging(f"m{index}") is True
    result = agent_logging.shutdownFlush()
    writer = agent_logging.getDebugLogWriter()
    lines = Path(writer.backend.path).read_text(encoding="utf-8").splitlines()
    assert len([line for line in lines if "[DEBUG] m" in line]) == 5
    assert result["summary"]["debug_written"] >= 5
    telemetry_files = sorted((tmp_path / "home" / "telemetry").glob("*.jsonl"))
    assert telemetry_files
    events = [
        json.loads(line)
        for line in telemetry_files[0].read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert events[-1]["event"] == "shutdown_flush_succeeded"


def test_shutdown_flush_is_idempotent():
    config.applyCliFlags(debug=True)
    agent_logging.startup()
    agent_logging.logForDebugging("once")
    result = agent_logging.shutdownFlush()
    writer = agent_logging.getDebugLogWriter()
    size = Path(writer.backend.path).stat().st_size
    again = agent_logging.shutdownFlush()
    assert again == result
    assert Path(writer.backend.path).stat().st_size == size


def test_transcript_sealed_after_shutdown():
    agent_logging.startup()
    agent_logging.recordSessionMetadata("s1")
    agent_logging.shutdownFlush()
    assert agent_logging.recordTranscript("s1", {"type": "user", "message": {}}) is None
    assert agent_logging.getTranscriptStats()["rejected_after_seal"] == 1


def test_atexit_flushes_in_subprocess(tmp_path):
    home = tmp_path / "sub"
    env = {
        **os.environ,
        "BUG_REPAIR_AGENT_HOME": str(home),
        "DEBUG": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    env.pop("PYTEST_CURRENT_TEST", None)
    code = "import agent_logging; agent_logging.logForDebugging('x')"
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    files = list((home / "debug").glob("*.txt"))
    assert files
    assert "[DEBUG] x" in files[0].read_text(encoding="utf-8")
