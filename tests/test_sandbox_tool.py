"""P3：从 Workspace 生成策略、逃逸参数、能力报告（不真跑沙箱）。"""
import os
from pathlib import Path

import pytest

from shell_runtime import SandboxConfig, ShellConfig
from shell_runtime.manager import RunOutcome, ShellRuntime
from tool_runtime import ToolUse, build_default_runtime
from tool_runtime.sandbox_policy import policyForRoots, policyFromContext, validateDomains


# ---------------------------------------------------------------- 策略生成


def test_policy_from_context_covers_roots_and_scratch(tmp_path, monkeypatch):
    monkeypatch.setenv("BUG_REPAIR_AGENT_HOME", str(tmp_path / "home"))
    (tmp_path / "root").mkdir()
    (tmp_path / "root" / ".env").write_text("KEY=1", encoding="utf-8")
    (tmp_path / "root" / ".env.local").write_text("", encoding="utf-8")
    (tmp_path / "root" / ".git" / "hooks").mkdir(parents=True)
    (tmp_path / "root" / ".git" / "config").write_text("[core]", encoding="utf-8")

    class Context:
        session_id = "s1"

        def roots(self):
            return (tmp_path / "root",)

    policy = policyFromContext(Context(), allowed_domains=["extra.example.com:8443"])
    root = str((tmp_path / "root").resolve())

    assert root in policy.roots
    assert os.path.join(root, ".git", "hooks") in policy.deny_write
    assert os.path.join(root, ".git", "config") in policy.deny_write
    assert any(item.endswith(".env") for item in policy.deny_write)
    assert any(item.endswith(".env.local") for item in policy.deny_read)
    assert policy.scratch_dir and "sandbox" in policy.scratch_dir
    assert "extra.example.com:8443" in policy.allowed_domains
    assert "pypi.org" in policy.allowed_domains  # 默认名单保留
    assert policy.safe_directories == policy.roots


def test_policy_allow_git_config(tmp_path, monkeypatch):
    monkeypatch.setenv("BUG_REPAIR_AGENT_HOME", str(tmp_path / "home"))
    root = tmp_path / "root"
    (root / ".git").mkdir(parents=True)
    (root / ".git" / "config").write_text("[core]", encoding="utf-8")

    class Context:
        session_id = "s1"

        def roots(self):
            return (root,)

    policy = policyFromContext(Context(), allow_git_config=True)
    assert not any(p.endswith(os.path.join(".git", "config")) for p in policy.deny_write)


def test_policy_for_roots_helper(tmp_path, monkeypatch):
    monkeypatch.setenv("BUG_REPAIR_AGENT_HOME", str(tmp_path / "home"))
    policy = policyForRoots([tmp_path])
    assert policy.roots == (str(tmp_path.resolve()),)
    assert policy.scratch_dir.startswith(str(tmp_path / "home"))


@pytest.mark.parametrize(
    "entries",
    [
        ["example.com"],
        ["example.com:8443"],
        ["*.example.com"],
        ["a.b.c", "x:1"],
    ],
)
def test_validate_domains_accepts(entries):
    cleaned, reason = validateDomains(entries)
    assert reason is None
    assert cleaned == entries


@pytest.mark.parametrize(
    "entries,expected",
    [
        (["exa mple.com"], "bad domain"),
        (["example.com:0"], "bad port"),
        (["example.com:99999"], "bad port"),
        ([f"h{i}.com" for i in range(21)], "at most 20"),
        (["*. example.com"], "bad domain"),
    ],
)
def test_validate_domains_rejects(entries, expected):
    cleaned, reason = validateDomains(entries)
    assert cleaned == []
    assert expected in reason


# ---------------------------------------------------------------- 工具层接入


def runtime_with(tmp_path, mode="available"):
    shell = ShellRuntime(config=ShellConfig(), sandbox_config=SandboxConfig(mode=mode))
    captured = {}

    def fake_run(command, cwd, session_id="", *, timeout_ms=None, run_in_background=False, sandbox=None):
        captured.update({"command": command, "sandbox": sandbox, "session_id": session_id})
        return RunOutcome(
            task_id="t1",
            backgrounded=False,
            exit_code=0,
            duration_ms=1,
            text="ok",
            info={"sandbox": {"applied": sandbox is not None, "violations": [], "start_failed": False}},
        )

    shell.run = fake_run
    return build_default_runtime(cwd=tmp_path, shell_runtime=shell), captured


def run_bash(runtime, payload, *, mode="acceptEdits", session="sbx-tool"):
    context = runtime.base_context.replace(session_id=session, permission_mode=mode)
    return runtime.dispatcher.run(ToolUse("c1", "Bash", payload), context)


def test_bash_passes_policy_with_default_and_extra_domains(tmp_path):
    runtime, captured = runtime_with(tmp_path)
    block = run_bash(runtime, {"command": "echo hi", "allowed_domains": ["extra.test"]})
    assert block.is_error is False
    policy = captured["sandbox"]
    assert policy is not None
    assert "extra.test" in policy.allowed_domains
    assert "pypi.org" in policy.allowed_domains


def test_bypass_permissions_does_not_relax_sandbox(tmp_path):
    runtime, captured = runtime_with(tmp_path)
    run_bash(runtime, {"command": "echo hi"}, mode="bypassPermissions")
    assert captured["sandbox"] is not None  # 依然带策略


def test_disabling_sandbox_requires_approval(tmp_path):
    runtime, captured = runtime_with(tmp_path)
    block = run_bash(runtime, {"command": "ls", "dangerously_disable_sandbox": True})
    assert block.is_error is True
    assert "without the OS sandbox requires approval" in block.text
    assert "sandbox" not in captured  # 根本没启动


def test_disabling_sandbox_is_refused_when_required(tmp_path):
    runtime, captured = runtime_with(tmp_path, mode="required")
    block = run_bash(runtime, {"command": "ls", "dangerously_disable_sandbox": True})
    assert block.is_error is True
    assert "requires the sandbox" in block.text
    assert "sandbox" not in captured


def test_mode_off_does_not_build_policy(tmp_path):
    runtime, captured = runtime_with(tmp_path, mode="off")
    run_bash(runtime, {"command": "echo hi"})
    assert captured["sandbox"] is None


def test_invalid_domains_fail_validation(tmp_path):
    runtime, _ = runtime_with(tmp_path)
    block = run_bash(runtime, {"command": "echo hi", "allowed_domains": ["bad host"]})
    assert block.is_error is True
    assert "bad domain" in block.text


def test_start_failure_becomes_tool_error(tmp_path):
    runtime, _ = runtime_with(tmp_path)
    runtime.shell.run = lambda *a, **k: RunOutcome(
        task_id="t2", backgrounded=False, exit_code=2, duration_ms=1,
        text="srt died", info={"sandbox": {"applied": True, "start_failed": True, "violations": []}},
    )
    block = run_bash(runtime, {"command": "echo hi"})
    assert block.is_error is True
    assert "srt died" in block.text
