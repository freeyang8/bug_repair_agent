"""bypassPermissions 的额外开关：构造、运行时切换、HTTP、CLI 三处门控。"""
import pytest
from fastapi.testclient import TestClient

import run
import server
import session_store
import workspace
from workspace import config as workspace_config


def _dir(tmp_path):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    return cwd


def test_constructor_requires_switch(tmp_path, monkeypatch):
    monkeypatch.delenv(workspace_config.ENV_ALLOW_BYPASS, raising=False)
    with pytest.raises(workspace.WorkspaceError) as excinfo:
        workspace.WorkspaceManager(cwd=_dir(tmp_path), permission_mode="bypassPermissions")
    assert excinfo.value.code == "bypass_not_allowed"


def test_constructor_allows_with_switch(tmp_path, monkeypatch):
    monkeypatch.setenv(workspace_config.ENV_ALLOW_BYPASS, "1")
    manager = workspace.WorkspaceManager(
        cwd=_dir(tmp_path), permission_mode="bypassPermissions"
    )
    assert manager.context_for("s").permissions.mode == "bypassPermissions"


def test_update_requires_switch(tmp_path, monkeypatch):
    monkeypatch.delenv(workspace_config.ENV_ALLOW_BYPASS, raising=False)
    manager = workspace.WorkspaceManager(cwd=_dir(tmp_path))
    with pytest.raises(workspace.WorkspaceError) as excinfo:
        manager.update_permissions("s", mode="bypassPermissions")
    assert excinfo.value.code == "bypass_not_allowed"
    # 其他模式不受影响
    assert manager.update_permissions("s", mode="plan").permissions.mode == "plan"


def test_update_allows_with_switch(tmp_path, monkeypatch):
    monkeypatch.setenv(workspace_config.ENV_ALLOW_BYPASS, "1")
    manager = workspace.WorkspaceManager(cwd=_dir(tmp_path))
    assert (
        manager.update_permissions("s", mode="bypassPermissions").permissions.mode
        == "bypassPermissions"
    )


def test_cli_guard(tmp_path, monkeypatch):
    monkeypatch.delenv(workspace_config.ENV_ALLOW_BYPASS, raising=False)
    parser = run.build_parser()
    blocked = parser.parse_args(["--permission-mode", "bypassPermissions"])
    assert run.bypassGuardError(blocked)
    allowed = parser.parse_args(
        ["--permission-mode", "bypassPermissions", "--dangerously-skip-permissions"]
    )
    assert run.bypassGuardError(allowed) is None
    run.apply_workspace_env(allowed)
    assert workspace_config.ENV_ALLOW_BYPASS in __import__("os").environ


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setenv(workspace_config.ENV_CWD, str(_dir(tmp_path)))
    with TestClient(server.api) as test_client:
        yield test_client


def test_http_returns_403(client):
    response = client.post(
        "/workspace/api-bypass/permissions", json={"mode": "bypassPermissions"}
    )
    assert response.status_code == 403
    assert response.json()["detail"]["error_code"] == "bypass_not_allowed"


def test_http_allows_with_switch(client, monkeypatch):
    monkeypatch.setenv(workspace_config.ENV_ALLOW_BYPASS, "1")
    response = client.post(
        "/workspace/api-bypass-ok/permissions", json={"mode": "bypassPermissions"}
    )
    assert response.status_code == 200
    assert response.json()["permissions"]["mode"] == "bypassPermissions"
