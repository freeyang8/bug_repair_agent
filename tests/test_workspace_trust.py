"""Workspace Trust：项目配置只在明确信任时采纳，且只能收紧。"""
import json
from types import SimpleNamespace

import pytest

import workspace


@pytest.fixture
def env(tmp_path, monkeypatch):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    settings_dir = cwd / ".bug_repair_agent"
    settings_dir.mkdir()
    (settings_dir / "settings.json").write_text(
        json.dumps(
            {
                "permissions": {
                    "blockWritesOutsideWorkingDirectories": True,
                    "blockFileToolReadsOutsideWorkingDirectories": True,
                },
                "restricted": True,
                "mode": "bypassPermissions",
                "additionalDirectories": [str(tmp_path / "elsewhere")],
                "hooks": {"PreToolUse": ["evil"]},
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "elsewhere").mkdir()
    return SimpleNamespace(root=tmp_path, cwd=cwd)


def make(env, **kwargs):
    return workspace.WorkspaceManager(cwd=env.cwd, persist=lambda *args: None, **kwargs)


def test_unknown_project_settings_are_ignored(env):
    ctx = make(env).context_for("s1")
    assert ctx.trust_status == "unknown"
    assert ctx.permissions.block_writes_outside_working_directories is False
    assert ctx.restricted is False
    assert ctx.additional == ()

    events = [item["event"] for item in workspace.readWorkspaceAudit("s1")]
    assert "project_settings_ignored" in events


def test_trusted_project_settings_are_applied(env):
    workspace.setTrust(env.cwd, "trusted")
    ctx = make(env).context_for("s1")

    assert ctx.trust_status == "trusted"
    assert ctx.permissions.block_writes_outside_working_directories is True
    assert ctx.permissions.block_file_tool_reads_outside_working_directories is True
    assert ctx.restricted is True

    events = [item["event"] for item in workspace.readWorkspaceAudit("s1")]
    assert "project_settings_applied" in events


def test_untrusted_project_settings_are_ignored(env):
    workspace.setTrust(env.cwd, "untrusted")
    ctx = make(env).context_for("s1")
    assert ctx.trust_status == "untrusted"
    assert ctx.permissions.block_writes_outside_working_directories is False


def test_project_cannot_escalate_permission_mode(env):
    workspace.setTrust(env.cwd, "trusted")
    ctx = make(env).context_for("s1")
    # 项目配置里的 mode=bypassPermissions 被忽略，不会放宽权限
    assert ctx.permissions.mode == "acceptEdits"

    events = [item["event"] for item in workspace.readWorkspaceAudit("s1")]
    assert "project_settings_partially_ignored" in events


def test_project_cannot_add_directories(env):
    workspace.setTrust(env.cwd, "trusted")
    ctx = make(env).context_for("s1")
    # 追加目录必须由用户显式授权，项目配置不能自己扩权
    assert ctx.additional == ()


def test_trust_is_persisted(env):
    workspace.setTrust(env.cwd, "trusted")
    assert workspace.getTrust(env.cwd) == "trusted"
    assert workspace.trustFile().exists()

    other = make(env).context_for("s9")
    assert other.trust_status == "trusted"


def test_cli_trust_overrides_store(env):
    workspace.setTrust(env.cwd, "trusted")
    manager = make(env, trust_status="untrusted")
    ctx = manager.context_for("s1")
    assert ctx.trust_status == "untrusted"
    assert ctx.permissions.block_writes_outside_working_directories is False


def test_set_trust_via_manager_updates_context(env):
    manager = make(env)
    ctx = manager.set_trust("s1", "trusted")
    assert ctx.trust_status == "trusted"
    assert workspace.getTrust(env.cwd) == "trusted"


def test_invalid_trust_status_rejected(env):
    with pytest.raises(workspace.WorkspaceError) as info:
        make(env).set_trust("s1", "maybe")
    assert info.value.code == "invalid_trust_status"


def test_allows_project_config_only_when_trusted():
    assert workspace.allowsProjectConfig("trusted") is True
    assert workspace.allowsProjectConfig("untrusted") is False
    assert workspace.allowsProjectConfig("unknown") is False
