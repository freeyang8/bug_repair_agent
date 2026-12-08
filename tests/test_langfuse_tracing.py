"""Langfuse 会话 trace：不联网，以 SDK 的最小替身验证边界与降级。"""
from contextlib import AbstractContextManager

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from agent_logging import context
from agent_logging import langfuse as tracing
import server


class RecordingContext(AbstractContextManager):
    def __init__(self, value):
        self.value = value
        self.exits = []

    def __enter__(self):
        return self.value

    def __exit__(self, exc_type, exc, traceback):
        self.exits.append((exc_type, exc))
        return None


class RecordingSpan:
    def __init__(self):
        self.updates = []

    def update(self, **kwargs):
        self.updates.append(kwargs)


class RecordingClient:
    def __init__(self):
        self.spans = []
        self.shutdowns = 0

    def start_as_current_observation(self, **kwargs):
        span = RecordingSpan()
        self.spans.append((kwargs, span))
        return RecordingContext(span)

    def shutdown(self):
        self.shutdowns += 1


@pytest.fixture()
def fake_sdk(monkeypatch):
    client = RecordingClient()
    propagated = []
    callbacks = []
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")
    monkeypatch.delenv("LANGFUSE_TRACING", raising=False)
    monkeypatch.setattr(tracing, "get_client", lambda: client)
    monkeypatch.setattr(
        tracing,
        "propagate_attributes",
        lambda **kwargs: propagated.append(kwargs) or RecordingContext(None),
    )
    monkeypatch.setattr(tracing, "CallbackHandler", lambda: callbacks.append(object()) or callbacks[-1])
    return client, propagated, callbacks


def test_chat_trace_records_turn_input_output_session_and_callback(fake_sdk):
    client, propagated, callbacks = fake_sdk
    ctx = context.LogContext(session_id="session-1", turn_id="turn-1", trace_id="client-trace-1")

    with tracing.chatTrace(ctx, "修复这个 bug", model="deepseek:deepseek-flash") as trace:
        assert trace.enabled is True
        assert tracing.currentCallbacks() == callbacks
        trace.complete("已经修复")

    started, span = client.spans[0]
    assert started["name"] == "chat"
    assert started["as_type"] == "chain"
    assert started["input"] == {"message": "修复这个 bug"}
    assert started["metadata"] == {
        "turn_id": "turn-1",
        "client_trace_id": "client-trace-1",
        "model": "deepseek:deepseek-flash",
    }
    assert propagated == [
        {
            "session_id": "session-1",
            "trace_name": "chat",
            "metadata": {"turn_id": "turn-1"},
            "tags": ["chat"],
        }
    ]
    assert span.updates == [{"output": {"reply": "已经修复"}}]
    assert tracing.currentCallbacks() == []


def test_chat_trace_marks_failure_without_error_text(fake_sdk):
    client, _, _ = fake_sdk
    ctx = context.LogContext(session_id="s", turn_id="t", trace_id="trace")

    with pytest.raises(RuntimeError, match="sensitive details"):
        with tracing.chatTrace(ctx, "hi"):
            raise RuntimeError("sensitive details")

    assert client.spans[0][1].updates == [{"level": "ERROR", "status_message": "RuntimeError"}]


def test_chat_trace_is_noop_when_credentials_are_absent(monkeypatch):
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    ctx = context.LogContext(session_id="s", turn_id="t", trace_id="trace")

    with tracing.chatTrace(ctx, "hi") as trace:
        assert trace.enabled is False
        assert tracing.currentCallbacks() == []


def test_chat_trace_honors_explicit_disable(fake_sdk, monkeypatch):
    client, _, _ = fake_sdk
    monkeypatch.setenv("LANGFUSE_TRACING", "off")
    ctx = context.LogContext(session_id="s", turn_id="t", trace_id="trace")

    with tracing.chatTrace(ctx, "hi") as trace:
        assert trace.enabled is False
    assert client.spans == []


def test_chat_endpoint_creates_trace_and_passes_langchain_callback(fake_sdk, monkeypatch):
    client, propagated, callbacks = fake_sdk
    captured = {}

    def invoke(payload, config):
        captured["payload"] = payload
        captured["config"] = config
        return {"messages": [AIMessage(content="已处理")]}

    monkeypatch.setattr(server.agent, "invoke", invoke)
    monkeypatch.setattr(
        server.tm,
        "collectContextData",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("skip local ledger")),
    )

    with TestClient(server.api) as http:
        response = http.post("/chat", json={"session_id": "web-session", "message": "修这个问题"})

    assert response.status_code == 200
    assert response.json() == {"session_id": "web-session", "reply": "已处理"}
    started, span = client.spans[0]
    assert started["input"] == {"message": "修这个问题"}
    assert propagated[0]["session_id"] == "web-session"
    assert span.updates == [{"output": {"reply": "已处理"}}]
    assert callbacks[0] in captured["config"]["callbacks"]
    assert captured["payload"] == {"messages": [("user", "修这个问题")]}
    assert client.shutdowns == 1
