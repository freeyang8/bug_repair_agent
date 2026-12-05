"""SessionHeader、Workspace 绑定与有效工作目录。"""
import shutil
from types import SimpleNamespace

import pytest

import session_store
import workspace
from workspace import headers
from workspace.registry import WorkspaceRegistry
from workspace.registry_store import WorkspaceStore


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path / "sessions")
    project = tmp_path / "project"
    project.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    manager = workspace.WorkspaceManager(cwd=project)
    registry = WorkspaceRegistry(
        store=WorkspaceStore(directory=tmp_path / "registry"),
        header_provider=manager.header_for_registry,
        session_lister=manager.list_registry_sessions,
    )
    registry.initialize()
    manager.attach_registry(registry)
    record = registry.create(project)
    workspace_id = registry.stateSnapshot()["workspaceIds"][0]
    return SimpleNamespace(
        tmp=tmp_path,
        project=project,
        other=other,
        manager=manager,
        registry=registry,
        workspace_id=workspace_id,
        record=record,
    )


def test_header_is_created_and_never_changes(env):
    first = env.manager.context_for("s1")
    env.manager.set_cwd("s1", env.other)

    header = headers.read("s1")
    assert header is not None
    assert header["cwd"] == str(env.project.resolve())
    assert first.original_cwd == env.project.resolve()
    assert env.manager.context_for("s1").original_cwd == env.project.resolve()


def test_session_binds_only_when_explicitly_attached(env):
    unbound = env.manager.context_for("s1")
    assert unbound.workspace_id == ""

    ctx = env.manager.bind_session("s1", env.workspace_id)
    assert ctx.workspace_id == env.workspace_id
    assert env.registry.session_ids(env.workspace_id) == ["s1"]


def test_ungrouped_session_when_no_workspace_matches(env, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    headers.ensure("s-outside", outside)

    ctx = env.manager.context_for("s-outside")

    assert ctx.workspace_id == ""
    assert env.registry.workspace_for_session("s-outside") is None


def test_effective_cwd_does_not_move_workspace_membership(env):
    env.manager.bind_session("s1", env.workspace_id)
    env.manager.set_cwd("s1", env.other)

    ctx = env.manager.context_for("s1")
    assert ctx.cwd == env.other.resolve()
    assert ctx.original_cwd == env.project.resolve()
    assert ctx.workspace_id == env.workspace_id
    assert env.registry.session_ids(env.workspace_id) == ["s1"]


def test_reset_restores_original_project(env):
    env.manager.bind_session("s1", env.workspace_id)
    env.manager.set_cwd("s1", env.other)
    env.manager.add_writable_root("s1", env.other)

    ctx = env.manager.reset("s1")

    assert ctx.cwd == env.project.resolve()
    assert ctx.original_cwd == env.project.resolve()
    assert ctx.workspace_id == env.workspace_id
    assert ctx.extra_writable_roots == ()


def test_ensure_working_directory_restores_original(env):
    env.manager.context_for("s1")
    env.manager.set_cwd("s1", env.other)
    shutil.rmtree(env.other)

    ctx = env.manager.ensure_working_directory("s1")

    assert ctx.cwd == env.project.resolve()


def test_ensure_working_directory_unavailable_when_original_missing(env):
    env.manager.context_for("s1")
    env.manager.set_cwd("s1", env.other)
    shutil.rmtree(env.other)
    shutil.rmtree(env.project)

    with pytest.raises(workspace.WorkspaceError) as info:
        env.manager.ensure_working_directory("s1")
    assert info.value.code == "working_directory_unavailable"


def test_extra_writable_root_is_runtime_only(env, tmp_path):
    extra = tmp_path / "grant"
    extra.mkdir()
    env.manager.context_for("s1")

    ctx = env.manager.add_writable_root("s1", extra)
    assert extra.resolve() in ctx.write_roots()

    reloaded = workspace.WorkspaceManager(cwd=env.project)
    reloaded.attach_registry(env.registry)
    assert reloaded.context_for("s1").extra_writable_roots == ()


def test_sandbox_mode_validation_and_persistence(env):
    ctx = env.manager.update_sandbox("s1", "read-only")
    assert ctx.sandbox_mode == "read-only"

    with pytest.raises(workspace.WorkspaceError) as info:
        env.manager.update_sandbox("s1", "god")
    assert info.value.code == "invalid_sandbox_mode"

    reloaded = workspace.WorkspaceManager(cwd=env.project)
    assert reloaded.context_for("s1").sandbox_mode == "read-only"


def test_describe_reports_workspace_and_original_project(env):
    env.manager.bind_session("s1", env.workspace_id)
    env.manager.set_cwd("s1", env.other)

    data = env.manager.describe("s1")
    assert data["workspace_id"] == env.workspace_id
    assert data["workspace_title"] == env.record.title
    assert data["workspace_path"] == env.record.path
    assert data["project_path"] == env.record.path
    assert data["cwd"] == str(env.other.resolve())
    assert data["original_cwd"] == str(env.project.resolve())
    assert data["sandbox_mode"] == "workspace-write"
