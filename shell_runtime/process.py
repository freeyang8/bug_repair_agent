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
from dataclasses import dataclass, field
from pathlib import Path

from .config import ShellConfig
from .sandbox import (
    SandboxConfig,
    SandboxPathError,
    SandboxPolicy,
    buildSandboxArgv,
    probe,
    resolveSrt,
    volumeFileSystem,
    writeCommandScript,
    writeSettings,
)

WINDOWS_GIT_BASH = (
    r"C:\Program Files\Git\bin\bash.exe",
    r"C:\Program Files (x86)\Git\bin\bash.exe",
)
POSIX_SHELLS = ("/bin/bash", "/usr/bin/bash", "/bin/sh")

SECRET_NAME_HINTS = ("KEY", "SECRET", "TOKEN", "PASSWORD", "CREDENTIAL")
DEFAULT_TIMEOUT_S = 5.0


class SandboxUnavailableError(RuntimeError):
    """required 模式下没有可用沙箱：必须在启动前就拒绝，不能悄悄降级。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class SpawnedProcess:
    proc: subprocess.Popen
    shell: str
    job: object | None = None
    job_error: str | None = None
    sandbox_applied: bool = False
    sandbox_reason: str | None = None
    settings_path: str | None = None
    script_path: str | None = None
    argv: list[str] = field(default_factory=list)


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


def shellEnv(sandbox: SandboxPolicy | None = None) -> dict:
    """子进程环境：脱敏；有 scratch 时优先把 TEMP/TMP 指过去。

    pytest / 测试框架会往临时目录写文件。Windows srt 会给沙箱账户设置自己的
    profile temp（实测可写），并覆盖这里的值；其它后端没有这层重映射，
    scratch 是唯一确定可写的临时目录。
    """
    env = scrubEnv()
    scratch = getattr(sandbox, "scratch_dir", None) if sandbox is not None else None
    if not scratch:
        return env
    temp_dir = Path(scratch) / "tmp"
    try:
        temp_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return env
    value = str(temp_dir)
    env["TMP"] = value
    env["TEMP"] = value
    env["TMPDIR"] = value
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


def _attachJob(
    proc: subprocess.Popen, name: str, *, max_memory_mb: int = 0, max_processes: int = 0
):
    """挂 Job：既做孤儿兜底，也做 SRT 没有的硬配额。配额设不上不假装设上了。"""
    import win32job

    job = win32job.CreateJobObject(None, name)
    info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
    basic = info.setdefault("BasicLimitInformation", {})
    flags = int(basic.get("LimitFlags", 0)) | win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if max_processes and max_processes > 0:
        flags |= win32job.JOB_OBJECT_LIMIT_ACTIVE_PROCESS
        basic["ActiveProcessLimit"] = int(max_processes)
    if max_memory_mb and max_memory_mb > 0:
        extended = info.get("ExtendedLimitInformation")
        if isinstance(extended, dict):
            flags |= win32job.JOB_OBJECT_LIMIT_JOB_MEMORY
            extended["JobMemoryLimit"] = int(max_memory_mb) * 1024 * 1024
    basic["LimitFlags"] = flags
    win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
    win32job.AssignProcessToJobObject(job, int(proc._handle))
    return job


def spawn(
    command: str,
    cwd: str | os.PathLike,
    config: ShellConfig,
    nonce: str,
    *,
    sandbox: SandboxPolicy | None = None,
    sandbox_config: SandboxConfig | None = None,
    settings_dir: str | os.PathLike | None = None,
    session_id: str = "adhoc",
) -> SpawnedProcess:
    """启动一条命令；给了 sandbox 策略且模式不是 off 时，用 srt 包裹。"""
    shell = discoverShell(config)
    if shell is None:
        raise FileNotFoundError("no usable shell found (set BUG_REPAIR_AGENT_SHELL)")

    wrapped = buildCommand(command, nonce)
    argv = [shell, "-c", wrapped]
    spawned_extra: dict = {}

    mode = sandbox_config.mode if sandbox_config is not None else "off"
    if sandbox is not None and mode != "off":
        reason = _prepareSandbox(
            sandbox, sandbox_config, shell, wrapped, nonce, settings_dir, session_id, argv, spawned_extra, mode
        )
        if reason:
            spawned_extra["sandbox_reason"] = reason

    kwargs: dict = {
        "cwd": str(cwd),
        "env": shellEnv(sandbox),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True

    proc = subprocess.Popen(argv, **kwargs)
    spawned = SpawnedProcess(proc=proc, shell=shell, argv=list(argv), **spawned_extra)

    if os.name == "nt":
        # 必须紧跟 Popen：迟到的 attach 收编不到已经 spawn 的孙进程
        try:
            spawned.job = _attachJob(
                proc,
                f"bra-shell-{nonce}",
                max_memory_mb=getattr(sandbox_config, "max_memory_mb", 0),
                max_processes=getattr(sandbox_config, "max_processes", 0),
            )
        except Exception as exc:  # noqa: BLE001 - 失败要如实上报，不假装有保护
            spawned.job_error = f"{type(exc).__name__}: {exc}"
    return spawned


def _prepareSandbox(
    sandbox: SandboxPolicy,
    sandbox_config: SandboxConfig,
    shell: str,
    wrapped: str,
    nonce: str,
    settings_dir,
    session_id: str,
    argv: list[str],
    extra: dict,
    mode: str,
) -> str | None:
    """把 argv 改成 srt 包裹形态；返回降级原因（None 表示已包裹）。"""
    info = probe(sandbox_config)
    if not info.get("available"):
        reason = str(info.get("reason") or "unavailable")
        if mode == "required":
            raise SandboxUnavailableError(reason)
        return reason

    prefix, resolve_reason = resolveSrt(sandbox_config)
    if prefix is None:
        if mode == "required":
            raise SandboxUnavailableError(resolve_reason or "srt_not_installed")
        return resolve_reason or "srt_not_installed"

    if not sandbox.scratch_dir:
        if mode == "required":
            raise SandboxUnavailableError("no_scratch_dir")
        return "no_scratch_dir"

    sandbox_shell = shell
    if " " in shell:
        # Program Files 这类路径必须换成 8.3 短名，否则 cmd 会在空格处切开
        sandbox_shell = windowsShortPath(shell) or shell

    try:
        script = writeCommandScript(wrapped, sandbox.scratch_dir, nonce)
        settings = writeSettings(sandbox, settings_dir or _defaultSandboxHome(), session_id, nonce)
        wrapped_argv = buildSandboxArgv(prefix, settings, sandbox_shell, script)
    except SandboxPathError as exc:
        if mode == "required":
            raise SandboxUnavailableError(exc.reason) from exc
        return exc.reason
    except Exception as exc:  # noqa: BLE001
        if mode == "required":
            raise SandboxUnavailableError(f"{type(exc).__name__}") from exc
        return f"{type(exc).__name__}"

    argv[:] = wrapped_argv
    extra.update(
        {
            "sandbox_applied": True,
            "settings_path": str(settings),
            "script_path": str(script),
        }
    )
    return None


def windowsShortPath(path: str) -> str | None:
    """8.3 短路径：`C:////Program Files\\...` 在 cmd 命令行里会被空格撕开。"""
    if os.name != "nt":
        return None
    try:
        import ctypes

        buffer = ctypes.create_unicode_buffer(260)
        length = ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, 260)
        return buffer.value if length else None
    except Exception:
        return None


def _defaultSandboxHome() -> Path:
    raw = (os.environ.get("BUG_REPAIR_AGENT_HOME") or "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".bug_repair_agent"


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


def capabilities(
    config: ShellConfig | None = None, sandbox_config: SandboxConfig | None = None, cwd: str | None = None
) -> dict:
    """诚实的能力报告：沙箱只包 Bash 子进程；配额来自 Job，不是 SRT。"""
    config = config or ShellConfig()
    scfg = sandbox_config or SandboxConfig.fromEnv()
    shell = None
    version = None
    try:
        shell = discoverShell(config)
        version = shellVersion(shell) if shell else None
    except Exception:
        shell = None

    sandbox: dict = {
        "mode": scfg.mode,
        "available": False,
        "mechanism": "srt-win" if os.name == "nt" else "srt",
        "version": None,
        "egressFence": False,
        "reason": None,
        "node": scfg.node,
        "entry": scfg.entry,
        "filesystem": volumeFileSystem(cwd or os.getcwd()),
        "quotas": {
            "memoryMb": scfg.max_memory_mb,
            "maxProcesses": scfg.max_processes,
            "coversSandboxTree": os.name == "nt",
        },
    }
    if scfg.mode != "off":
        try:
            info = probe(scfg)
            sandbox.update(
                {
                    "available": bool(info.get("available")),
                    "version": info.get("version"),
                    "egressFence": bool(info.get("egressFence")),
                    "reason": info.get("reason"),
                }
            )
        except Exception as exc:  # noqa: BLE001
            sandbox["reason"] = f"{type(exc).__name__}"

    return {
        "platform": sys.platform,
        "shell": shell,
        "shellVersion": version,
        "treeKill": "job" if os.name == "nt" else "killpg",
        "orphanProtection": os.name == "nt",
        "sandbox": sandbox,
        "quotas": sandbox["quotas"],
        "network": "sandboxed-allowlist" if sandbox["available"] else "unrestricted",
        "notes": (
            "沙箱只包裹 Bash 拉起的子进程；agent 主进程与 Read/Write/Edit 不在沙箱内。"
            "Windows 后端是 alpha（WFP 出口围栏 + 受限令牌 + NTFS ACL）："
            "Schannel 类工具（curl.exe / Invoke-WebRequest / dotnet）无法在沙箱内完成 HTTPS；"
            "读不跨会话隔离，写授权跨会话保留。"
            "配额来自 Job Object，不是 SRT；没有 CPU 配额。"
        ),
    }
