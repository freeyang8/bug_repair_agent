"""命令权限判定：顺序、敏感路径、模式、前缀规则、审计。"""
import pytest

import workspace
from tool_runtime import PermissionManager, PermissionRule, ToolContext


def ctx(tmp_path, **kwargs):
    return ToolContext(cwd=tmp_path, **kwargs)


def check(manager, command, context, name="Bash"):
    return manager.check_command(name, (), command, context)


def test_read_only_command_is_allowed(tmp_path):
    result = check(PermissionManager(), "ls -la", ctx(tmp_path))
    assert result.allowed
    assert result.reason == "read_only"


def test_unknown_command_needs_approval(tmp_path):
    result = check(PermissionManager(), "pytest -q", ctx(tmp_path))
    assert result.needs_approval
    assert result.reason == "default_command"


def test_deny_rule_beats_bypass(tmp_path):
    manager = PermissionManager(rules=[PermissionRule("deny", "Bash", "rm *")])
    result = check(manager, "rm -rf build", ctx(tmp_path, permission_mode="bypassPermissions"))
    assert result.denied
    assert result.reason == "deny_rule"


def test_sensitive_path_denied_even_when_read_only(tmp_path):
    (tmp_path / ".env").write_text("KEY=1", encoding="utf-8")
    result = check(PermissionManager(), "cat .env", ctx(tmp_path))
    assert result.denied
    assert result.reason == "sensitive_path"


def test_sensitive_path_denied_under_bypass(tmp_path):
    secret = tmp_path / ".ssh" / "id_rsa"
    secret.parent.mkdir()
    secret.write_text("key", encoding="utf-8")
    manager = PermissionManager(mode="bypassPermissions")
    result = check(manager, "cat .ssh/id_rsa", ctx(tmp_path, permission_mode="bypassPermissions"))
    assert result.denied
    assert result.reason == "sensitive_path"


def test_plan_mode_blocks_side_effects_but_allows_reads(tmp_path):
    context = ctx(tmp_path, permission_mode="plan")
    manager = PermissionManager()
    assert check(manager, "pytest -q", context).denied
    assert check(manager, "ls", context).allowed


def test_dont_ask_turns_approval_into_denial(tmp_path):
    result = check(PermissionManager(), "pytest -q", ctx(tmp_path, permission_mode="dontAsk"))
    assert result.denied
    assert result.reason == "dont_ask"


def test_allow_rule_matches_only_command_prefix(tmp_path):
    manager = PermissionManager(rules=[PermissionRule("allow", "Bash", "pytest -q*")])
    context = ctx(tmp_path)
    assert check(manager, "pytest -q tests/test_x.py", context).allowed
    # 管道后半段只读 → 仍允许
    assert check(manager, "pytest -q | tail -n 5", context).allowed
    # 后半段会写 → 必须重新询问
    assert check(manager, "pytest -q && rm -rf build", context).needs_approval


def test_cd_outside_roots_requires_approval(tmp_path):
    result = check(PermissionManager(), "cd /tmp && ls", ctx(tmp_path))
    assert result.needs_approval
    assert result.reason == "cd_outside_roots"


def test_argument_outside_roots_with_restricted_is_denied(tmp_path):
    outside = tmp_path.parent / "outside-shell-cmd.txt"
    outside.write_text("x", encoding="utf-8")
    result = check(
        PermissionManager(), f"cat {outside.as_posix()}", ctx(tmp_path, restricted=True)
    )
    assert result.denied
    assert result.reason == "outside_working_directory"


def test_audit_records_command_decision_without_command_text(tmp_path):
    (tmp_path / ".env").write_text("KEY=1", encoding="utf-8")
    context = ctx(tmp_path, session_id="cmd-audit")
    check(PermissionManager(), "cat .env", context)

    text = workspace.auditPath("cmd-audit").read_text(encoding="utf-8")
    assert "command_access_decided" in text
    assert "cat .env" not in text  # 只记决定与原因，不记命令原文
    assert "sensitive_path" in text


# ---------------------------------------------------------------- 只读测试放行


def test_test_run_asks_by_default(tmp_path):
    """默认关闭：跑测试和跑别的命令一样，要审批。"""
    (tmp_path / "tests").mkdir()
    result = check(PermissionManager(), "python -m pytest tests/test_x.py", ctx(tmp_path))
    assert result.needs_approval
    assert result.reason == "default_command"


def test_test_run_allowed_when_switch_is_on(tmp_path):
    (tmp_path / "tests").mkdir()
    manager = PermissionManager(test_runs_read_only=True)
    for command in (
        "python -m pytest tests/test_x.py",
        "cd tests && python -m pytest test_x.py",
        "pytest tests/test_x.py -q 2>&1 | tail -20",
    ):
        result = check(manager, command, ctx(tmp_path))
        assert result.allowed, command
        assert result.reason == "read_only", command


def test_test_run_switch_does_not_allow_writing_flags(tmp_path):
    (tmp_path / "tests").mkdir()
    manager = PermissionManager(test_runs_read_only=True)
    result = check(manager, "python -m pytest tests/test_x.py --basetemp=/tmp/x", ctx(tmp_path))
    assert result.needs_approval


def test_test_run_switch_still_respects_roots(tmp_path):
    (tmp_path / "tests").mkdir()
    manager = PermissionManager(test_runs_read_only=True)
    result = check(manager, "cd /tmp && python -m pytest tests/test_x.py", ctx(tmp_path))
    assert result.needs_approval
    assert result.reason == "cd_outside_roots"


# ---------------------------------------------------------------- 评测专用放行


def test_trusted_python_switch_allows_inline_probe(tmp_path):
    result = check(
        PermissionManager(trusted_python=True),
        'python -c "import flask"',
        ctx(tmp_path),
    )
    assert result.allowed
    assert result.reason == "read_only"


def test_workspace_delete_allows_only_listed_paths_under_root(tmp_path):
    base = tmp_path / "eval_workspace"
    scratch = base / "swebench" / "x" / "repo" / "_scratch"
    scratch.mkdir(parents=True)
    manager = PermissionManager(delete_allow_root=str(base))

    allowed = check(manager, "cd eval_workspace/swebench/x/repo && rm -rf _scratch", ctx(tmp_path))
    assert allowed.allowed
    assert allowed.reason == "workspace_delete"

    # 仓库源码不在允许删除的临时路径里
    assert check(manager, "rm -rf src", ctx(tmp_path)).needs_approval
    # 不用 glob 扩大删除范围
    assert check(
        manager, "cd eval_workspace/swebench/x/repo && rm -rf *", ctx(tmp_path)
    ).needs_approval
    # 删除根之外仍然要审批
    assert check(manager, "rm -rf /tmp/other", ctx(tmp_path)).needs_approval


def test_workspace_delete_is_off_by_default(tmp_path):
    base = tmp_path / "eval_workspace"
    (base / "scratch").mkdir(parents=True)
    result = check(PermissionManager(), f"rm -rf {base / 'scratch'}", ctx(tmp_path))
    assert result.needs_approval  # 真实会话保持默认审批
