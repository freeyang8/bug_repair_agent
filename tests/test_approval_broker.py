"""审批通道：四种裁决、超时即拒绝、会话隔离、安全规则生成。"""
import threading
import time

import pytest

from tool_runtime import ApprovalBroker, ApprovalError, PermissionManager, RuleStore, ToolContext, ToolUse
from tool_runtime.types import PermissionResult


def _context(tmp_path, session="s1", mode="default"):
    return ToolContext(cwd=tmp_path, session_id=session, permission_mode=mode)


def _use(tmp_path, tool="Write", payload=None, uid="u1"):
    default = {"file_path": str(tmp_path / "a.txt"), "content": "x"}
    return ToolUse(uid, tool, dict(payload or default))


def _ask(reason="default_write"):
    return PermissionResult.ask("need approval", reason=reason)


def _start(broker, context, use=None, reason="default_write"):
    use = use or _use(context.cwd)
    box: dict = {}

    def run():
        box["result"] = broker.decide_request(use, _ask(reason), context)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, box


def _await_pending(broker, session="s1", timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        items = broker.pending(session)
        if items:
            return items[0]
        time.sleep(0.01)
    raise AssertionError("no pending approval appeared")


def _join(thread):
    thread.join(3)
    assert not thread.is_alive(), "approval thread did not resume"


def _store(tmp_path):
    manager = PermissionManager()
    store = RuleStore(
        user_path=tmp_path / "home" / "permissions.json",
        project_reader=lambda cwd: None,
        local_reader=lambda cwd: None,
        manager=manager,
    )
    store.reload()
    return store, manager


def test_allow_once_resumes_call(tmp_path):
    broker = ApprovalBroker()
    thread, box = _start(broker, _context(tmp_path))
    item = _await_pending(broker)
    assert item["tool_name"] == "Write"
    assert item["suggestions"]

    response = broker.decide("s1", item["id"], "allow_once")
    _join(thread)
    assert response["rule"] is None
    assert box["result"].allowed
    assert box["result"].reason == "approved"
    assert broker.pending("s1") == []


def test_deny_once(tmp_path):
    broker = ApprovalBroker()
    thread, box = _start(broker, _context(tmp_path))
    item = _await_pending(broker)
    broker.decide("s1", item["id"], "deny_once")
    _join(thread)
    assert box["result"].denied
    assert box["result"].reason == "approval_denied"


def test_timeout_is_denial(tmp_path):
    broker = ApprovalBroker(timeout_ms=60)
    started = time.time()
    result = broker.decide_request(_use(tmp_path), _ask(), _context(tmp_path))
    assert result.denied
    assert result.reason == "approval_timeout"
    assert time.time() - started >= 0.05
    assert broker.pending("s1") == []


def test_allow_always_writes_session_rule(tmp_path):
    store, manager = _store(tmp_path)
    broker = ApprovalBroker(store=store)
    target = tmp_path / "a.txt"
    thread, box = _start(broker, _context(tmp_path))
    item = _await_pending(broker)
    response = broker.decide("s1", item["id"], "allow_always")
    _join(thread)
    assert box["result"].allowed
    assert response["rule"]
    assert store.describe("s1")["session"] == 1

    # 同一路径第二次不再询问，由会话规则直接放行
    again = manager.check_write("Write", (), target, _context(tmp_path))
    assert again.allowed
    assert again.reason == "allow_rule"


def test_deny_always_writes_session_rule(tmp_path):
    store, manager = _store(tmp_path)
    broker = ApprovalBroker(store=store)
    target = tmp_path / "a.txt"
    thread, box = _start(broker, _context(tmp_path))
    item = _await_pending(broker)
    broker.decide("s1", item["id"], "deny_always")
    _join(thread)
    assert box["result"].denied
    assert manager.check_write("Write", (), target, _context(tmp_path)).denied


def test_unsafe_command_cannot_be_always_allowed(tmp_path):
    broker = ApprovalBroker()
    use = ToolUse("u-bash", "Bash", {"command": "ls; rm -rf build"})
    thread, box = _start(broker, _context(tmp_path), use=use, reason="default_command")
    item = _await_pending(broker)
    with pytest.raises(ApprovalError) as excinfo:
        broker.decide("s1", item["id"], "allow_always")
    assert excinfo.value.code == "approval_not_allowed"
    # 请求仍然挂着，可以改成一次性放行
    broker.decide("s1", item["id"], "allow_once")
    _join(thread)
    assert box["result"].allowed
    assert box["result"].reason == "approved"


def test_safe_command_generates_prefix_rule(tmp_path):
    store, manager = _store(tmp_path)
    broker = ApprovalBroker(store=store)
    use = ToolUse("u-pytest", "Bash", {"command": "pytest -q"})
    thread, _ = _start(broker, _context(tmp_path), use=use, reason="default_command")
    item = _await_pending(broker)
    response = broker.decide("s1", item["id"], "allow_always")
    _join(thread)
    assert response["rule"] == "Bash(pytest -q*)"
    result = manager.check_command(
        "Bash", ("Shell",), "pytest -q --maxfail=1", _context(tmp_path)
    )
    assert result.allowed and result.reason == "allow_rule"


def test_session_isolation(tmp_path):
    broker = ApprovalBroker()
    thread, _ = _start(broker, _context(tmp_path, session="a"))
    item = _await_pending(broker, "a")
    assert broker.pending("b") == []
    with pytest.raises(ApprovalError) as excinfo:
        broker.decide("b", item["id"], "allow_once")
    assert excinfo.value.code == "approval_not_found"
    broker.decide("a", item["id"], "allow_once")
    _join(thread)


def test_repeated_decision_conflicts(tmp_path):
    broker = ApprovalBroker()
    thread, _ = _start(broker, _context(tmp_path))
    item = _await_pending(broker)
    broker.decide("s1", item["id"], "allow_once")
    _join(thread)
    with pytest.raises(ApprovalError) as excinfo:
        broker.decide("s1", item["id"], "allow_once")
    assert excinfo.value.code == "approval_already_decided"


def test_input_summary_is_redacted(tmp_path):
    broker = ApprovalBroker()
    use = ToolUse(
        "u-secret",
        "Bash",
        {"command": "curl -H 'Authorization: Bearer sk-abcdefghijklmnop1234567890' x"},
    )
    thread, _ = _start(broker, _context(tmp_path), use=use, reason="default_command")
    item = _await_pending(broker)
    assert "sk-abcdefghijklmnop" not in item["input_summary"]
    broker.decide("s1", item["id"], "deny_once")
    _join(thread)


def test_clear_session_cancels_pending(tmp_path):
    broker = ApprovalBroker()
    thread, box = _start(broker, _context(tmp_path))
    _await_pending(broker)
    assert broker.clear_session("s1") == 1
    _join(thread)
    assert box["result"].denied
    assert box["result"].reason == "approval_cancelled"


def test_missing_session_refuses(tmp_path):
    broker = ApprovalBroker()
    context = ToolContext(cwd=tmp_path)
    result = broker.decide_request(_use(tmp_path), _ask(), context)
    assert result.denied
    assert result.reason == "approval_unavailable"
