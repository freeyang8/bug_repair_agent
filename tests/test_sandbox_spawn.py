"""P2：spawn 接入沙箱策略（全部用假 srt，不依赖本机安装）。"""
import json
import sys
from pathlib import Path

import pytest

import shell_runtime.process as sandbox_process
from shell_runtime import SandboxConfig, SandboxPolicy, ShellConfig
from shell_runtime.manager import ShellRuntime
from shell_runtime.process import SandboxUnavailableError

FAKE_SRT = Path(__file__).resolve().parent / "sandbox_fakes.py"


@pytest.fixture()
def fake(monkeypatch, tmp_path):
    log = tmp_path / "fake-srt.json"
    monkeypatch.setenv("FAKE_SRT_LOG", str(log))
    monkeypatch.setattr(
        sandbox_process,
        "probe",
        lambda config=None, force=False: {
            "available": True,
            "version": "fake-1.0",
            "egressFence": True,
            "reason": None,
            "mechanism": "srt",
        },
    )
    monkeypatch.setattr(
        sandbox_process, "resolveSrt", lambda config=None: ([sys.executable, str(FAKE_SRT)], None)
    )
    return log


def make_runtime(tmp_path, mode="available"):
    scratch = tmp_path / "sbx_scratch"
    scratch.mkdir(exist_ok=True)
    runtime = ShellRuntime(config=ShellConfig(), sandbox_config=SandboxConfig(mode=mode))
    policy = SandboxPolicy(
        roots=(str(tmp_path),),
        scratch_dir=str(scratch),
        allowed_domains=("pypi.org",),
        deny_write=(str(tmp_path / "sessions"),),
    )
    return runtime, policy, scratch


def test_mode_off_keeps_original_argv(tmp_path, fake):
    runtime, policy, _ = make_runtime(tmp_path, mode="off")
    outcome = runtime.run("echo hi", tmp_path, "s1", sandbox=policy)
    assert outcome.exit_code == 0
    assert outcome.info["sandbox"]["applied"] is False
    assert outcome.info["sandbox"]["mode"] == "off"
    task = runtime.registry.get(outcome.task_id)
    assert task.spawn.argv[1:] == ["-c", task.spawn.argv[2]]
    assert "--settings" not in task.spawn.argv
    assert not fake.exists()  # 完全没走 srt


def test_sandbox_wraps_with_settings_and_c(tmp_path, fake):
    runtime, policy, scratch = make_runtime(tmp_path)
    outcome = runtime.run("echo inside", tmp_path, "s1", sandbox=policy)
    assert outcome.exit_code == 0
    assert outcome.info["sandbox"]["applied"] is True

    payload = json.loads(fake.read_text(encoding="utf-8"))
    argv = payload["argv"]
    assert "--settings" in argv and "-c" in argv
    # -c 后面是 "shell script" 两个无空格路径
    command = payload["command"]
    assert " " in command
    assert not any(" " in part for part in command.split(" "))
    assert payload["settings"]["filesystem"]["allowWrite"]
    assert payload["settings"]["network"]["strictAllowlist"] is True

    # scratch 里的脚本必须存在过，结束时被清理
    assert any(scratch.iterdir()) is False or all(
        not p.name.startswith("cmd-") for p in scratch.iterdir()
    )
    task = runtime.registry.get(outcome.task_id)
    assert task.spawn.settings_path and not Path(task.spawn.settings_path).exists()


def test_violations_are_parsed_into_result(tmp_path, fake, monkeypatch):
    monkeypatch.setenv("FAKE_SRT_MODE", "violations")
    runtime, policy, _ = make_runtime(tmp_path)
    outcome = runtime.run("echo hi", tmp_path, "s1", sandbox=policy)
    violations = outcome.info["sandbox"]["violations"]
    assert len(violations) == 2
    assert any("deny network-outbound" in item for item in violations)
    assert "[sandbox] 2 violation(s)" in outcome.text
    assert "limited to the working directories" in outcome.text


def test_start_failure_is_classified(tmp_path, fake, monkeypatch):
    monkeypatch.setenv("FAKE_SRT_MODE", "fail_nostart")
    runtime, policy, _ = make_runtime(tmp_path)
    outcome = runtime.run("echo never", tmp_path, "s1", sandbox=policy)
    assert outcome.info["sandbox"]["applied"] is True
    assert outcome.info["sandbox"]["start_failed"] is True
    assert outcome.exit_code == 2
    assert "failed to start this command" in outcome.text
    assert "never" not in outcome.text


def test_required_mode_refuses_when_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(
        sandbox_process,
        "probe",
        lambda config=None, force=False: {"available": False, "reason": "not_provisioned"},
    )
    runtime, policy, _ = make_runtime(tmp_path, mode="required")
    with pytest.raises(SandboxUnavailableError) as excinfo:
        runtime.run("echo hi", tmp_path, "s1", sandbox=policy)
    assert excinfo.value.reason == "not_provisioned"


def test_available_mode_degrades_and_says_why(tmp_path, monkeypatch):
    monkeypatch.setattr(
        sandbox_process,
        "probe",
        lambda config=None, force=False: {"available": False, "reason": "not_provisioned"},
    )
    runtime, policy, _ = make_runtime(tmp_path, mode="available")
    outcome = runtime.run("echo degraded", tmp_path, "s1", sandbox=policy)
    assert outcome.exit_code == 0
    assert "degraded" in outcome.text
    assert outcome.info["sandbox"]["applied"] is False
    assert outcome.info["sandbox"]["reason"] == "not_provisioned"


def test_capabilities_report_sandbox_and_quotas(tmp_path, fake):
    runtime, _, _ = make_runtime(tmp_path)
    caps = runtime.capabilities()
    assert caps["sandbox"]["mode"] == "available"
    assert caps["sandbox"]["available"] is True
    assert caps["sandbox"]["mechanism"] in ("srt", "srt-win")
    assert caps["quotas"]["memoryMb"] >= 0
    assert "只包裹 Bash" in caps["notes"]


def test_proxy_denial_without_violation_block(tmp_path, fake, monkeypatch):
    """代理拒绝只有 403 文案，也要能被识别成违规。"""
    monkeypatch.setenv("FAKE_SRT_MODE", "proxy_deny")
    runtime, policy, _ = make_runtime(tmp_path)
    outcome = runtime.run("echo hi", tmp_path, "s1", sandbox=policy)
    violations = outcome.info["sandbox"]["violations"]
    assert violations == ["deny network-outbound (blocked by sandbox proxy allowlist)"]
    assert "[sandbox] 1 violation(s)" in outcome.text


def test_proxy_denial_without_violation_block(tmp_path, fake, monkeypatch):
    """代理拒绝只有 403 文案，也要能被识别成违规。"""
    monkeypatch.setenv("FAKE_SRT_MODE", "proxy_deny")
    runtime, policy, _ = make_runtime(tmp_path)
    outcome = runtime.run("echo hi", tmp_path, "s1", sandbox=policy)
    violations = outcome.info["sandbox"]["violations"]
    assert violations == ["deny network-outbound (blocked by sandbox proxy allowlist)"]
    assert "[sandbox] 1 violation(s)" in outcome.text
