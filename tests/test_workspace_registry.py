"""WorkspaceRegistry：持久记录、canonical 去重、会话归属、两写恢复与校验。"""
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import session_store
import workspace
from workspace import headers
from workspace.registry import WorkspaceRegistry
from workspace.registry_store import WorkspaceStore, initialState


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path / "sessions")
    store = WorkspaceStore(directory=tmp_path / "registry")
    registry = WorkspaceRegistry(
        store=store,
        header_provider=headers.read,
        session_lister=lambda: [item["sessionId"] for item in headers.listHeaders()],
    )
    registry.initialize()
    project = tmp_path / "project"
    project.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    return SimpleNamespace(
        tmp=tmp_path, registry=registry, store=store, project=project, other=other
    )


def _write_header(session_id, cwd, created="2026-01-01T00:00:00+00:00"):
    headers.ensure(session_id, cwd, created_at=created)


def test_empty_registry_initializes_without_default(env):
    assert env.registry.stateSnapshot()["initialized"] is True
    assert env.registry.list() == []


def test_create_existing_directory(env):
    record = env.registry.create(env.project)
    workspace_id = env.registry.stateSnapshot()["workspaceIds"][0]

    assert record.path == str(env.project.resolve())
    assert record.title == "project"
    assert len(env.registry.stateSnapshot()["workspaceIds"]) == 1
    assert env.registry.get(workspace_id).title == "project"
    assert env.registry.status(workspace_id) == "ok"


def test_create_requires_fully_qualified_existing_directory(env):
    with pytest.raises(workspace.WorkspaceError) as relative:
        env.registry.create("relative/path")
    assert relative.value.code == "invalid_path"

    with pytest.raises(workspace.WorkspaceError) as missing:
        env.registry.create(env.tmp / "missing")
    assert missing.value.code == "not_found"

    target = env.tmp / "a.txt"
    target.write_text("x", encoding="utf-8")
    with pytest.raises(workspace.WorkspaceError) as not_dir:
        env.registry.create(target)
    assert not_dir.value.code == "not_a_directory"


