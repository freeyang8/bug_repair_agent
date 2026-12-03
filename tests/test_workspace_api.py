"""Workspace HTTP 接口：目录管理、权限、信任、审计。"""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import server
import session_store
from workspace import config as workspace_config


@pytest.fixture
def dirs(tmp_path):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    extra = tmp_path / "extra"
    extra.mkdir()
    second = tmp_path / "second"
    second.mkdir()
    return SimpleNamespace(root=tmp_path, cwd=cwd, extra=extra, second=second)


@pytest.fixture
def client(tmp_path, monkeypatch, dirs):
    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path / "sessions")
    # 让默认工作目录落在临时目录里，避免把仓库根当成工作根
    monkeypatch.setenv(workspace_config.ENV_CWD, str(dirs.cwd))
    with TestClient(server.api) as test_client:
        yield test_client


def test_capabilities(client):
    data = client.get("/workspace/capabilities").json()
    assert data["sandbox"]["available"] is False
    assert data["sandbox"]["mechanism"] == "none"
    assert "acceptEdits" in data["permission_modes"]
    assert "dontAsk" in data["permission_modes"]
    assert data["project_settings_path"] == ".bug_repair_agent/settings.json"
    assert data["local_settings_path"] == ".bug_repair_agent/settings.local.json"
    assert data["rule_sources"] == ["user", "project", "local", "cli", "session"]


def test_workspace_reports_rule_counts(client):
    data = client.get("/workspace/api-rules").json()
    assert set(data["rules"]) == {"user", "project", "local", "cli", "session"}
    assert data["rules"]["user"] == 0


def test_default_workspace(client, dirs):
    data = client.get("/workspace/api-default").json()
    assert data["session_id"] == "api-default"
    assert data["cwd"] == str(dirs.cwd)
    assert data["cwd"] == data["original_cwd"]
    assert len(data["roots"]) == 1
    assert data["additional_directories"] == []
    assert data["restricted"] is False
    assert data["trust_status"] == "unknown"
    assert data["permissions"]["mode"] == "acceptEdits"


def test_add_and_remove_directory(client, dirs):
    added = client.post("/workspace/api-add/directories", json={"path": str(dirs.extra)})
    assert added.status_code == 200
    roots = [item.lower() for item in added.json()["roots"]]
    assert str(dirs.extra).lower() in roots

    removed = client.delete("/workspace/api-add/directories", params={"path": str(dirs.extra)})
    assert removed.status_code == 200
    assert len(removed.json()["roots"]) == 1


def test_duplicate_directory_conflicts(client, dirs):
    first = client.post("/workspace/api-dup/directories", json={"path": str(dirs.extra)})
    assert first.status_code == 200
    second = client.post("/workspace/api-dup/directories", json={"path": str(dirs.extra)})
    assert second.status_code == 409
    assert second.json()["detail"]["error_code"] == "duplicate_directory"


def test_file_is_not_a_directory(client, dirs):
    target = dirs.root / "a.txt"
    target.write_text("x", encoding="utf-8")
    response = client.post("/workspace/api-file/directories", json={"path": str(target)})
    assert response.status_code == 400
    assert response.json()["detail"]["error_code"] == "not_a_directory"


def test_missing_directory(client, dirs):
    response = client.post(
        "/workspace/api-missing/directories", json={"path": str(dirs.root / "nope")}
    )
    assert response.status_code == 404


def test_cannot_remove_cwd(client, dirs):
    client.post("/workspace/api-cwd/directories", json={"path": str(dirs.extra)})
    changed = client.post("/workspace/api-cwd/cwd", json={"path": str(dirs.extra)})
    assert changed.status_code == 200
    assert changed.json()["cwd"] == str(dirs.extra)

    response = client.delete("/workspace/api-cwd/directories", params={"path": str(dirs.extra)})
    assert response.status_code == 409
    assert response.json()["detail"]["error_code"] == "cannot_remove_cwd"


def test_permissions_endpoint(client):
    response = client.post(
        "/workspace/api-perm/permissions",
        json={
            "restricted": True,
            "blockWritesOutsideWorkingDirectories": True,
            "blockFileToolReadsOutsideWorkingDirectories": True,
        },
    )
    assert response.status_code == 200
    data = response.json()
    assert data["restricted"] is True
    assert data["permissions"]["blockWritesOutsideWorkingDirectories"] is True
    assert data["permissions"]["blockFileToolReadsOutsideWorkingDirectories"] is True


def test_permissions_rejects_unknown_mode(client):
    response = client.post("/workspace/api-mode/permissions", json={"mode": "god"})
    assert response.status_code == 400
    assert response.json()["detail"]["error_code"] == "invalid_permission_mode"


def test_trust_endpoint(client):
    response = client.post("/workspace/api-trust/trust", json={"status": "untrusted"})
    assert response.status_code == 200
    assert response.json()["trust_status"] == "untrusted"

    bad = client.post("/workspace/api-trust/trust", json={"status": "maybe"})
    assert bad.status_code == 400


def test_audit_endpoint(client, dirs):
    client.post("/workspace/api-audit/directories", json={"path": str(dirs.extra)})
    response = client.get("/workspace/api-audit/audit", params={"limit": 20})
    assert response.status_code == 200
    events = [item["event"] for item in response.json()["events"]]
    assert "directory_added" in events


def test_sessions_are_isolated(client, dirs):
    client.post("/workspace/api-s1/directories", json={"path": str(dirs.extra)})
    other = client.get("/workspace/api-s2").json()
    assert len(other["roots"]) == 1

    first = client.get("/workspace/api-s1").json()
    assert len(first["roots"]) == 2
