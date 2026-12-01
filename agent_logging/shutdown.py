"""退出刷盘与进程启动钩子。

shutdownFlush 顺序（决策 D9）：
  1. 给本进程触达过的会话各写一条 session_event: sealed，然后封口 Transcript
  2. flushTelemetry（把已有事件落盘，期间产生的 debug 行进队列）
  3. drainSync（最后排空 debug 队列，前两步产生的行才不会丢）
  4. 记录 shutdown_flush_succeeded 并再 flush 一次 telemetry
"""
import atexit
import sys
import threading
import time

from . import config, instrument, telemetry, transcript
from .debug_log import drainSync, logForDebugging
from .error_log import attachErrorLogSink, logError
from .telemetry import TelemetryErrorSink, emit, flushTelemetry

_lock = threading.RLock()
_STARTED = False
_DONE = False
_RESULT: dict = {}


def startup(model: str | None = None) -> None:
    """进程启动时调用一次：挂默认 Sink、记录启动信息。幂等。"""
    global _STARTED
    with _lock:
        if _STARTED:
            return
        _STARTED = True
    try:
        telemetry.getTelemetrySink()
    except Exception:
        pass
    try:
        attachErrorLogSink(TelemetryErrorSink())
    except Exception:
        pass
    logForDebugging(
        f"agentlog startup process_run_id={config.getProcessRunId()} "
        f"debug_mode={config.isDebugMode()} level={config.debugLevel()} hard_fail={config.isHardFail()}",
        {"level": "info", "category": "session"},
    )
    emit("process_started", {"model": model})


def shutdownFlush() -> dict:
    """把三层日志尽可能完整落盘。幂等。"""
    global _DONE, _RESULT
    with _lock:
        if _DONE:
            return dict(_RESULT)
        _DONE = True
    started = time.perf_counter()
    announce = _STARTED
    result: dict = {}
    try:
        for session_id in transcript.listTouchedSessions():
            try:
                instrument.recordSessionEvent(session_id, "sealed")
            except Exception:
                pass
        seal = transcript.sealTranscriptAppendsForShutdown()
        result["seal"] = seal
        if announce:
            result["telemetry"] = telemetry.flushTelemetry()
        else:
            # 没走过 startup 的进程（脚本、单测）没有 telemetry 会话，不要写任何遥测文件
            result["telemetry"] = {"flushed": 0, "dropped_overflow": 0, "sink_failures": 0}
        result["debug"] = drainSync()
        summary = {
            "sealed_sessions": seal.get("sealed_sessions", 0),
            "rejected_after_seal": seal.get("rejected_after_seal", 0),
            "debug_written": result["debug"].get("written", 0),
            "debug_dropped": result["debug"].get("dropped_backpressure", 0),
            "debug_rotations": result["debug"].get("rotations", 0),
            "telemetry_flushed": result["telemetry"].get("flushed", 0),
        }
        duration_ms = int((time.perf_counter() - started) * 1000)
        result["summary"] = summary
        result["duration_ms"] = duration_ms
        if announce:
            emit(
                "shutdown_flush_succeeded",
                {
                    "duration_ms": duration_ms,
                    "dropped": summary["debug_dropped"],
                    "rotations": summary["debug_rotations"],
                    "message_count": summary["telemetry_flushed"],
                },
            )
            telemetry.flushTelemetry()
            _print_summary(summary, duration_ms)
    except Exception as exc:
        try:
            logError(exc, source="shutdown")
        except Exception:
            pass
        try:
            emit("shutdown_flush_failed", {"success": False})
        except Exception:
            pass
        try:
            telemetry.flushTelemetry()
        except Exception:
            pass
        result["error"] = str(exc)
        if announce:
            _print_summary({}, 0)
        if config.isHardFail():
            raise
    _RESULT = result
    return dict(result)


def _print_summary(summary: dict, duration_ms: int) -> None:
    line = (
        f"debug written={summary.get('debug_written', 0)} "
        f"dropped={summary.get('debug_dropped', 0)} "
        f"rotations={summary.get('debug_rotations', 0)} | "
        f"telemetry flushed={summary.get('telemetry_flushed', 0)} | "
        f"transcript sealed={summary.get('sealed_sessions', 0)} "
        f"rejected={summary.get('rejected_after_seal', 0)} | "
        f"duration_ms={duration_ms}"
    )
    try:
        print(f"[agentlog] shutdown: {line}", file=sys.stderr, flush=True)
    except Exception:
        pass


def _resetShutdownForTests() -> None:
    global _STARTED, _DONE, _RESULT
    with _lock:
        _STARTED = False
        _DONE = False
        _RESULT = {}


atexit.register(shutdownFlush)
