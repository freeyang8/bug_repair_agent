"""Workspace Manager：追加/删除目录、切换 cwd、权限设置、持久化与恢复。"""
import shutil
from types import SimpleNamespace

import pytest

import session_store
import workspace
from workspace import WorkspaceError, WorkspaceManager


@pytest.fixture
def paths(tmp_path):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    extra = tmp_path / "extra"
    extra.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    return SimpleNamespace(root=tmp_path, cwd=cwd, extra=extra, other=other)


@pytest.fixture
def ws(paths):
    return WorkspaceManager(cwd=paths.cwd, persist=lambda *args: None)


def test_add_directory_extends_roots(paths, ws):
    ctx = ws.add_directory("s1", paths.extra)
    roots = [str(root) for root in ctx.roots()]
    assert str(workspace.expand_path(paths.cwd)) in roots
    assert str(workspace.expand_path(paths.extra)) in roots
    assert ws.contains("s1", paths.extra / "file.txt") is True


def test_add_relative_directory_resolves_against_cwd(paths, ws):
    ctx = ws.add_directory("s1", "../extra")
    assert str(workspace.expand_path(paths.extra)) in [str(root) for root in ctx.roots()]


def test_duplicate_directory_rejected(paths, ws):
    ws.add_directory("s1", paths.extra)
    with pytest.raises(WorkspaceError) as info:
        ws.add_directory("s1", paths.extra)
    assert info.value.code == "duplicate_directory"


def test_subdirectory_of_root_rejected(paths, ws):
    nested = paths.cwd / "nested"
    nested.mkdir()
    with pytest.raises(WorkspaceError) as info:
        ws.add_directory("s1", nested)
    assert info.value.code == "directory_already_covered"


def test_file_cannot_be_added(paths, ws):
    target = paths.root / "a.txt"
    target.write_text("x", encoding="utf-8")
    with pytest.raises(WorkspaceError) as info:
        ws.add_directory("s1", target)
    assert info.value.code == "not_a_directory"


def test_missing_directory_rejected(paths, ws):
    with pytest.raises(WorkspaceError) as info:
        ws.add_directory("s1", paths.root / "nope")
    assert info.value.code == "not_found"


def test_add_requires_authorization(paths, ws):
    with pytest.raises(WorkspaceError) as info:
        ws.add_directory("s1", paths.extra, authorized=False)
    assert info.value.code == "not_authorized"
    assert len(ws.context_for("s1").additional) == 0


def test_sensitive_directory_cannot_be_added(paths, ws, monkeypatch, tmp_path):
    home = tmp_path / "home" / ".bug_repair_agent"
    home.mkdir(parents=True)
    monkeypatch.setenv("BUG_REPAIR_AGENT_HOME", str(home))
    with pytest.raises(WorkspaceError) as info:
        ws.add_directory("s1", home)
    assert info.value.code == "sensitive_path"


def test_remove_directory(paths, ws):
    ws.add_directory("s1", paths.extra)
    ctx = ws.remove_directory("s1", paths.extra)
    assert ctx.roots() == (workspace.expand_path(paths.cwd),)
    assert ws.contains("s1", paths.extra) is False


def test_remove_unknown_directory(paths, ws):
    with pytest.raises(WorkspaceError) as info:
        ws.remove_directory("s1", paths.extra)
    assert info.value.code == "directory_not_found"


def test_remove_cwd_is_refused(paths, ws):
    ws.add_directory("s1", paths.extra)
    ws.set_cwd("s1", paths.extra)
    with pytest.raises(WorkspaceError) as info:
        ws.remove_directory("s1", paths.extra)
    assert info.value.code == "cannot_remove_cwd"
    # 拒绝之后工作空间仍然有效
    assert ws.context_for("s1").cwd == workspace.expand_path(paths.extra)


def test_set_cwd_keeps_original_and_validates(paths, ws):
    original = ws.context_for("s1").original_cwd
    ws.set_cwd("s1", paths.other)
    assert ws.context_for("s1").cwd == workspace.expand_path(paths.other)
    assert ws.context_for("s1").original_cwd == original

    with pytest.raises(WorkspaceError) as info:
        ws.set_cwd("s1", paths.root / "missing")
    assert info.value.code == "not_found"


def test_update_permissions(paths, ws):
    ctx = ws.update_permissions(
        "s1",
        restricted=True,
        mode="plan",
        block_writes_outside=True,
        block_reads_outside=True,
    )
    assert ctx.restricted is True
    assert ctx.permissions.mode == "plan"
    assert ctx.permissions.block_writes_outside_working_directories is True
    assert ctx.permissions.block_file_tool_reads_outside_working_directories is True


def test_update_permissions_rejects_unknown_mode(paths, ws):
    with pytest.raises(WorkspaceError) as info:
        ws.update_permissions("s1", mode="god")
    assert info.value.code == "invalid_permission_mode"


def test_reset_returns_to_defaults(paths, ws):
    ws.add_directory("s1", paths.extra)
    ws.update_permissions("s1", restricted=True)
    ctx = ws.reset("s1")
    assert ctx.roots() == (workspace.expand_path(paths.cwd),)
    assert ctx.restricted is False


def test_persist_and_restore(paths, monkeypatch, tmp_path):
    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path / "sessions")
    first = WorkspaceManager(cwd=paths.cwd)
    first.add_directory("s1", paths.extra)
    first.update_permissions("s1", restricted=True)

    second = WorkspaceManager(cwd=paths.cwd)
    ctx = second.context_for("s1")
    assert str(workspace.expand_path(paths.extra)) in [str(root) for root in ctx.roots()]
    assert ctx.restricted is True


def test_restore_drops_missing_directory(paths, monkeypatch, tmp_path):
    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path / "sessions")
    first = WorkspaceManager(cwd=paths.cwd)
    first.add_directory("s1", paths.extra)
    shutil.rmtree(paths.extra)

    second = WorkspaceManager(cwd=paths.cwd)
    ctx = second.context_for("s1")
    assert ctx.additional == ()
    events = [item["event"] for item in workspace.readWorkspaceAudit("s1")]
    assert "workspace_directory_dropped" in events


def test_restore_falls_back_when_cwd_missing(paths, monkeypatch, tmp_path):
    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path / "sessions")
    first = WorkspaceManager(cwd=paths.cwd)
    first.set_cwd("s1", paths.other)
    shutil.rmtree(paths.other)

    second = WorkspaceManager(cwd=paths.cwd)
    ctx = second.context_for("s1")
    assert ctx.cwd == workspace.expand_path(paths.cwd)
    events = [item["event"] for item in workspace.readWorkspaceAudit("s1")]
    assert "workspace_cwd_missing" in events


def test_audit_records_lifecycle(paths, ws):
    ws.add_directory("s1", paths.extra)
    ws.set_cwd("s1", paths.other)
    ws.remove_directory("s1", paths.extra)

    events = [item["event"] for item in workspace.readWorkspaceAudit("s1")]
    assert "workspace_initialized" in events
    assert "directory_added" in events
    assert "cwd_changed" in events
    assert "directory_removed" in events
