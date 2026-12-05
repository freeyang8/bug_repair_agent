"""Workspace 注册表、会话归属、文件视图与目录浏览的 HTTP 接口。"""
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import server
import session_store
import workspace
from workspace import config as workspace_config


@pytest.fixture
def dirs(tmp_path):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    (cwd / "README.md").write_text("hello\nworld\n", encoding="utf-8")
    (cwd / "src").mkdir()
    (cwd / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
    other = tmp_path / "other"
    other.mkdir()
    (other / "other.txt").write_text("other\n", encoding="utf-8")
    return SimpleNamespace(root=tmp_path, cwd=cwd)

@pytest.fixture
def client(tmp_path, monkeypatch, dirs):
    sessions = tmp_path / "sessions"
    monkeypatch.setattr(session_store, "SESSIONS_DIR", sessions)
    monkeypatch.setenv(workspace_config.ENV_CWD, str(dirs.cwd))
    monkeypatch.setenv("BUG_REPAIR_AGENT_BROWSE_ROOTS", str(tmp_path))
    with TestClient(server.api) as test_client:
        yield test_client


def _write_session_file(session_id, content="hello"):
    directory = session_store.SESSIONS_DIR
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{session_id}.json").write_text(
        json.dumps([{"type": "human", "content": content}], ensure_ascii=False),
        encoding="utf-8",
    )


def _default_workspace(client):
    data = client.get("/workspaces").json()
    return data["workspaces"][0]


def test_default_workspace_is_registered(client, dirs):
    data = client.get("/workspaces").json()
    assert data["workspaces"]
    item = data["workspaces"][0]
    assert item["path"] == str(dirs.cwd.resolve())
    assert item["status"] == "ok"
    assert data["default_workspace_id"] == item["id"]


def test_create_workspace_and_duplicate_returns_same(client, dirs):
    created = client.post("/workspaces", json={"path": str(dirs.root / "other")})
    assert created.status_code == 200
    first = created.json()

    duplicate = client.post("/workspaces", json={"path": str(dirs.root / "other")})
    assert duplicate.status_code == 200
    assert duplicate.json()["id"] == first["id"]

    relative = client.post("/workspaces", json={"path": "relative/path"})
    assert relative.status_code == 400
    assert relative.json()["detail"]["error_code"] == "invalid_path"

    missing = client.post("/workspaces", json={"path": str(dirs.root / "nope")})
    assert missing.status_code == 404


def test_workspace_count_ignores_sessions_without_messages(client, dirs):
    workspace = _default_workspace(client)
    created = client.post("/sessions", json={"workspace_id": workspace["id"]}).json()

    listed = next(
        item
        for item in client.get("/workspaces").json()["workspaces"]
        if item["id"] == workspace["id"]
    )
    assert listed["session_ids"] == []  # 只创建身份、没有对话，不计入工作区

    _write_session_file(created["session_id"])
    listed = next(
        item
        for item in client.get("/workspaces").json()["workspaces"]
        if item["id"] == workspace["id"]
    )
    assert listed["session_ids"] == [created["session_id"]]


def test_create_session_in_workspace_and_filter_sessions(client, dirs):
    workspace_id = _default_workspace(client)["id"]
    created = client.post("/sessions", json={"workspace_id": workspace_id})
    assert created.status_code == 200
    data = created.json()
    assert data["workspace_id"] == workspace_id
    assert data["cwd"] == str(dirs.cwd.resolve())

    _write_session_file(data["session_id"])

    filtered = client.get("/sessions", params={"workspace_id": workspace_id}).json()
    assert [item["session_id"] for item in filtered["sessions"]] == [data["session_id"]]
    assert filtered["sessions"][0]["workspace_title"] == _default_workspace(client)["title"]

    other = client.post("/sessions", json={"cwd": str(dirs.root / "other")})
    assert other.status_code == 200
    assert other.json()["workspace_id"] == ""
    _write_session_file(other.json()["session_id"])

    all_items = client.get("/sessions").json()["sessions"]
    assert {item["session_id"] for item in all_items} == {
        data["session_id"],
        other.json()["session_id"],
    }


def test_workspace_and_cwd_are_mutually_exclusive(client):
    response = client.post(
        "/sessions", json={"workspace_id": "x", "cwd": "C:/x"}
    )
    assert response.status_code == 400


def test_cwd_only_session_is_ungrouped_even_if_path_matches(client, dirs):
    created = client.post("/sessions", json={"cwd": str(dirs.cwd)})
    assert created.status_code == 200
    assert created.json()["workspace_id"] == ""


def test_switching_cwd_does_not_move_workspace(client, dirs):
    workspace_id = _default_workspace(client)["id"]
    session_id = client.post("/sessions", json={"workspace_id": workspace_id}).json()["session_id"]

    moved = client.post(f"/workspace/{session_id}/cwd", json={"path": str(dirs.root / "other")})
    assert moved.status_code == 200
    data = moved.json()
    assert data["cwd"] == str(dirs.root / "other")
    assert data["original_cwd"] == str(dirs.cwd.resolve())
    assert data["workspace_id"] == workspace_id

    files = client.get(f"/workspace/{session_id}/files").json()
    assert files["workspace_root"] == str(dirs.root / "other")
    assert [item["name"] for item in files["entries"]] == ["other.txt"]


