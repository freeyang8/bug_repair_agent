"""MCP 独立日志入口。"""
import agent_logging
from agent_logging import config, error_log, mcp_log


def test_log_mcp_error_goes_to_ring_with_mcp_source():
    mcp_log.logMCPError("fs", RuntimeError("x"))
    entry = error_log.getRecentErrors()[-1]
    assert entry["source"] == "mcp:fs"
    assert entry["error"]["type"] == "RuntimeError"


def test_log_mcp_debug_uses_mcp_category():
    config.applyCliFlags(debug=True)
    assert mcp_log.logMCPDebug("fs", "connected", session_id="s") is True
    agent_logging.drainSync()
    writer = agent_logging.getDebugLogWriter()
    text = writer.backend.path.read_text(encoding="utf-8")
    assert "[mcp:fs] connected" in text
    assert "category=mcp" in text


def test_entries_are_exported():
    assert callable(agent_logging.logMCPError)
    assert callable(agent_logging.logMCPDebug)
