"""Telemetry 层：远端聚合的本地替身。

要点（见执行计划任务 8）：
  - 事件名封闭在 EVENTS 里；失败事件独立命名并以 success=false 标记
  - 只上报 allowlist 内的元数据：没有消息内容、文件路径、代码、堆栈
  - 采样按 trace_id 稳定决策；远端传输层留作接口，本期只落本地 JSONL，不联网
  - flushTelemetry 在 turn 结束 / 退出 / 队满 100 条时调用
"""
import hashlib
import json
import os
import threading
from pathlib import Path
from typing import Protocol

from . import config, context, redact
from .debug_log import logForDebugging

EVENTS: tuple[str, ...] = (
    "user_input_accepted",
    "user_input_rejected",
    "model_query_succeeded",
    "model_query_failed",
    "tool_exec_succeeded",
    "tool_exec_failed",
    "permission_decided",
    "permission_decide_failed",
    "compact_succeeded",
    "compact_failed",
    "session_started",
    "session_restored",
    "session_reset",
    "session_restore_failed",
    "turn_succeeded",
    "turn_failed",
    "error_logged",
    "process_started",
    "shutdown_flush_succeeded",
    "shutdown_flush_failed",
    "tengu_time_based_microcompact",
)
_EVENT_SET = frozenset(EVENTS)

QUEUE_LIMIT = 10000
AUTO_FLUSH = 100

_lock = threading.RLock()
_queue: list[dict] = []
_sink = None
_STATS = {
    "emitted": 0,
    "sampled_out": 0,
    "flushed": 0,
    "dropped_overflow": 0,
    "sink_failures": 0,
    "fields_dropped": 0,
    "unknown_events": 0,
    "success_conflicts": 0,
}


class TelemetrySink(Protocol):
    def send(self, events: list[dict]) -> None: ...


class LocalJsonlTelemetrySink:
    """本地 sink：按 UTC 日期追加 JSONL。远端上报只需要换掉这个实现。"""

    def __init__(self, directory):
        self.dir = Path(directory)

    def send(self, events: list[dict]) -> None:
        if not events:
            return
        self.dir.mkdir(parents=True, exist_ok=True)
        day = config.nowIso()[:10]
        path = self.dir / f"{day}.jsonl"
        with open(path, "a", encoding="utf-8", newline="\n") as handle:
            for event in events:
                handle.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")
            handle.flush()


class NullTelemetrySink:
    def send(self, events: list[dict]) -> None:
        return


class TelemetryErrorSink:
    """Error Log 的默认 Sink：把错误类型/错误码转成一个 telemetry 事件。"""

    def __call__(self, entry: dict) -> None:
        try:
            if entry.get("source") == "telemetry":  # 断开回环
                return
            error = entry.get("error") or {}
            payload = {
                "source": entry.get("source") or "",
                "error_type": error.get("type") or error.get("kind") or "",
                "error_module": error.get("module") or "",
            }
            for key, value in (entry.get("fields") or {}).items():
                payload.setdefault(key, value)
            emit("error_logged", payload)
        except Exception:
            pass


def setTelemetrySink(sink) -> None:
    global _sink
    with _lock:
        _sink = sink


def getTelemetrySink():
    global _sink
    with _lock:
        if _sink is None:
            _sink = LocalJsonlTelemetrySink(config.telemetryDir())
        return _sink


def telemetrySampleRate() -> float:
    raw = (os.environ.get("TELEMETRY_SAMPLE_RATE") or "").strip()
    if not raw:
        return 1.0
    try:
        value = float(raw)
    except ValueError:
        return 1.0
    if value < 0.0 or value > 1.0:
        return 1.0
    return value


def isSampled(trace_id: str) -> bool:
    rate = telemetrySampleRate()
    if rate >= 1.0:
        return True
    if rate <= 0.0:
        return False
    digest = hashlib.sha1(str(trace_id or "").encode("utf-8")).hexdigest()[:8]
    return int(digest, 16) / 2 ** 32 < rate


def emit(event: str, fields: dict | None = None) -> bool:
    payload = dict(fields or {})
    if event not in _EVENT_SET:
        with _lock:
            _STATS["unknown_events"] += 1
        try:
            logForDebugging(f"unknown telemetry event: {event}", {"level": "warn", "category": "telemetry"})
        except Exception:
            pass
        return False
    merged = context.contextFields(context.currentContext())
    merged.update(payload)
    merged["event"] = event
    merged["timestamp"] = config.nowIso()
    merged["process_run_id"] = config.getProcessRunId()
    is_failure = event.endswith("_failed")
    if "success" in merged and bool(merged["success"]) == is_failure:
        with _lock:
            _STATS["success_conflicts"] += 1
    merged["success"] = not is_failure
    clean, dropped = redact.sanitizeForTelemetry(merged)
    with _lock:
        _STATS["fields_dropped"] += dropped
        if not isSampled(
            str(clean.get("trace_id") or clean.get("turn_id") or clean.get("session_id") or "")
        ):
            _STATS["sampled_out"] += 1
            return False
        if len(_queue) >= QUEUE_LIMIT:
            _STATS["dropped_overflow"] += 1
            return False
        _queue.append(clean)
        _STATS["emitted"] += 1
        need_flush = len(_queue) >= AUTO_FLUSH
    if need_flush:
        try:
            flushTelemetry()
        except Exception:
            pass
    return True


def flushTelemetry(timeout_ms: int = 5000) -> dict:
    with _lock:
        batch = list(_queue)
        _queue.clear()
    if not batch:
        with _lock:
            return {
                "flushed": 0,
                "dropped_overflow": _STATS["dropped_overflow"],
                "sink_failures": _STATS["sink_failures"],
            }
    sink = getTelemetrySink()
    try:
        sink.send(batch)
    except Exception as exc:
        with _lock:
            _STATS["sink_failures"] += 1
            _queue[:0] = batch
        try:
            from .error_log import logError

            logError(exc, source="telemetry")
        except Exception:
            pass
        if config.isHardFail():
            raise
        with _lock:
            return {
                "flushed": 0,
                "dropped_overflow": _STATS["dropped_overflow"],
                "sink_failures": _STATS["sink_failures"],
            }
    with _lock:
        _STATS["flushed"] += len(batch)
        return {
            "flushed": len(batch),
            "dropped_overflow": _STATS["dropped_overflow"],
            "sink_failures": _STATS["sink_failures"],
        }


def getTelemetryStats() -> dict:
    with _lock:
        stats = dict(_STATS)
        stats["queued"] = len(_queue)
    return stats


def _resetTelemetryForTests() -> None:
    global _sink
    with _lock:
        _queue.clear()
        _sink = None
        for key in _STATS:
            _STATS[key] = 0
