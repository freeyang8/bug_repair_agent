"""Coding Agent 三层日志系统：Transcript / Debug Log / Error Log（+ Telemetry）。

三层职责独立，不共用存储与写入机制：
  - Transcript：模型可见事实的 append-only JSONL，长期保留，会话复现的主干
  - Debug Log：本地调试日志，默认关闭，按需开启，可包含敏感内容（本地已遮罩）
  - Error Log：内存环形缓冲 + Sink，统一收集错误
  - Telemetry：执行边界事件的元数据，allowlist 脱敏后才允许离开进程

规范里的函数名原样保留（camelCase），另外导出 snake_case 别名。
"""
from .config import (
    LEVELS,
    TRANSCRIPT_SCHEMA_VERSION,
    applyCliFlags,
    debugFilter,
    debugLevel,
    getProcessRunId,
    isAnt,
    isDebugMode,
    isHardFail,
    logHome,
    projectsDir,
    sanitizeCwd,
    shouldLog,
    snapshotConfig,
    transcriptPath,
)
from .context import (
    CORRELATION_KEYS,
    LogContext,
    contextFields,
    currentContext,
    newRequestId,
    newTurnContext,
    turnScope,
)
from .redact import (
    TELEMETRY_ALLOWLIST,
    classifyError,
    getRedactionStats,
    redactDeep,
    sanitizeForTelemetry,
    toSafeError,
)
from .transcript import (
    TRANSCRIPT_TYPES,
    appendEntryToCurrentTranscriptNow,
    getTranscriptStats,
    listTouchedSessions,
    readTranscript,
    recordTranscript,
    sealTranscriptAppendsForShutdown,
)
from .debug_log import (
    drainSync,
    getDebugLogStats,
    getDebugLogWriter,
    logForDebugging,
    setSyncExitDrain,
)
from .error_log import (
    ERROR_QUEUE_CAPACITY,
    ERROR_RING_CAPACITY,
    attachErrorLogSink,
    detachErrorLogSink,
    getErrorLogStats,
    getRecentErrors,
    logError,
    setHardFail,
    zLt,
)
from .mcp_log import logMCPDebug, logMCPError
from .telemetry import (
    EVENTS,
    LocalJsonlTelemetrySink,
    NullTelemetrySink,
    TelemetryErrorSink,
    emit,
    flushTelemetry,
    getTelemetryStats,
    isSampled,
    setTelemetrySink,
    telemetrySampleRate,
)
from .instrument import (
    BoundaryCallbackHandler,
    buildRunConfig,
    getInstrumentStats,
    recordCheckpoint,
    recordCompactBoundary,
    recordSessionEvent,
    recordSessionMetadata,
    recordTurnAborted,
    recordTurnEnd,
    recordUserInput,
    startTurn,
)
from .langfuse import chatTrace, isEnabled as isLangfuseEnabled, shutdown as shutdownLangfuse
from .shutdown import shutdownFlush, startup

# snake_case 别名（规范名保持不变）
record_transcript = recordTranscript
append_entry_to_current_transcript_now = appendEntryToCurrentTranscriptNow
seal_transcript_appends_for_shutdown = sealTranscriptAppendsForShutdown
log_for_debugging = logForDebugging
is_ant = isAnt
is_debug_mode = isDebugMode
drain_sync = drainSync
log_error = logError
attach_error_log_sink = attachErrorLogSink
log_mcp_error = logMCPError
log_mcp_debug = logMCPDebug
flush_telemetry = flushTelemetry

__all__ = [
    # config
    "LEVELS",
    "TRANSCRIPT_SCHEMA_VERSION",
    "applyCliFlags",
    "debugFilter",
    "debugLevel",
    "getProcessRunId",
    "isAnt",
    "isDebugMode",
    "isHardFail",
    "logHome",
    "projectsDir",
    "sanitizeCwd",
    "shouldLog",
    "snapshotConfig",
    "transcriptPath",
    # context
    "CORRELATION_KEYS",
    "LogContext",
    "contextFields",
    "currentContext",
    "newRequestId",
    "newTurnContext",
    "turnScope",
    # redact
    "TELEMETRY_ALLOWLIST",
    "classifyError",
    "getRedactionStats",
    "redactDeep",
    "sanitizeForTelemetry",
    "toSafeError",
    # transcript
    "TRANSCRIPT_TYPES",
    "appendEntryToCurrentTranscriptNow",
    "getTranscriptStats",
    "listTouchedSessions",
    "readTranscript",
    "recordTranscript",
    "sealTranscriptAppendsForShutdown",
    # debug log
    "drainSync",
    "getDebugLogStats",
    "getDebugLogWriter",
    "logForDebugging",
    "setSyncExitDrain",
    # error log
    "ERROR_QUEUE_CAPACITY",
    "ERROR_RING_CAPACITY",
    "attachErrorLogSink",
    "detachErrorLogSink",
    "getErrorLogStats",
    "getRecentErrors",
    "logError",
    "setHardFail",
    "zLt",
    # mcp
    "logMCPDebug",
    "logMCPError",
    # telemetry
    "EVENTS",
    "LocalJsonlTelemetrySink",
    "NullTelemetrySink",
    "TelemetryErrorSink",
    "emit",
    "flushTelemetry",
    "getTelemetryStats",
    "isSampled",
    "setTelemetrySink",
    "telemetrySampleRate",
    # instrument
    "BoundaryCallbackHandler",
    "buildRunConfig",
    "getInstrumentStats",
    "recordCheckpoint",
    "recordCompactBoundary",
    "recordSessionEvent",
    "recordSessionMetadata",
    "recordTurnAborted",
    "recordTurnEnd",
    "recordUserInput",
    "startTurn",
    # Langfuse 聊天 trace
    "chatTrace",
    "isLangfuseEnabled",
    "shutdownLangfuse",
    # shutdown
    "shutdownFlush",
    "startup",
    # aliases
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
    # tests
    "resetForTests",
]


def resetForTests() -> None:
    """把所有层的单例/计数器复位（仅测试用）。幂等、不抛异常。"""
    for reset in (
        _resetDebugLog,
        _resetTranscript,
        _resetErrorLog,
        _resetTelemetry,
        _resetInstrument,
        _resetShutdown,
        _resetContext,
        _resetConfig,
    ):
        try:
            reset()
        except Exception:
            pass


def _resetDebugLog() -> None:
    from .debug_log import _resetDebugLogForTests

    _resetDebugLogForTests()


def _resetTranscript() -> None:
    from .transcript import _resetTranscriptForTests

    _resetTranscriptForTests()


def _resetErrorLog() -> None:
    from .error_log import _resetErrorLogForTests

    _resetErrorLogForTests()


def _resetTelemetry() -> None:
    from .telemetry import _resetTelemetryForTests

    _resetTelemetryForTests()


def _resetInstrument() -> None:
    from .instrument import _resetInstrumentForTests

    _resetInstrumentForTests()


def _resetShutdown() -> None:
    from .shutdown import _resetShutdownForTests

    _resetShutdownForTests()


def _resetContext() -> None:
    from .context import _resetContextForTests

    _resetContextForTests()


def _resetConfig() -> None:
    from .config import _resetConfigForTests

    _resetConfigForTests()
