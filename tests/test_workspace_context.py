"""Workspace Context：cwd / original_cwd / 追加目录 / 会话隔离 / 不可变快照。"""
import os
from types import SimpleNamespace

import pytest

import workspace
from workspace import WorkspaceContext, WorkspaceDirectoryEntry, WorkspacePermissions


@pytest.fixture
def paths(tmp_path):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    extra = tmp_path / "extra"
    extra.mkdir()
    return SimpleNamespace(root=tmp_path, cwd=cwd, extra=extra)


def manager(paths, **kwargs):
    return workspace.WorkspaceManager(cwd=paths.cwd, persist=lambda *args: None, **kwargs)


def test_defaults_capture_cwd_and_original(paths):
    ws = manager(paths)
    ctx = ws.context_for("s1")

    assert ctx.cwd == workspace.expand_path(paths.cwd)
    assert ctx.original_cwd == workspace.expand_path(paths.cwd)
    assert ctx.roots() == (workspace.expand_path(paths.cwd),)
    assert ctx.restricted is False
    assert ctx.trust_status == "unknown"
    assert ctx.permissions.mode == "acceptEdits"


def test_original_cwd_can_differ_from_cwd(paths):
    ws = workspace.WorkspaceManager(
        cwd=paths.cwd, original_cwd=paths.root, persist=lambda *args: None
    )
    ctx = ws.context_for("s1")
    assert ctx.cwd == workspace.expand_path(paths.cwd)
    assert ctx.original_cwd == workspace.expand_path(paths.root)

    ws.set_cwd("s1", paths.root)
    # cwd 变了，original_cwd 不能跟着变
    assert ws.context_for("s1").cwd == workspace.expand_path(paths.root)
    assert ws.context_for("s1").original_cwd == workspace.expand_path(paths.root)


def test_sessions_are_isolated(paths):
    ws = manager(paths)
    ws.add_directory("s1", paths.extra)
    ws.update_permissions("s1", restricted=True)

    first = ws.context_for("s1")
    second = ws.context_for("s2")

    assert paths.extra.resolve() in [root.resolve() for root in first.roots()]
    assert second.roots() == (workspace.expand_path(paths.cwd),)
    assert second.restricted is False


def test_no_process_chdir(paths):
    before = os.getcwd()
    ws = manager(paths)
    ws.add_directory("s1", paths.extra)
    ws.set_cwd("s1", paths.extra)
    assert ws.context_for("s1").cwd == workspace.expand_path(paths.extra)

    ws.set_cwd("s1", paths.cwd)
    ws.remove_directory("s1", paths.extra)

    assert os.getcwd() == before
    # cwd 只是上下文里的一条记录，进程的工作目录不能被工具改掉
    assert ws.context_for("s1").cwd == workspace.expand_path(paths.cwd)


def test_context_is_immutable(paths):
    ws = manager(paths)
    ctx = ws.context_for("s1")
    updated = ctx.replace(restricted=True)

    assert ctx.restricted is False
    assert updated.restricted is True
    assert ctx is not updated


def test_snapshot_roundtrip(paths):
    ctx = WorkspaceContext(
        session_id="s1",
        cwd=paths.cwd,
        original_cwd=paths.root,
        additional=(
            WorkspaceDirectoryEntry(
                path=str(paths.extra),
                canonical_path=str(paths.extra),
                source="user",
                added_at=1.0,
            ),
        ),
        restricted=True,
        trust_status="trusted",
        permissions=WorkspacePermissions(
            mode="plan",
            block_writes_outside_working_directories=True,
            block_file_tool_reads_outside_working_directories=True,
        ),
    )
    restored = WorkspaceContext.from_dict(ctx.to_dict())

    assert restored.cwd == ctx.cwd
    assert restored.original_cwd == ctx.original_cwd
    assert restored.restricted is True
    assert restored.trust_status == "trusted"
    assert restored.permissions.mode == "plan"
    assert restored.permissions.block_writes_outside_working_directories is True
    assert restored.additional[0].canonical_path == str(paths.extra)


def test_workspace_identity_sandbox_and_runtime_roots(paths):
    ctx = WorkspaceContext(
        session_id="s1",
        cwd=paths.cwd,
        original_cwd=paths.root,
        workspace_id="w1",
        sandbox_mode="read-only",
        extra_writable_roots=(paths.extra,),
    )
    assert paths.extra.resolve() in ctx.write_roots()

    restored = WorkspaceContext.from_dict(ctx.to_dict())
    assert restored.workspace_id == "w1"
    assert restored.sandbox_mode == "read-only"
    # 额外写根是 runtime-only，不进入持久化快照
    assert restored.extra_writable_roots == ()


def test_additional_directories_is_mapping(paths):
    ws = manager(paths)
    ws.add_directory("s1", paths.extra)
    ctx = ws.context_for("s1")

    mapping = ctx.additional_working_directories
    assert len(mapping) == 1
    entry = next(iter(mapping.values()))
    assert entry.source == "user"
    assert entry.path == str(workspace.expand_path(paths.extra))


def test_unknown_trust_status_rejected(paths):
    with pytest.raises(ValueError):
        WorkspaceContext(
            session_id="s", cwd=paths.cwd, original_cwd=paths.cwd, trust_status="maybe"
        )
