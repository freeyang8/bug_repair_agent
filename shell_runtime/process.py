"""进程层：发现 shell、启动、进程树终止。

平台结论（见执行计划 P0）：
  - `Popen` 之后必须**立刻** attach 到 Job，中间不能有等待，否则已 spawn 的孙进程不在 Job 里
  - `CTRL_BREAK` 发给进程组能带走整棵树（bash 退出码 0xC000013A）
  - `taskkill /T /F` 对 MSYS 孙进程不可靠，只能当最后手段
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from .config import ShellConfig

WINDOWS_GIT_BASH = (
    r"C:\Program Files\Git\bin\bash.exe",
    r"C:\Program Files (x86)\Git\bin\bash.exe",
)
POSIX_SHELLS = ("/bin/bash", "/usr/bin/bash", "/bin/sh")

SECRET_NAME_HINTS = ("KEY", "SECRET", "TOKEN", "PASSWORD", "CREDENTIAL")
DEFAULT_TIMEOUT_S = 5.0


@dataclass
class SpawnedProcess:
    proc: subprocess.Popen
    shell: str
    job: object | None = None
    job_error: str | None = None


# ---------------------------------------------------------------- 发现


def _is_wsl_stub(path: str) -> bool:
    text = str(path).lower().replace("/", "\\")
    return "\\windows\\system32\\" in text or text.endswith("\\system32\\bash.exe")


def discoverShell(config: ShellConfig | None = None) -> str | None:
    """显式配置 → $SHELL → 已知 Git 安装路径 → which（跳过 System32）→ POSIX 默认。"""
    config = config or ShellConfig()
    candidates: list[str] = []
    if config.shell:
        candidates.append(config.shell)
    env_shell = (os.environ.get("SHELL") or "").strip()
    if env_shell:
        candidates.append(env_shell)
    candidates.extend(WINDOWS_GIT_BASH)
    which = shutil.which("bash")
    if which:
        candidates.append(which)
    candidates.extend(POSIX_SHELLS)

    for item in candidates:
        if not item:
            continue
        path = Path(item)
        try:
            if not path.is_file():
                continue
        except OSError:
            continue
        if _is_wsl_stub(str(path)):
            continue
        return str(path)
    return None


def shellVersion(shell: str) -> str | None:
    try:
        out = subprocess.run(
            [shell, "--version"], capture_output=True, timeout=DEFAULT_TIMEOUT_S
        )
        first = (out.stdout or b"").decode("utf-8", errors="replace").splitlines()
        return first[0].strip() if first else None
    except Exception:
        return None


# ---------------------------------------------------------------- 环境


def scrubEnv(base: dict | None = None) -> dict:
    """去掉密钥类与 agent 状态类变量，补上防挂起/防乱码的开关。"""
    source = dict(os.environ if base is None else base)
    env = {}
    for key, value in source.items():
        upper = key.upper()
        if any(hint in upper for hint in SECRET_NAME_HINTS):
            continue
        if upper.startswith("BUG_REPAIR_AGENT_"):
            continue
        env[key] = value
    env.update(
        {
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "NO_COLOR": "1",
            "TERM": "dumb",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_PAGER": "cat",
            "PAGER": "cat",
        }
    )
    return env


# ---------------------------------------------------------------- 命令包装


def sentinelPrefix(nonce: str) -> str:
    return f"__BRA_CWD_{nonce}__"


def buildCommand(command: str, nonce: str, *, windows: bool | None = None) -> str:
    """在用户命令后追加 cwd 哨兵；nonce 每任务随机，模型无法伪造。"""
    is_windows = os.name == "nt" if windows is None else windows
    cwd_cmd = 'pwd -W 2>/dev/null || pwd -P' if is_windows else "pwd -P"
    prefix = sentinelPrefix(nonce)
    return (
        f"{command}\n"
        f"__bra_rc=$?\n"
        f"printf '\\n{prefix}%s\\n' \"$({cwd_cmd})\"\n"
        f"exit $__bra_rc"
    )


# ---------------------------------------------------------------- 启动


def _attachJob(proc: subprocess.Popen, name: str):
    import win32job

    job = win32job.CreateJobObject(None, name)
    info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
    info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
    win32job.AssignProcessToJobObject(job, int(proc._handle))
    return job


def spawn(command: str, cwd: str | os.PathLike, config: ShellConfig, nonce: str) -> SpawnedProcess:
    shell = discoverShell(config)
    if shell is None:
        raise FileNotFoundError("no usable shell found (set BUG_REPAIR_AGENT_SHELL)")

    wrapped = buildCommand(command, nonce)
    kwargs: dict = {
        "cwd": str(cwd),
        "env": scrubEnv(),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True

    proc = subprocess.Popen([shell, "-c", wrapped], **kwargs)
    spawned = SpawnedProcess(proc=proc, shell=shell)

    if os.name == "nt":
        # 必须紧跟 Popen：迟到的 attach 收编不到已经 spawn 的孙进程
        try:
            spawned.job = _attachJob(proc, f"bra-shell-{nonce}")
        except Exception as exc:  # noqa: BLE001 - 失败要如实上报，不假装有保护
            spawned.job_error = f"{type(exc).__name__}: {exc}"
    return spawned


# ---------------------------------------------------------------- 终止


def pidAlive(pid: int | None) -> bool:
    """Windows 用 tasklist（最接近进程表）；POSIX 用 os.kill(pid, 0)。

    坑位：Windows 上 `os.kill(pid, 0)` 会直接把进程 TerminateProcess 掉。
    """
    if pid is None:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {int(pid)}", "/NH"],
            capture_output=True,
            text=True,
            encoding="mbcs",
            errors="replace",
            timeout=DEFAULT_TIMEOUT_S,
        )
        return str(pid) in (out.stdout or "")
    except Exception:
        return False


def _signalGroup(proc: subprocess.Popen) -> bool:
    if os.name == "nt":
        try:
            proc.send_signal(signal.CTRL_BREAK_EVENT)
            return True
        except Exception:
            return False
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        return True
    except Exception:
        return False


def _hardKill(proc: subprocess.Popen, job) -> None:
    if job is not None and os.name == "nt":
        try:
            import win32job

            win32job.TerminateJobObject(job, 1)
            return
        except Exception:
            pass
    if os.name != "nt":
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            return
        except Exception:
            pass
    try:
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
            capture_output=True,
            timeout=DEFAULT_TIMEOUT_S,
        )
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def killTree(spawned: SpawnedProcess, grace_ms: int) -> dict:
    """优雅（进程组信号）→ 等待 → 强制（Job / killpg / taskkill）。"""
    proc = spawned.proc
    if proc.poll() is not None:
        return {"graceful": False, "already_exited": True, "treeKill": _treeKillMethod(spawned)}

    graceful = _signalGroup(proc)
    if graceful:
        deadline = time.monotonic() + max(0, grace_ms) / 1000.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return {"graceful": True, "already_exited": False, "treeKill": _treeKillMethod(spawned)}
            time.sleep(0.05)

    _hardKill(proc, spawned.job)
    return {"graceful": False, "already_exited": False, "treeKill": _treeKillMethod(spawned)}


def _treeKillMethod(spawned: SpawnedProcess) -> str:
    if spawned.job is not None:
        return "job"
    return "taskkill" if os.name == "nt" else "killpg"


def capabilities(config: ShellConfig | None = None) -> dict:
    """诚实的能力报告：没有沙箱、没有配额；孤儿保护取决于 Job 是否挂上。"""
    config = config or ShellConfig()
    shell = None
    version = None
    try:
        shell = discoverShell(config)
        version = shellVersion(shell) if shell else None
    except Exception:
        shell = None
    return {
        "platform": sys.platform,
        "shell": shell,
        "shellVersion": version,
        "treeKill": "job" if os.name == "nt" else "killpg",
        "orphanProtection": os.name == "nt",
        "sandbox": False,
        "quotas": False,
        "network": "unrestricted",
        "notes": (
            "命令以当前用户身份执行，没有 OS 沙箱、没有 CPU/内存配额；"
            "应用层的分类、规则、审批与审计是唯一防线。"
            "Windows 用 Job Object 兜底孤儿进程（attach 失败时退化为 taskkill，不保证清干净）。"
        ),
    }