def test_bad_project_rules_block_cwd_switch_atomically(client, dirs):
    target = dirs.root / "bad-rules"
    target.mkdir()
    settings = target / ".bug_repair_agent"
    settings.mkdir()
    (settings / "settings.json").write_text("{not json", encoding="utf-8")

    session_id = client.post("/sessions", json={"cwd": str(dirs.cwd)}).json()["session_id"]
    assert client.post(
        f"/workspace/{session_id}/trust", json={"status": "trusted"}
    ).status_code == 200
    before = client.get(f"/workspace/{session_id}").json()["cwd"]

    moved = client.post(f"/workspace/{session_id}/cwd", json={"path": str(target)})

    assert moved.status_code == 400
    assert moved.json()["detail"]["error_code"] == "rule_file_error"
    assert client.get(f"/workspace/{session_id}").json()["cwd"] == before


def test_workspace_files_read_search_and_download(client, dirs):
    session_id = client.post("/sessions", json={"cwd": str(dirs.cwd)}).json()["session_id"]

    listing = client.get(f"/workspace/{session_id}/files").json()
    assert {item["name"] for item in listing["entries"]} == {"README.md", "src"}

    read = client.get(
        f"/workspace/{session_id}/files/read", params={"path": "README.md"}
    )
    assert read.status_code == 200
    assert read.json()["lines"] == ["hello", "world"]

    search = client.get(
        f"/workspace/{session_id}/files/search", params={"query": "hi"}
    ).json()
    assert search["results"][0]["path"] == "src/app.py"

    download = client.get(
        f"/workspace/{session_id}/files/download", params={"path": "README.md"}
    )
    assert download.status_code == 200
    assert download.content == (dirs.cwd / "README.md").read_bytes()


def test_workspace_files_reject_outside_and_sensitive(client, dirs):
    session_id = client.post("/sessions", json={"cwd": str(dirs.cwd)}).json()["session_id"]
    (dirs.cwd / ".env").write_text("SECRET=1\n", encoding="utf-8")

    outside = client.get(
        f"/workspace/{session_id}/files", params={"path": str(dirs.root / "other")}
    )
    assert outside.status_code == 403
    assert outside.json()["detail"]["error_code"] == "workspace_file_outside"

    secret = client.get(
        f"/workspace/{session_id}/files/read", params={"path": ".env"}
    )
    assert secret.status_code == 403
    assert secret.json()["detail"]["error_code"] == "sensitive_path"


def test_archive_and_pin_affect_session_list(client, dirs):
    session_id = client.post("/sessions", json={"cwd": str(dirs.cwd)}).json()["session_id"]
    _write_session_file(session_id)

    assert client.post(f"/sessions/{session_id}/pin").status_code == 200
    listed = client.get("/sessions").json()["sessions"]
    assert listed[0]["session_id"] == session_id
    assert listed[0]["pinned"] is True

    assert client.post(f"/sessions/{session_id}/archive").status_code == 200
    assert client.get("/sessions").json()["sessions"] == []
    archived = client.get("/sessions", params={"include_archived": True}).json()["sessions"]
    assert archived[0]["archived"] is True
    assert archived[0]["pinned"] is False

    assert client.post(f"/sessions/{session_id}/unarchive").status_code == 200
    assert client.get("/sessions").json()["sessions"]


def test_sandbox_and_writable_root_endpoints(client, dirs):
    session_id = client.post("/sessions", json={"cwd": str(dirs.cwd)}).json()["session_id"]
    grant = dirs.root / "grant"
    grant.mkdir()

    sandbox = client.post(
        f"/workspace/{session_id}/sandbox", json={"mode": "read-only"}
    )
    assert sandbox.status_code == 200
    assert sandbox.json()["sandbox_mode"] == "read-only"

    added = client.post(
        f"/workspace/{session_id}/writable-roots", json={"path": str(grant)}
    )
    assert added.status_code == 200
    assert str(grant.resolve()) in added.json()["writable_roots"]

    removed = client.delete(
        f"/workspace/{session_id}/writable-roots", params={"path": str(grant)}
    )
    assert removed.status_code == 200
    assert removed.json()["writable_roots"] == []


def test_browse_endpoint_lists_only_directories(client, dirs, monkeypatch, tmp_path):
    host = tmp_path / "browse-host"
    host.mkdir()
    (host / "cwd").mkdir()
    (host / "other").mkdir()
    (host / "note.txt").write_text("x", encoding="utf-8")
    monkeypatch.setenv("BUG_REPAIR_AGENT_BROWSE_ROOTS", str(host))

    response = client.get("/fs/list", params={"path": str(host)})
    assert response.status_code == 200
    data = response.json()
    assert [item["name"] for item in data["directories"]] == ["cwd", "other"]


def test_delete_workspace_keeps_directory_and_session(client, dirs):
    created = client.post(
        "/workspaces", json={"path": str(dirs.root / "other")}
    ).json()
    workspace_id = created["id"]
    session_id = client.post("/sessions", json={"workspace_id": workspace_id}).json()["session_id"]
    _write_session_file(session_id)

    deleted = client.delete(f"/workspaces/{workspace_id}")
    assert deleted.status_code == 200
    assert (dirs.root / "other").is_dir()
    assert client.get("/sessions").json()["sessions"]
