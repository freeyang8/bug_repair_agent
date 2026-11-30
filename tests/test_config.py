"""config 层：路径、环境变量、CLI 开关、日志级别。"""
import os

import pytest

import agent_logging
from agent_logging import config


def test_sanitize_cwd():
    assert config.sanitizeCwd(r"E:\Download\temp\bug_repair_agent") == "E--Download-temp-bug-repair-agent"
    assert config.sanitizeCwd("/home/u/my.proj") == "-home-u-my-proj"


def test_defaults_all_off(tmp_path):
    assert config.isDebugMode() is False
    assert config.shouldLog("debug") is False
    assert config.shouldReportErrors() is True
    assert config.debugBackendName() == "file"
    assert config.debugLevel() == "debug"
    assert str(config.logHome()) == str(tmp_path / "home")


@pytest.mark.parametrize(
    "setup",
    [
        lambda: config.applyCliFlags(debug=True),
        lambda: config.applyCliFlags(debug_to_stderr=True),
        lambda: os.environ.__setitem__("DEBUG", "1"),
        lambda: os.environ.__setitem__("DEBUG_SDK", "1"),
        lambda: os.environ.__setitem__("USER_TYPE", "ant"),
        lambda: os.environ.__setitem__("DEBUG", "api"),
    ],
)
def test_debug_mode_switches(setup, monkeypatch):
    setup()
    assert config.isDebugMode() is True
    assert config.shouldLog("debug") is True


def test_debug_filter():
    config.applyCliFlags(debug="tool")
    assert config.debugFilter() == "tool"
    config._resetConfigForTests()
    os.environ["DEBUG"] = "api"
    assert config.debugFilter() == "api"
    os.environ["DEBUG"] = "1"
    assert config.debugFilter() is None


def test_levels(monkeypatch):
    config.applyCliFlags(debug=True)
    assert config.shouldLog("verbose") is False
    assert config.shouldLog("info") is True
    monkeypatch.setenv("CLAUDE_CODE_DEBUG_LOG_LEVEL", "ERROR")
    assert config.shouldLog("warn") is False
    assert config.shouldLog("error") is True
    monkeypatch.setenv("CLAUDE_CODE_DEBUG_LOG_LEVEL", "nonsense")
    assert config.debugLevel() == "debug"


def test_report_gate(monkeypatch):
    assert config.shouldReportErrors() is True
    assert config.isThirdPartyCloud("bedrock:claude-x") is True
    assert config.isThirdPartyCloud("deepseek:deepseek-chat") is False
    assert config.isThirdPartyCloud("aws:whatever") is True
    monkeypatch.setenv("DISABLE_ERROR_REPORTING", "1")
    assert config.shouldReportErrors() is False
    monkeypatch.delenv("DISABLE_ERROR_REPORTING")
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
    assert config.shouldReportErrors() is False
    monkeypatch.delenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC")
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    assert config.shouldReportErrors() is False


def test_transcript_path_is_sandboxed():
    projects = config.projectsDir()
    for sid in ("a/b", "../x", "..", "s1"):
        path = config.transcriptPath(sid)
        assert str(path).startswith(str(projects))
        assert path.suffix == ".jsonl"
    assert config.transcriptPath("s1").name == "s1.jsonl"
    assert config.transcriptPath("s1") == config.transcriptPath("s1")


def test_snapshot_and_reset():
    config.applyCliFlags(debug=True, hard_fail=True)
    snapshot = agent_logging.snapshotConfig()
    assert snapshot["debug_mode"] is True
    assert snapshot["hard_fail"] is True
    agent_logging.resetForTests()
    assert agent_logging.isDebugMode() is False
    assert agent_logging.isHardFail() is False
