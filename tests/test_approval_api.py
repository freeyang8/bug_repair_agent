"""审批 HTTP 端点：挂起的调用被放行/拒绝后继续、跨会话 404、重复裁决 409。"""
import threading
import time

import pytest
from fastapi.testclient import TestClient

import server
import session_store
from tool_runtime import PermissionResult, ToolContext, ToolUse
from workspace import config as workspace_config


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setenv(workspace_config.ENV_CWD, str(tmp_path))
    with TestClient(server.api) as test_client:
        yield test_client


def _start(tmp_path, session="api-1"):
    context = ToolContext(cwd=tmp_path, session_id=session, permission_mode="default")
    use = ToolUse("u-1", "Write", {"file_path": str(tmp_path / "a.txt"), "content": "x"})
    box: dict = {}

    def run():
        box["result"] = server.APPROVALS.decide_request(
            use, PermissionResult.ask("need approval", reason="default_write"), context
        )

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, box


def _pending(client, session="api-1", timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        items = client.get(f"/approvals/{session}/pending").json()["approvals"]
        if items:
            return items[0]
        time.sleep(0.01)
    raise AssertionError("no pending approval")


def _join(thread):
    thread.join(3)
    assert not thread.is_alive()


def test_pending_and_allow(client, tmp_path):
    thread, box = _start(tmp_path)
    item = _pending(client)
    assert item["tool_name"] == "Write"
    assert item["input_summary"]

    response = client.post(
        f"/approvals/api-1/{item['id']}/decide", json={"decision": "allow_once"}
    )
    assert response.status_code == 200
    assert response.json()["decision"] == "allow_once"
    _join(thread)
    assert box["result"].allowed
    assert client.get("/approvals/api-1/pending").json()["approvals"] == []


def test_deny_once(client, tmp_path):
    thread, box = _start(tmp_path, session="api-deny")
    item = _pending(client, "api-deny")
    response = client.post(
        f"/approvals/api-deny/{item['id']}/decide", json={"decision": "deny_once"}
    )
    assert response.status_code == 200
    _join(thread)
    assert box["result"].denied
    assert box["result"].reason == "approval_denied"


def test_cross_session_approval_is_404(client, tmp_path):
    thread, _ = _start(tmp_path, session="api-a")
    item = _pending(client, "api-a")
    response = client.post(
        f"/approvals/api-b/{item['id']}/decide", json={"decision": "allow_once"}
    )
    assert response.status_code == 404
    assert response.json()["detail"]["error_code"] == "approval_not_found"
    client.post(f"/approvals/api-a/{item['id']}/decide", json={"decision": "allow_once"})
    _join(thread)


def test_repeated_decision_conflicts(client, tmp_path):
    thread, _ = _start(tmp_path, session="api-dup")
    item = _pending(client, "api-dup")
    first = client.post(
        f"/approvals/api-dup/{item['id']}/decide", json={"decision": "allow_once"}
    )
    assert first.status_code == 200
    _join(thread)
    again = client.post(
        f"/approvals/api-dup/{item['id']}/decide", json={"decision": "allow_once"}
    )
    assert again.status_code == 409
    assert again.json()["detail"]["error_code"] == "approval_already_decided"


def test_invalid_decision_is_400(client, tmp_path):
    thread, _ = _start(tmp_path, session="api-bad")
    item = _pending(client, "api-bad")
    response = client.post(
        f"/approvals/api-bad/{item['id']}/decide", json={"decision": "maybe"}
    )
    assert response.status_code == 400
    assert response.json()["detail"]["error_code"] == "invalid_decision"
    client.post(f"/approvals/api-bad/{item['id']}/decide", json={"decision": "deny_once"})
    _join(thread)


def test_session_reset_cancels_pending(client, tmp_path):
    thread, box = _start(tmp_path, session="api-reset")
    _pending(client, "api-reset")
    assert client.delete("/session/api-reset").status_code == 200
    _join(thread)
    assert box["result"].denied
    assert box["result"].reason == "approval_cancelled"