def test_duplicate_canonical_path_returns_existing(env):
    first = env.registry.create(env.project)
    second = env.registry.create(env.project)

    assert first is second or first.path == second.path
    assert len(env.registry.list()) == 1

    link = env.tmp / "link"
    try:
        os.symlink(env.project, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink not available")
    third = env.registry.create(link)
    assert third.path == first.path
    assert len(env.registry.list()) == 1


def test_readd_same_path_does_not_reclaim_old_sessions(env):
    _write_header("s1", env.project)
    first = env.registry.create(env.project)
    first_id = env.registry.stateSnapshot()["workspaceIds"][0]
    env.registry.attach_session(first_id, "s1")
    env.registry.delete(first_id)

    second = env.registry.create(env.project)
    second_id = env.registry.stateSnapshot()["workspaceIds"][0]

    assert second_id != first_id
    assert env.registry.session_ids(second_id) == []
    assert env.registry.workspace_for_session("s1") is None


def test_delete_keeps_directory_and_sessions(env):
    record = env.registry.create(env.project)
    workspace_id = env.registry.stateSnapshot()["workspaceIds"][0]
    _write_header("s1", env.project)
    env.registry.attach_session(workspace_id, "s1")

    assert env.registry.delete(workspace_id) is True
    assert env.project.is_dir()
    assert env.registry.get(workspace_id) is None
    assert env.registry.session_ids(workspace_id) == []
    assert headers.read("s1") is not None
    assert env.registry.delete(workspace_id) is False


def test_attach_session_validates_header_cwd(env):
    _write_header("ok", env.project)
    _write_header("wrong", env.other)
    env.registry.create(env.project)
    workspace_id = env.registry.stateSnapshot()["workspaceIds"][0]

    env.registry.attach_session(workspace_id, "ok")
    env.registry.attach_session(workspace_id, "ok")  # 幂等
    assert env.registry.session_ids(workspace_id) == ["ok"]

    with pytest.raises(workspace.WorkspaceError) as mismatch:
        env.registry.attach_session(workspace_id, "wrong")
    assert mismatch.value.code == "workspace_cwd_mismatch"

    with pytest.raises(workspace.WorkspaceError) as missing_header:
        env.registry.attach_session(workspace_id, "no-header")
    assert missing_header.value.code == "session_not_found"


def test_missing_path_keeps_account_but_new_attach_rejects(env):
    _write_header("s1", env.project)
    record = env.registry.create(env.project)
    workspace_id = env.registry.stateSnapshot()["workspaceIds"][0]
    env.registry.attach_session(workspace_id, "s1")

    env.project.rmdir()

    assert env.registry.session_ids(workspace_id) == ["s1"]
    assert env.registry.status(workspace_id) == "missing-dir"
    assert env.registry.workspace_for_session("s1") is not None

    _write_header("s2", env.other)
    with pytest.raises(workspace.WorkspaceError):
        env.registry.attach_session(workspace_id, "s2")


def test_bootstrap_groups_existing_headers(env):
    _write_header("old", env.other, "2026-01-01T00:00:00+00:00")
    _write_header("new", env.project, "2026-02-01T00:00:00+00:00")
    _write_header("same-project", env.project, "2026-03-01T00:00:00+00:00")

    registry = WorkspaceRegistry(
        store=WorkspaceStore(directory=env.tmp / "bootstrap"),
        header_provider=headers.read,
        session_lister=lambda: [item["sessionId"] for item in headers.listHeaders()],
    )
    registry.initialize()

    records = registry.list()
    assert [record.path for record in records] == [
        str(env.project.resolve()),
        str(env.other.resolve()),
    ]
    assert records[0].session_ids == ("same-project", "new")
    assert records[1].session_ids == ("old",)


def test_initialize_default_only_when_empty(env):
    default = env.tmp / "default-workspace"
    record = env.registry.initializeDefault(lambda: default)

    assert record is not None
    assert default.is_dir()
    assert env.registry.stateSnapshot()["defaultWorkspaceId"] is not None

    again = env.registry.initializeDefault(lambda: env.tmp / "another")
    assert again is not None
    assert not (env.tmp / "another").exists()

    workspace_id = env.registry.stateSnapshot()["workspaceIds"][0]
    env.registry.delete(workspace_id)
    assert env.registry.initializeDefault(lambda: env.tmp / "third") is None


def test_initialize_default_skips_when_session_exists(env):
    _write_header("s1", env.project)
    assert env.registry.initializeDefault(lambda: env.tmp / "default") is None


def test_default_is_not_created_when_legacy_session_exists(env):
    registry = WorkspaceRegistry(
        store=WorkspaceStore(directory=env.tmp / "legacy"),
        header_provider=lambda _sid: None,
        session_lister=lambda: ["legacy-session"],
    )
    registry.initialize(default_directory=env.tmp / "default")

    assert registry.list() == []
    assert not (env.tmp / "default").exists()


def test_rename_and_reorder(env):
    first = env.registry.create(env.project)
    second = env.registry.create(env.other)
    ids = env.registry.stateSnapshot()["workspaceIds"]
    first_id, second_id = ids[1], ids[0]

    assert env.registry.rename(first_id, "新名字").title == "新名字"
    assert env.registry.stateSnapshot()["workspaceIds"] == [second_id, first_id]

    env.registry.insert_before(first_id, second_id)
    assert env.registry.stateSnapshot()["workspaceIds"] == [first_id, second_id]
    env.registry.insert_before(first_id)
    assert env.registry.stateSnapshot()["workspaceIds"] == [second_id, first_id]


def test_archive_and_pin(env):
    _write_header("s1", env.project)
    record = env.registry.create(env.project)
    workspace_id = env.registry.stateSnapshot()["workspaceIds"][0]
    env.registry.attach_session(workspace_id, "s1")

    env.registry.pin_session("s1")
    assert env.registry.is_pinned("s1") is True

    env.registry.archive_session("s1")
    assert env.registry.is_archived("s1") is True
    assert env.registry.is_pinned("s1") is False
    assert env.registry.session_ids(workspace_id) == ["s1"]

    with pytest.raises(workspace.WorkspaceError) as archived:
        env.registry.pin_session("s1")
    assert archived.value.code == "session_archived"

    env.registry.unarchive_session("s1")
    assert env.registry.is_archived("s1") is False


def test_archive_refuses_active_session(env):
    _write_header("s1", env.project)
    registry = WorkspaceRegistry(
        store=WorkspaceStore(directory=env.tmp / "active"),
        header_provider=headers.read,
        session_lister=lambda: ["s1"],
        activity_provider=lambda _sid: ["turn"],
    )
    registry.initialize()

    with pytest.raises(workspace.WorkspaceError) as active:
        registry.archive_session("s1")
    assert active.value.code == "session_active"
    assert registry.is_archived("s1") is False


def test_pending_create_is_rolled_back(env):
    records = {
        "w1": {
            "path": str(env.project.resolve()),
            "title": "project",
            "sessionIds": [],
            "createdAt": "2026-01-01T00:00:00+00:00",
            "updatedAt": "2026-01-01T00:00:00+00:00",
        }
    }
    state = {
        **initialState(),
        "initialized": True,
        "workspaceIds": [],
        "pendingMutation": {"operation": "create", "workspaceId": "w1"},
    }
    env.store.saveRecords(records)
    env.store.saveState(state)

    registry = WorkspaceRegistry(store=env.store, header_provider=headers.read)
    registry.initialize()

    assert registry.list() == []
    assert env.store.load()[0] == {}
    assert env.store.load()[1]["pendingMutation"] is None


def test_pending_delete_is_completed(env):
    record = env.registry.create(env.project)
    workspace_id = env.registry.stateSnapshot()["workspaceIds"][0]
    records, state = env.store.load()
    state["workspaceIds"] = []
    state["pendingMutation"] = {"operation": "delete", "workspaceId": workspace_id}
    env.store.saveState(state)

    registry = WorkspaceRegistry(store=env.store, header_provider=headers.read)
    registry.initialize()

    assert registry.list() == []
    assert workspace_id not in env.store.load()[0]


def test_duplicate_path_corruption_fails_loud(env):
    env.store.saveRecords(
        {
            "a": {
                "path": str(env.project.resolve()),
                "title": "a",
                "sessionIds": [],
                "createdAt": "",
                "updatedAt": "",
            },
            "b": {
                "path": str(env.project.resolve()),
                "title": "b",
                "sessionIds": [],
                "createdAt": "",
                "updatedAt": "",
            },
        }
    )
    env.store.saveState({**initialState(), "initialized": False})

    registry = WorkspaceRegistry(store=env.store, header_provider=headers.read)
    with pytest.raises(workspace.WorkspaceError) as corrupt:
        registry.initialize()
    assert corrupt.value.code == "registry_corrupt"


def test_order_references_missing_workspace_fails_loud(env):
    env.store.saveState(
        {**initialState(), "initialized": True, "workspaceIds": ["missing"]}
    )
    registry = WorkspaceRegistry(store=env.store, header_provider=headers.read)
    with pytest.raises(workspace.WorkspaceError) as corrupt:
        registry.initialize()
    assert corrupt.value.code == "registry_corrupt"


def test_state_survives_reload(env):
    record = env.registry.create(env.project)
    workspace_id = env.registry.stateSnapshot()["workspaceIds"][0]
    env.registry.rename(workspace_id, "持久化")

    reloaded = WorkspaceRegistry(store=WorkspaceStore(directory=env.tmp / "registry"))
    reloaded.initialize()

    assert reloaded.get(workspace_id).title == "持久化"
    assert reloaded.stateSnapshot()["workspaceIds"] == [workspace_id]
