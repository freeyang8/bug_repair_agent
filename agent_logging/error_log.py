"""Error Log 层：内存 Ring Buffer + Sink，统一收集错误。

设计（见执行计划任务 6）：
  - logError 归一化后放入 zLt（最近 100 条，规范里的 g）
  - Sink 未挂载时排队，最多 1000 条（规范里的 h），超出计数丢弃
  - attachErrorLogSink 时回放已缓冲的错误，之后实时投递
  - 上报受闸门控制：DISABLE_ERROR_REPORTING / essential-traffic / 第三方云
  - --hard-fail 时记录完直接抛出（测试用）
"""
import sys
import threading
import traceback
from collections import deque
from typing import Protocol

from . import config, context, redact
from .debug_log import logForDebugging

ERROR_RING_CAPACITY = 100   # 规范中的 g
ERROR_QUEUE_CAPACITY = 1000  # 规范中的 h

zLt: deque = deque(maxlen=ERROR_RING_CAPACITY)

_lock = threading.RLock()
_pending: deque = deque()
_sink = None
_warned = False
_STATS = {
    "dropped_overflow": 0,
    "replayed": 0,
    "delivered": 0,
    "sink_failures": 0,
    "gated": 0,
}


class ErrorLogSink(Protocol):
    def __call__(self, entry: dict) -> None: ...


def _bump(key: str, count: int = 1) -> None:
    if count <= 0:
        return
    with _lock:
        _STATS[key] = _STATS.get(key, 0) + count


def _stderr_once(message: str) -> None:
    global _warned
    with _lock:
        if _warned:
            return
        _warned = True
    try:
        print(f"[agentlog] {message}", file=sys.stderr)
    except Exception:
        pass


def normalizeError(error) -> dict:
    if isinstance(error, BaseException):
        try:
            stack = "".join(traceback.format_exception(type(error), error, error.__traceback__))
        except Exception:
            stack = ""
        return {
            "kind": "exception",
            "type": type(error).__qualname__,
            "module": type(error).__module__,
            "message": redact.redact(str(error)),
            "stack": redact.redact(stack),
        }
    if isinstance(error, str):
        return {"kind": "message", "message": redact.redact(error)}
    if isinstance(error, dict):
        return {"kind": "dict", "data": redact.redactDeep(error)}
    return {"kind": "value", "message": redact.redact(repr(error))}


def logError(error, *, source: str | None = None, error_code: str | None = None, **fields) -> dict:
    entry = {
        "timestamp": config.nowIso(),
        "error": normalizeError(error),
        "source": source,
        "error_code": error_code or redact.classifyError(error, source),
        "fields": context.contextFields(context.currentContext(), **fields),
        "process_run_id": config.getProcessRunId(),
    }
    with _lock:
        zLt.append(entry)
        if _sink is None:
            if len(_pending) >= ERROR_QUEUE_CAPACITY:
                _STATS["dropped_overflow"] += 1
                _pending.popleft()
            _pending.append(entry)
            queued_only = True
        else:
            queued_only = False
    if not queued_only:
        _deliver(entry)
    _log_to_debug(entry)
    if config.isHardFail():
        if isinstance(error, BaseException):
            raise error
        raise RuntimeError(f"hard-fail: {entry['error'].get('message', '')}")
    return entry


def _log_to_debug(entry: dict) -> None:
    try:
        logForDebugging(
            f"error logged source={entry.get('source')} code={entry.get('error_code')}",
            {"level": "error", "category": "error"},
        )
    except Exception:
        pass


def attachErrorLogSink(sink) -> int:
    """挂载 Sink 并回放缓冲；返回回放条数。"""
    global _sink
    with _lock:
        _sink = sink
        buffered = list(_pending)
        _pending.clear()
    for entry in buffered:
        _deliver(entry)
    _bump("replayed", len(buffered))
    return len(buffered)


def detachErrorLogSink() -> None:
    global _sink
    with _lock:
        _sink = None


def _deliver(entry: dict) -> None:
    sink = _sink
    if sink is None:
        return
    if not config.shouldReportErrors():
        _bump("gated")
        return
    try:
        sink(entry)
        _bump("delivered")
    except Exception as exc:
        _bump("sink_failures")
        try:
            logForDebugging("error log sink failed", {"level": "warn", "category": "error"})
        except Exception:
            pass
        _stderr_once(f"error log sink failed: {exc}")
        if config.isHardFail():
            raise


def getRecentErrors(n: int = ERROR_RING_CAPACITY) -> list[dict]:
    with _lock:
        items = list(zLt)
    return items[-n:] if n > 0 else []


def getErrorLogStats() -> dict:
    with _lock:
        stats = dict(_STATS)
        stats["ring_size"] = len(zLt)
        stats["queued"] = len(_pending)
        stats["attached"] = _sink is not None
    return stats


def setHardFail(enabled: bool) -> None:
    config.setHardFail(enabled)


def _resetErrorLogForTests() -> None:
    global _sink, _warned
    with _lock:
        zLt.clear()
        _pending.clear()
        _sink = None
        _warned = False
        for key in _STATS:
            _STATS[key] = 0
