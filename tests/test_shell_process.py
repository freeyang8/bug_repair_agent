"""进程层：发现、启动、退出码、stderr、环境脱敏、杀树（无 bash 时跳过）。"""
import os
import sys

import pytest

from shell_runtime import ShellConfig, capabilities, discoverShell, scrubEnv, shellEnv
from shell_runtime.manager import ShellRuntime
from shell_runtime.process import buildCommand, pidAlive
from shell_runtime.sandbox import SandboxPolicy

SHELL = discoverShell()
requires_shell = pytest.mark.skipif(SHELL is None, reason="本机没有可用的 bash")


def test_discover_never_returns_wsl_stub():
    shell = discoverShell(ShellConfig())
    if shell:
        assert "system32" not in shell.lower().replace("/", "\\")


def test_scrub_env_removes_secrets_and_agent_state(monkeypatch):
    monkeypatch.setenv("DEMO_SECRET_TOKEN", "tok-abc")
    monkeypatch.setenv("BUG_REPAIR_AGENT_HOME", "C:/tmp/home")
    env = scrubEnv()
    assert "DEMO_SECRET_TOKEN" not in env
    assert not [key for key in env if key.startswith("BUG_REPAIR_AGENT_")]
    assert env["GIT_PAGER"] == "cat"
    assert env["PYTHONIOENCODING"] == "utf-8"


def test_sandbox_env_points_temp_to_writable_scratch(tmp_path):
    scratch = tmp_path / "scratch"
    env = shellEnv(SandboxPolicy(scratch_dir=str(scratch)))
    temp = scratch / "tmp"
    assert temp.is_dir()
    assert env["TMP"] == env["TEMP"] == env["TMPDIR"] == str(temp)


def test_sandbox_env_without_scratch_keeps_default_temp(monkeypatch):
    monkeypatch.setenv("TEMP", "C:/original-temp")
    env = shellEnv(None)
    assert env["TEMP"] == "C:/original-temp"


def test_build_command_appends_sentinel():
    wrapped = buildCommand("echo hi", "nonce1", windows=False)
    assert wrapped.startswith("echo hi")
    assert "__BRA_CWD_nonce1__" in wrapped
    assert "pwd -P" in wrapped


def test_capabilities_are_honest():
    caps = capabilities()
    assert caps["sandbox"]["mode"] == "off"       # conftest 强制关闭
    assert caps["sandbox"]["available"] is False
    assert caps["quotas"]["memoryMb"] >= 0
    # 覆盖沙箱进程树依赖 Windows Job Object，非 Windows 平台如实为 False
    assert caps["quotas"]["coversSandboxTree"] is (sys.platform == "win32")
    assert "只包裹 Bash" in caps["notes"]
    assert caps["platform"] == sys.platform


@requires_shell
def test_echo_returns_zero_and_output(tmp_path):
    runtime = ShellRuntime()
    outcome = runtime.run("echo hi", tmp_path, "s1")
    assert outcome.exit_code == 0
    assert "hi" in outcome.text
    assert outcome.backgrounded is False


@requires_shell
def test_nonzero_exit_code_is_reported(tmp_path):
    runtime = ShellRuntime()
    outcome = runtime.run("exit 3", tmp_path, "s1")
    assert outcome.exit_code == 3
    assert "Exit code: 3" in outcome.text


@requires_shell
def test_stderr_is_captured(tmp_path):
    runtime = ShellRuntime()
    outcome = runtime.run("echo boom >&2", tmp_path, "s1")
    assert "[stderr]" in outcome.text
    assert "boom" in outcome.text


@requires_shell
def test_secret_env_not_visible_to_child(tmp_path, monkeypatch):
    monkeypatch.setenv("DEMO_SECRET_TOKEN", "tok-should-not-leak")
    runtime = ShellRuntime()
    outcome = runtime.run("echo \"[$DEMO_SECRET_TOKEN]\"", tmp_path, "s1")
    assert "tok-should-not-leak" not in outcome.text
    assert "[]" in outcome.text


@requires_shell
def test_kill_tree_stops_background_command(tmp_path):
    runtime = ShellRuntime()
    outcome = runtime.run("sleep 30", tmp_path, "s1", run_in_background=True)
    task = runtime.registry.get(outcome.task_id)
    assert task is not None and task.running
    pid = task.pid

    result = runtime.stop(outcome.task_id)
    assert result["ok"] is True
    assert runtime.registry.get(outcome.task_id).status == "killed"
    assert pidAlive(pid) is False
