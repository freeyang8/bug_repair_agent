"""收口检查：导出面完整、常量对、两个"不许改"的文件确实没改。"""
import inspect
from pathlib import Path

import agent_logging

ROOT = Path(__file__).resolve().parent.parent

SPEC_NAMES = [
    "recordTranscript",
    "appendEntryToCurrentTranscriptNow",
    "sealTranscriptAppendsForShutdown",
    "logForDebugging",
    "isAnt",
    "isDebugMode",
    "shouldLog",
    "drainSync",
    "logError",
    "zLt",
    "attachErrorLogSink",
    "logMCPError",
    "logMCPDebug",
    "flushTelemetry",
]

ALIASES = [
    "record_transcript",
    "append_entry_to_current_transcript_now",
    "seal_transcript_appends_for_shutdown",
    "log_for_debugging",
    "is_ant",
    "is_debug_mode",
    "drain_sync",
    "log_error",
    "attach_error_log_sink",
    "log_mcp_error",
    "log_mcp_debug",
    "flush_telemetry",
]

BOUNDARIES = [
    "startTurn",
    "recordUserInput",
    "recordCheckpoint",
    "recordTurnEnd",
    "recordTurnAborted",
    "recordSessionEvent",
    "recordSessionMetadata",
    "recordCompactBoundary",
    "BoundaryCallbackHandler",
    "buildRunConfig",
]


def test_spec_names_exported():
    for name in SPEC_NAMES + ALIASES + BOUNDARIES + ["classifyError", "EVENTS", "CORRELATION_KEYS"]:
        assert hasattr(agent_logging, name), name


def test_signature_of_log_for_debugging():
    params = list(inspect.signature(agent_logging.logForDebugging).parameters)
    assert params[:2] == ["msg", "options"]
    assert "fields" in inspect.signature(agent_logging.logForDebugging).parameters


def test_constants():
    assert agent_logging.ERROR_RING_CAPACITY == 100
    assert agent_logging.ERROR_QUEUE_CAPACITY == 1000
    assert agent_logging.zLt.maxlen == 100
    assert agent_logging.CORRELATION_KEYS[0] == "session_id"
    assert "turn_failed" in agent_logging.EVENTS
    assert "tool_exec_failed" in agent_logging.EVENTS


def test_agent_loop_stays_thin():
    """agent_loop 只做装配：图节点实现单点在 agent_graph.py，且都不碰 agent_logging。"""
    source = (ROOT / "agent_loop.py").read_text(encoding="utf-8")
    assert "app = build_agent_graph(" in source
    assert "agent_logging" not in source

    graph = (ROOT / "agent_graph.py").read_text(encoding="utf-8")
    assert "def thought_node(state: AgentState) -> dict:" in graph
    assert "builder.compile(checkpointer=checkpointer or InMemorySaver())" in graph
    assert "agent_logging" not in graph


def test_session_store_untouched():
    source = (ROOT / "session_store.py").read_text(encoding="utf-8")
    assert "write_text(" in source
    assert "agent_logging" not in source
