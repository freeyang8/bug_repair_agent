"""权限事件进 transcript：顺序、字段、dontAsk、无通道、脱敏。"""
import agent_logging
from agent_logging import transcript
from tool_runtime import PermissionRule, ToolUse, build_default_runtime


def _events(session_id):
    return [
        entry["message"]
        for entry in transcript.readTranscript(session_id)
        if entry.get("type") == "session_event"
    ]


def _write(tmp_path, uid="u1", content="hello"):
    return ToolUse(uid, "Write", {"file_path": str(tmp_path / "a.txt"), "content": content})


def test_requested_then_granted(tmp_path):
    runtime = build_default_runtime(cwd=tmp_path, session_id="ev-allow", permission_mode="default")
    runtime.dispatcher.approval = lambda use, permission, ctx: True

    result = runtime.dispatcher.execute(_write(tmp_path), runtime.base_context)
    assert not result.is_error

    events = _events("ev-allow")
    names = [item["event"] for item in events]
    assert names == ["permission_requested", "permission_granted"]
    assert events[0]["decision"] == "ask"
    assert events[1]["decision"] == "allow"
    assert events[0]["tool_name"] == "Write"
    assert events[0]["source"] == "mode"
    assert events[0]["duration_ms"] is None or events[0]["duration_ms"] >= 0


def test_requested_then_denied(tmp_path):
    runtime = build_default_runtime(cwd=tmp_path, session_id="ev-deny", permission_mode="default")
    runtime.dispatcher.approval = lambda use, permission, ctx: False

    result = runtime.dispatcher.execute(_write(tmp_path), runtime.base_context)
    assert result.error_code == "approval_denied"

    names = [item["event"] for item in _events("ev-deny")]
    assert names == ["permission_requested", "permission_denied"]
    assert result.data["details"]["reason"] == "approval_denied"
    assert result.data["details"]["source"] == "broker"


def test_dont_ask_never_requests(tmp_path):
    runtime = build_default_runtime(cwd=tmp_path, session_id="ev-dontask", permission_mode="dontAsk")
    result = runtime.dispatcher.execute(_write(tmp_path), runtime.base_context)
    assert result.error_code == "permission_denied"

    events = _events("ev-dontask")
    assert [item["event"] for item in events] == ["permission_denied"]
    assert events[0]["reason"] == "dont_ask"


def test_without_channel_is_permission_required(tmp_path):
    runtime = build_default_runtime(cwd=tmp_path, session_id="ev-none", permission_mode="default")
    assert runtime.dispatcher.approval is None
    result = runtime.dispatcher.execute(_write(tmp_path), runtime.base_context)
    assert result.error_code == "permission_required"
    assert [item["event"] for item in _events("ev-none")] == ["permission_requested"]


def test_rule_denial_has_source(tmp_path):
    runtime = build_default_runtime(
        cwd=tmp_path,
        session_id="ev-rule",
        rules=[PermissionRule("deny", "Write", "*")],
        permission_mode="default",
    )
    result = runtime.dispatcher.execute(_write(tmp_path), runtime.base_context)
    assert result.error_code == "permission_denied"
    assert result.data["details"]["source"] == "rule"
    events = _events("ev-rule")
    assert [item["event"] for item in events] == ["permission_denied"]


def test_denied_message_contains_suggestion(tmp_path):
    runtime = build_default_runtime(cwd=tmp_path, session_id="ev-hint", permission_mode="default")
    runtime.dispatcher.approval = lambda use, permission, ctx: False
    result = runtime.dispatcher.execute(_write(tmp_path), runtime.base_context)
    assert "To allow this, add the rule: Write(" in result.message
    assert result.data["details"]["suggestions"]


def test_event_input_is_redacted(tmp_path):
    runtime = build_default_runtime(cwd=tmp_path, session_id="ev-secret", permission_mode="default")
    runtime.dispatcher.approval = lambda use, permission, ctx: True
    secret = "sk-abcdefghijklmnop1234567890"
    runtime.dispatcher.execute(_write(tmp_path, content=secret), runtime.base_context)

    events = _events("ev-secret")
    assert events
    for item in events:
        assert secret not in item.get("input_summary", "")
