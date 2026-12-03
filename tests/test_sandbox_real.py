"""真实沙箱用例（opt-in）：需要本机已执行 windows-install，且设置 BUG_REPAIR_AGENT_TEST_SANDBOX=1。

CI 的 windows runner 无法做提权安装，所以默认 skip。
"""
import os
import sys
import time
from pathlib import Path

import pytest

from shell_runtime import SandboxConfig, ShellConfig
from shell_runtime.manager import ShellRuntime
from shell_runtime.sandbox import probe, resolveSrt
from tool_runtime.sandbox_policy import policyForRoots

ENABLED = os.environ.get("BUG_REPAIR_AGENT_TEST_SANDBOX") == "1"
SHELL = None
try:
    from shell_runtime import discoverShell

    SHELL = discoverShell()
except Exception:
    SHELL = None

pytestmark = [
    pytest.mark.skipif(not ENABLED, reason="设置 BUG_REPAIR_AGENT_TEST_SANDBOX=1 才跑真实沙箱"),
    pytest.mark.skipif(SHELL is None, reason="本机没有可用 bash"),
    pytest.mark.skipif(not probe(SandboxConfig(), force=True).get("available"), reason="沙箱未 provision"),
]

ROOT = Path(__file__).resolve().parent.parent
PY = str(Path(sys.executable)).replace("\\", "/")  # bash 里反斜杠会被当转义


@pytest.fixture(scope="module")
def runtime():
    return ShellRuntime(config=ShellConfig(), sandbox_config=SandboxConfig(mode="available"))


@pytest.fixture(scope="module")
def policy():
    return policyForRoots([ROOT], session_id="real-sbx")


def test_network_allowlist_enforced(runtime, policy):
    ok = runtime.run(
        f'{PY} -c "import requests;print(requests.get(\'https://pypi.org\',timeout=25).status_code)"',
        ROOT,
        "real-sbx",
        timeout_ms=120_000,
        sandbox=policy,
    )
    assert ok.info["sandbox"]["applied"] is True
    assert "200" in ok.text

    blocked = runtime.run(
        f'{PY} -c "import requests;requests.get(\'https://example.com\',timeout=15)"',
        ROOT,
        "real-sbx",
        timeout_ms=120_000,
        sandbox=policy,
    )
    assert blocked.exit_code != 0
    assert blocked.info["sandbox"]["violations"], "名单外域名必须留下违规记录"


def test_filesystem_boundaries(runtime, policy):
    probe = ROOT / "sbx_inside_probe.txt"
    if probe.exists():
        probe.unlink()
    inside = runtime.run("touch sbx_inside_probe.txt", ROOT, "real-sbx", sandbox=policy)
    assert inside.exit_code == 0
    assert probe.exists()
    probe.unlink()  # 只清理自己创建的探针文件

    # 家目录不可写
    outside = runtime.run(f'touch "{Path.home()}/bra_sbx_probe"', ROOT, "real-sbx", sandbox=policy)
    assert outside.exit_code != 0
    assert not (Path.home() / "bra_sbx_probe").exists()

    # 凭据与仓库内 .env 对沙箱不可读（只读断言，不动宿主文件）
    secret = runtime.run(f'cat "{Path.home()}/.ssh/id_rsa"', ROOT, "real-sbx", sandbox=policy)
    assert secret.exit_code != 0
    if (ROOT / ".env").exists():
        env_read = runtime.run("cat .env", ROOT, "real-sbx", sandbox=policy)
        assert env_read.exit_code != 0


def test_tree_kill_inside_sandbox(runtime, policy):
    outcome = runtime.run("sleep 300", ROOT, "real-sbx", run_in_background=True, sandbox=policy)
    time.sleep(1.5)
    assert runtime.registry.get(outcome.task_id).running is True
    result = runtime.stop(outcome.task_id)
    assert result["ok"] is True
    assert runtime.registry.get(outcome.task_id).status == "killed"


def test_pytest_runs_inside_sandbox(runtime, policy):
    outcome = runtime.run(
        "DEEPEVAL_DISABLE_DOTENV=1 ./.venv/Scripts/python.exe -m pytest "
        "tests/test_token_models.py -q -p no:cacheprovider --basetemp=/tmp/bra_real",
        ROOT,
        "real-sbx",
        timeout_ms=180_000,
        sandbox=policy,
    )
    assert outcome.info["sandbox"]["applied"] is True
    assert outcome.exit_code == 0, outcome.text[-800:]
    assert "passed" in outcome.text
