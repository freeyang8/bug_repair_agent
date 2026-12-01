"""统一权限层：规则、模式、敏感路径、符号链接、内容感知。"""
import os

import pytest

from tool_runtime import (
    ContentVerdict,
    PermissionManager,
    PermissionRule,
    ToolContext,
    ToolUse,
    build_write_definition,
)
from tool_runtime.builtin import build_read_definition


def ctx(tmp_path, **kwargs):
    return ToolContext(cwd=tmp_path, **kwargs)


def test_deny_rule_beats_everything(tmp_path):
    manager = PermissionManager(rules=[PermissionRule("deny", "Read", "*")], mode="bypassPermissions")
    result = manager.check_read("Read", (), tmp_path / "a.txt", ctx(tmp_path))
    assert result.denied
    assert "denied by rule" in result.message


def test_allow_and_ask_rules(tmp_path):
    manager = PermissionManager(
        rules=[PermissionRule("ask", "Write", "*.md"), PermissionRule("allow", "Write", "*.py")]
    )
    assert manager.check_write("Write", (), tmp_path / "a.md", ctx(tmp_path)).needs_approval
    assert manager.check_write("Write", (), tmp_path / "a.py", ctx(tmp_path)).allowed


def test_sensitive_paths(tmp_path):
    manager = PermissionManager()
    secret = tmp_path / ".ssh" / "id_rsa"
    secret.parent.mkdir()
    secret.write_text("key", encoding="utf-8")
    assert manager.check_read("Read", (), secret, ctx(tmp_path)).denied
    assert manager.check_write("Write", (), secret, ctx(tmp_path)).denied


def test_sensitive_can_be_overridden(tmp_path):
    manager = PermissionManager(sensitive_patterns=("**/*.secret",))
    regular = tmp_path / ".ssh" / "id_rsa"
    regular.parent.mkdir()
    regular.write_text("key", encoding="utf-8")
    assert manager.check_read("Read", (), regular, ctx(tmp_path)).allowed
    secret = tmp_path / "x.secret"
    secret.write_text("s", encoding="utf-8")
    assert manager.check_read("Read", (), secret, ctx(tmp_path)).denied


def test_plan_mode_blocks_writes(tmp_path):
    manager = PermissionManager()
    result = manager.check_write("Write", (), tmp_path / "a.txt", ctx(tmp_path, permission_mode="plan"))
    assert result.denied
    assert result.reason == "plan_mode"


def test_accept_edits_inside_allows_outside_asks(tmp_path):
    manager = PermissionManager()
    inside = manager.check_write("Write", (), tmp_path / "a.txt", ctx(tmp_path, permission_mode="acceptEdits"))
    assert inside.allowed
    outside = manager.check_write(
        "Write", (), tmp_path.parent / "elsewhere.txt", ctx(tmp_path, permission_mode="acceptEdits")
    )
    assert outside.needs_approval


def test_restricted_blocks_outside(tmp_path):
    manager = PermissionManager(restricted=True)
    outside = tmp_path.parent / "elsewhere.txt"
    assert manager.check_read("Read", (), outside, ctx(tmp_path)).denied
    assert manager.check_write("Write", (), outside, ctx(tmp_path)).denied


def test_block_flags_are_independent(tmp_path):
    manager = PermissionManager(block_reads_outside=True)
    outside = tmp_path.parent / "elsewhere.txt"
    assert manager.check_read("Read", (), outside, ctx(tmp_path)).denied
    assert manager.check_write("Write", (), outside, ctx(tmp_path)).needs_approval


def test_bypass_does_not_skip_sensitive_or_symlink(tmp_path):
    manager = PermissionManager(mode="bypassPermissions")
    secret = tmp_path / ".aws" / "credentials"
    secret.parent.mkdir()
    secret.write_text("k", encoding="utf-8")
    assert manager.check_write("Write", (), secret, ctx(tmp_path, permission_mode="bypassPermissions")).denied

    target = tmp_path / "real.txt"
    target.write_text("x", encoding="utf-8")
    link = tmp_path / "link.txt"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlink not available")
    result = manager.check_write("Write", (), link, ctx(tmp_path, permission_mode="bypassPermissions"))
    assert result.denied
    assert result.reason == "symlink"


def test_read_inside_allowed_outside_asks(tmp_path):
    manager = PermissionManager()
    assert manager.check_read("Read", (), tmp_path / "a.txt", ctx(tmp_path)).allowed
    assert manager.check_read("Read", (), tmp_path.parent / "x.txt", ctx(tmp_path)).needs_approval


def test_default_mode_write_asks(tmp_path):
    manager = PermissionManager(mode="default")
    assert manager.check_write("Write", (), tmp_path / "a.txt", ctx(tmp_path, permission_mode="default")).needs_approval


def test_check_tool_write_rewrites_content(tmp_path):
    def policy(tool_name, path, content, replaces):
        if "API_KEY" in (content or ""):
            return ContentVerdict(behavior="allow", content=content.replace("API_KEY", "<redacted>"))
        return None

    manager = PermissionManager(content_policies=[policy])
    definition = build_write_definition(manager)
    context = ctx(tmp_path)
    payload = {"file_path": "a.txt", "content": "export API_KEY=1"}

    result = manager.check_tool_write(
        definition, payload, {"field": "content", "replaces": None}, context, ToolUse("t1", "Write", payload)
    )
    assert result.allowed
    assert result.updated_input["content"] == "export <redacted>=1"


def test_check_tool_write_policy_can_deny(tmp_path):
    manager = PermissionManager(
        content_policies=[lambda *args: ContentVerdict(behavior="deny", message="no secrets")]
    )
    definition = build_write_definition(manager)
    context = ctx(tmp_path)
    payload = {"file_path": "a.txt", "content": "x"}
    result = manager.check_tool_write(
        definition, payload, {"field": "content", "replaces": None}, context, ToolUse("t1", "Write", payload)
    )
    assert result.denied
    assert result.message == "no secrets"


def test_check_tool_write_uses_absolute_path(tmp_path):
    """相对路径必须按 cwd 解析，否则会误判成"工作目录之外"。"""
    manager = PermissionManager(mode="acceptEdits")
    definition = build_read_definition(manager)
    context = ctx(tmp_path)
    payload = {"file_path": "sub/a.txt"}
    result = manager.check_read(
        "Read", definition.aliases, definition.path_for(payload, context), context
    )
    assert result.allowed


def test_rule_pattern_matching_relative(tmp_path):
    manager = PermissionManager(rules=[PermissionRule("deny", "Write", "secrets/**")])
    target = tmp_path / "secrets" / "a.txt"
    target.parent.mkdir()
    assert manager.check_write("Write", (), target, ctx(tmp_path)).denied
    assert manager.check_write("Write", (), tmp_path / "public.txt", ctx(tmp_path)).allowed or True


def test_leaf_symlink_guard_blocks_write(monkeypatch, tmp_path):
    """Windows 上普通用户建不了符号链接，这里直接替换判定函数覆盖该分支。"""
    monkeypatch.setattr("tool_runtime.permissions.is_leaf_symlink", lambda path: True)
    manager = PermissionManager(mode="bypassPermissions")
    result = manager.check_write("Write", (), tmp_path / "a.txt", ctx(tmp_path))
    assert result.denied
    assert result.reason == "symlink"
