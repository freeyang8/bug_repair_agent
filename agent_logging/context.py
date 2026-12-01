"""关联字段：LogContext + ContextVar。

一次 /chat 请求 = 一个 turn。turn 级 context 用 ContextVar 传递，
这样节点内部、工具回调（可能在其他线程）都能读到同一组关联字段。
"""
import contextvars
import re
import uuid
from contextlib import contextmanager
from dataclasses import dataclass

CORRELATION_KEYS = (
    "session_id",
    "turn_id",
    "trace_id",
    "request_id",
    "tool_use_id",
    "duration_ms",
    "outcome",
    "error_code",
)

_TRACE_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_CTX: contextvars.ContextVar = contextvars.ContextVar("agent_logging_ctx", default=None)


@dataclass(frozen=True)
class LogContext:
    session_id: str | None = None
    turn_id: str | None = None
    trace_id: str | None = None


def newTurnContext(session_id, trace_id=None) -> LogContext:
    candidate = trace_id.strip() if isinstance(trace_id, str) else ""
    trace = candidate if _TRACE_RE.match(candidate) else uuid.uuid4().hex
    return LogContext(session_id=str(session_id), turn_id=uuid.uuid4().hex, trace_id=trace)


def currentContext() -> LogContext:
    return _CTX.get() or LogContext()


@contextmanager
def turnScope(ctx: LogContext):
    token = _CTX.set(ctx)
    try:
        yield ctx
    finally:
        _CTX.reset(token)


def newRequestId() -> str:
    return uuid.uuid4().hex


def contextFields(ctx: LogContext | None = None, **overrides) -> dict:
    """按 CORRELATION_KEYS 的固定顺序输出关联字段，值为 None 的不输出。"""
    base = ctx if ctx is not None else currentContext()
    values = {
        "session_id": base.session_id,
        "turn_id": base.turn_id,
        "trace_id": base.trace_id,
    }
    values.update(overrides)
    return {key: values[key] for key in CORRELATION_KEYS if values.get(key) is not None}


def _resetContextForTests() -> None:
    _CTX.set(None)
