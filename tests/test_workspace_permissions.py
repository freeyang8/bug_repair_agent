"""Permission Manager 与 Workspace 的协同：边界开关、模式、敏感路径、审计。"""
from types import SimpleNamespace

import pytest

import workspace
from tool_runtime import PermissionManager, PermissionRule, ToolContext
from tool_runtime.errors import PermissionDenied


@pytest.fixture
def paths(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    return SimpleNamespace(root=root, outside=outside, tmp=tmp_path)


def ctx(paths, **kwargs):
    kwargs.setdefault("cwd", paths.root)
    return ToolContext(**kwargs)


def test_restricted_blocks_read_and_write(paths):
    manager = PermissionManager()
    outside_file = paths.outside / "a.txt"
    read = manager.check_read("Read", (), outside_file, ctx(paths, restricted=True))
    write = manager.check_write("Write", (), outside_file, ctx(paths, restricted=True))
    assert read.denied and write.denied
    assert read.reason == "outside_working_directory"
    assert "/add-dir" in (write.message or "")


def test_mode_change_event_is_recorded(paths):
    from agent_logging import transcript

    manager = workspace.WorkspaceManager(cwd=paths.root)
    manager.update_permissions("mode-session", mode="plan")
    events = [
        entry["message"]
        for entry in transcript.readTranscript("mode-session")
        if entry.get("type") == "session_event"
    ]
    changed = [item for item in events if item["event"] == "permission_mode_changed"]
    assert changed
    assert changed[0]["from"] == "acceptEdits"
    assert changed[0]["to"] == "plan"


def test_block_reads_is_independent(paths):
    manager = PermissionManager()
    outside_file = paths.outside / "a.txt"
    context = ctx(paths, block_reads_outside=True)
    assert manager.check_read("Read", (), outside_file, context).denied
    # 只限制读，写仍然是"询问"而不是拒绝
    assert manager.check_write("Write", (), outside_file, context).needs_approval


def test_block_writes_is_independent(paths):
    manager = PermissionManager()
    outside_file = paths.outside / "a.txt"
    context = ctx(paths, block_writes_outside=True)
    assert manager.check_write("Write", (), outside_file, context).denied
    assert manager.check_read("Read", (), outside_file, context).needs_approval


def test_allow_rule_cannot_bypass_restricted(paths):
    manager = PermissionManager(rules=[PermissionRule("allow", "Read", "*")])
    outside_file = paths.outside / "a.txt"
    result = manager.check_read("Read", (), outside_file, ctx(paths, restricted=True))
    assert result.denied
    assert result.reason == "outside_working_directory"


def test_additional_root_grants_access(paths):
    manager = PermissionManager()
    extra = paths.tmp / "extra"
    extra.mkdir()
    context = ctx(paths, additional_working_directories=(extra,), restricted=True)
    assert manager.check_read("Read", (), extra / "a.txt", context).allowed
    assert manager.check_write("Write", (), extra / "a.txt", context).allowed


def test_dont_ask_turns_ask_into_deny(paths):
    manager = PermissionManager()
    outside_file = paths.outside / "a.txt"
    result = manager.check_write(
        "Write", (), outside_file, ctx(paths, permission_mode="dontAsk")
    )
    assert result.denied
    assert result.reason == "dont_ask"


def test_auto_mode_allows_edits_inside(paths):
    manager = PermissionManager()
    result = manager.check_write(
        "Write", (), paths.root / "a.txt", ctx(paths, permission_mode="auto")
    )
    assert result.allowed


def test_bypass_does_not_skip_sensitive(paths):
    manager = PermissionManager()
    secret = paths.root / ".env"
    secret.write_text("KEY=1", encoding="utf-8")
    result = manager.check_write(
        "Write", (), secret, ctx(paths, permission_mode="bypassPermissions")
    )
    assert result.denied
    assert result.reason == "sensitive_path"


def test_bypass_does_not_skip_leaf_symlink(paths, monkeypatch):
    monkeypatch.setattr("tool_runtime.permissions.is_leaf_symlink", lambda path: True)
    manager = PermissionManager()
    result = manager.check_write(
        "Write", (), paths.root / "a.txt", ctx(paths, permission_mode="bypassPermissions")
    )
    assert result.denied
    assert result.reason == "symlink"


def test_verify_write_target_blocks_sensitive(paths):
    manager = PermissionManager()
    with pytest.raises(PermissionDenied):
        manager.verify_write_target(paths.root / ".env", ctx(paths))


def test_verify_write_target_allows_normal_file(paths):
    manager = PermissionManager()
    manager.verify_write_target(paths.root / "a.txt", ctx(paths))


def test_audit_records_denial_reason(paths):
    manager = PermissionManager()
    context = ctx(paths, session_id="perm-audit", restricted=True)
    manager.check_write("Write", (), paths.outside / "a.txt", context)

    events = workspace.readWorkspaceAudit("perm-audit")
    denials = [item for item in events if item.get("decision") == "deny"]
    assert denials
    assert denials[-1]["reason"] == "outside_working_directory"
    assert denials[-1]["tool"] == "Write"
    assert denials[-1]["restricted"] is True
