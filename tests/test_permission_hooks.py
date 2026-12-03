"""两类权限 Hook：三态、超时、on_error、bypass 撤销、PermissionDenied 只触发一次。"""
import time

from tool_runtime import ApprovalBroker, ToolUse, build_default_runtime


def _use(tmp_path, uid="u1"):
    return ToolUse(uid, "Write", {"file_path": str(tmp_path / "a.txt"), "content": "x"})


def _runtime(tmp_path, session="hook-1", mode="default", approval=None):
    runtime = build_default_runtime(cwd=tmp_path, session_id=session, permission_mode=mode)
    runtime.dispatcher.approval = approval
    return runtime


def _run(runtime, tmp_path, uid="u1"):
    return runtime.dispatcher.execute(_use(tmp_path, uid), runtime.base_context)


def test_hook_allow_skips_broker(tmp_path):
    runtime = _runtime(tmp_path)
    runtime.hooks.register_permission_request(lambda payload: "allow")
    calls = []
    runtime.dispatcher.approval = lambda *args: calls.append(args) or True

    result = _run(runtime, tmp_path)
    assert not result.is_error
    assert result.meta["permission"] == "allow"
    assert calls == []


def test_hook_deny_skips_broker(tmp_path):
    runtime = _runtime(tmp_path)
    denied = []
    runtime.hooks.register_permission_request(
        lambda payload: {"behavior": "deny", "message": "blocked by policy"}
    )
    runtime.hooks.register_permission_denied(lambda payload: denied.append(payload))
    calls = []
    runtime.dispatcher.approval = lambda *args: calls.append(args) or True

    result = _run(runtime, tmp_path)
    assert result.error_code == "permission_denied"
    assert result.message == "blocked by policy"
    assert calls == []
    assert len(denied) == 1
    assert denied[0]["reason"] == "permission_request_hook"


def test_hook_ask_goes_to_broker(tmp_path):
    runtime = _runtime(tmp_path)
    runtime.hooks.register_permission_request(lambda payload: {"behavior": "ask"})
    calls = []
    runtime.dispatcher.approval = lambda *args: calls.append(args) or True

    result = _run(runtime, tmp_path)
    assert not result.is_error
    assert len(calls) == 1


def test_hook_timeout_blocks_by_default(tmp_path):
    runtime = _runtime(tmp_path)

    def slow(payload):
        time.sleep(0.3)
        return "allow"

    runtime.hooks.register_permission_request(slow, timeout_ms=30)
    calls = []
    runtime.dispatcher.approval = lambda *args: calls.append(args) or True

    result = _run(runtime, tmp_path)
    assert result.error_code == "permission_denied"
    assert "failed or timed out" in result.message
    assert calls == []


def test_hook_timeout_with_log_policy_continues(tmp_path):
    runtime = _runtime(tmp_path)

    def slow(payload):
        time.sleep(0.3)
        return "deny"

    runtime.hooks.register_permission_request(slow, timeout_ms=30, on_error="log")
    calls = []
    runtime.dispatcher.approval = lambda *args: calls.append(args) or True

    result = _run(runtime, tmp_path)
    assert not result.is_error
    assert len(calls) == 1


def test_bypass_is_revoked_by_hook(tmp_path):
    runtime = _runtime(tmp_path, mode="bypassPermissions")
    runtime.hooks.register_permission_request(lambda payload: "deny")

    result = _run(runtime, tmp_path)
    assert result.error_code == "permission_denied"


def test_bypass_hook_ask_is_denied(tmp_path):
    runtime = _runtime(tmp_path, mode="bypassPermissions")
    runtime.hooks.register_permission_request(lambda payload: "ask")

    result = _run(runtime, tmp_path)
    assert result.error_code == "permission_denied"
    assert "no approval channel" in result.message


def test_bypass_without_hook_still_allows(tmp_path):
    runtime = _runtime(tmp_path, mode="bypassPermissions")
    result = _run(runtime, tmp_path)
    assert not result.is_error


def test_permission_denied_hook_fires_once_on_broker_denial(tmp_path):
    runtime = _runtime(tmp_path)
    runtime.dispatcher.approval = lambda *args: False
    fired = []
    runtime.hooks.register_permission_denied(lambda payload: fired.append(payload))

    result = _run(runtime, tmp_path)
    assert result.error_code == "approval_denied"
    assert len(fired) == 1
    assert fired[0]["tool_name"] == "Write"
    assert fired[0]["reason"] == "approval_denied"


def test_permission_denied_hook_fires_once_on_timeout(tmp_path):
    runtime = _runtime(tmp_path)
    runtime.dispatcher.approval = ApprovalBroker(timeout_ms=30).decide_request
    fired = []
    runtime.hooks.register_permission_denied(lambda payload: fired.append(payload))

    result = _run(runtime, tmp_path)
    assert result.error_code == "approval_timeout"
    assert len(fired) == 1


def test_permission_denied_hook_cannot_allow(tmp_path):
    runtime = _runtime(tmp_path)
    runtime.dispatcher.approval = lambda *args: False
    runtime.hooks.register_permission_denied(lambda payload: {"behavior": "allow"})

    result = _run(runtime, tmp_path)
    assert result.is_error


def test_hook_counts(tmp_path):
    runtime = _runtime(tmp_path)
    runtime.hooks.register_permission_request(lambda payload: "ask")
    runtime.hooks.register_permission_denied(lambda payload: None)
    counts = runtime.hooks.counts()
    assert counts["permission_request"] == 1
    assert counts["permission_denied"] == 1


def test_pre_hook_error_blocks_when_configured(tmp_path):
    runtime = _runtime(tmp_path, mode="bypassPermissions")

    def boom(payload):
        raise RuntimeError("hook exploded")

    runtime.hooks.register_pre_tool_use(boom, on_error="block")
    result = _run(runtime, tmp_path)
    assert result.error_code == "permission_denied"
    assert "PreToolUse hook failed" in result.message


def test_pre_hook_error_defaults_to_log_and_continue(tmp_path):
    runtime = _runtime(tmp_path, mode="bypassPermissions")

    def boom(payload):
        raise RuntimeError("hook exploded")

    runtime.hooks.register_pre_tool_use(boom)
    result = _run(runtime, tmp_path)
    assert not result.is_error


def test_pre_hook_timeout_can_block(tmp_path):
    runtime = _runtime(tmp_path, mode="bypassPermissions")

    def slow(payload):
        time.sleep(0.3)

    runtime.hooks.register_pre_tool_use(slow, timeout_ms=30, on_error="block")
    result = _run(runtime, tmp_path)
    assert result.error_code == "permission_denied"
    assert "timed out" in result.message


def test_bad_on_error_policy_rejected(tmp_path):
    runtime = _runtime(tmp_path)
    try:
        runtime.hooks.register_permission_request(lambda payload: None, on_error="explode")
    except ValueError as exc:
        assert "on_error" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected ValueError")
