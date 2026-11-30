"""context 层：关联字段 LogContext + ContextVar 传递。"""
import contextvars
import threading

import agent_logging
from agent_logging import context


def test_turn_scope_sets_and_resets():
    assert context.currentContext().turn_id is None
    with context.turnScope(context.LogContext("s1", "t1", "x1")):
        assert context.currentContext().turn_id == "t1"
        assert context.currentContext().session_id == "s1"
    assert context.currentContext().turn_id is None


def test_context_fields_order_and_override():
    ctx = context.LogContext("s1", "t1", "x1")
    fields = context.contextFields(ctx, duration_ms=5, request_id=None)
    assert fields == {"session_id": "s1", "turn_id": "t1", "trace_id": "x1", "duration_ms": 5}
    assert list(fields) == ["session_id", "turn_id", "trace_id", "duration_ms"]
    assert fields["duration_ms"] == 5
    assert context.CORRELATION_KEYS.index("duration_ms") > context.CORRELATION_KEYS.index("trace_id")


def test_new_turn_context_validates_trace_id():
    ctx = context.newTurnContext("s1", "trace-abc_123")
    assert ctx.trace_id == "trace-abc_123"
    assert len(ctx.turn_id) == 32
    generated = context.newTurnContext("s1", "bad trace id!")
    assert generated.trace_id != "bad trace id!"
    assert len(generated.trace_id) == 32


def test_contextvar_propagates_with_copy_context():
    seen = []
    with context.turnScope(context.LogContext("s1", "t1", "x1")):
        copied = contextvars.copy_context()
        worker = threading.Thread(target=copied.run, args=(lambda: seen.append(context.currentContext().turn_id),))
        worker.start()
        worker.join()
    assert seen == ["t1"]


def test_reset_for_tests_is_safe():
    with context.turnScope(context.LogContext("s1", "t1", "x1")):
        agent_logging.resetForTests()
        assert context.currentContext().turn_id is None
