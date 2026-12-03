"""Sandbox：策略渲染 + srt 包裹 + 违规解析（纯函数为主，便于离线测试）。

依赖方向：tool_runtime → shell_runtime → agent_logging。
本模块只认识 `SandboxPolicy` 这个纯数据与文件系统路径，**不** import tool_runtime / workspace。

安全边界说明（必须如实）：
  - 沙箱只包 Bash 拉起的子进程；agent 主进程与 Read/Write/Edit 不在沙箱内
  - Windows 后端是 alpha，机制 = WFP 出口围栏 + 写受限令牌 + 显式 NTFS ACL
  - 没有来自 SRT 的资源配额（Job Object 配额另算）
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal

SandboxMode = Literal["off", "available", "required"]
SANDBOX_MODES: tuple[str, ...] = ("off", "available", "required")

DEFAULT_ALLOWED_DOMAINS: tuple[str, ...] = (
    "pypi.org",
    "*.pypi.org",
    "files.pythonhosted.org",
    "registry.npmjs.org",
    "*.npmjs.org",
    "github.com",
    "*.github.com",
    "codeload.github.com",
    "raw.githubusercontent.com",
    "objects.githubusercontent.com",
    "gitlab.com",
    "*.gitlab.com",
    "huggingface.co",
    "*.huggingface.co",
)

VIOLATION_RE = re.compile(
    r"<sandbox_violations>(.*?)</sandbox_violations>", re.DOTALL | re.IGNORECASE
)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SHELL_SHIM_SUFFIXES = (".cmd", ".bat", ".ps1")

PROBE_TTL_SECONDS = 60.0
_probe_cache: dict[str, tuple[float, dict]] = {}
_probe_lock = threading.Lock()


# ---------------------------------------------------------------- 配置


@dataclass(frozen=True)
class SandboxConfig:
    mode: SandboxMode = "available"
    allowed_domains: tuple[str, ...] = DEFAULT_ALLOWED_DOMAINS
    node: str | None = None
    entry: str | None = None
    scratch_root: str | None = None
    max_memory_mb: int = 2048
    max_processes: int = 256

    def replace(self, **changes) -> "SandboxConfig":
        return replace(self, **changes)

    @classmethod
    def fromEnv(cls) -> "SandboxConfig":
        default = cls()
        raw_mode = (os.environ.get("BUG_REPAIR_AGENT_SANDBOX") or "").strip().lower()
        mode: SandboxMode = raw_mode if raw_mode in SANDBOX_MODES else default.mode  # type: ignore[assignment]
        domains = default.allowed_domains
        raw_domains = (os.environ.get("BUG_REPAIR_AGENT_SANDBOX_ALLOWED_DOMAINS") or "").strip()
        if raw_domains:
            domains = tuple(item.strip() for item in raw_domains.split(",") if item.strip())
        return cls(
            mode=mode,
            allowed_domains=domains,
            node=(os.environ.get("BUG_REPAIR_AGENT_SANDBOX_NODE") or "").strip() or None,
            entry=(os.environ.get("BUG_REPAIR_AGENT_SANDBOX_ENTRY") or "").strip() or None,
            scratch_root=(os.environ.get("BUG_REPAIR_AGENT_SANDBOX_SCRATCH") or "").strip() or None,
            max_memory_mb=_int_env("BUG_REPAIR_AGENT_SHELL_MAX_MEMORY_MB", default.max_memory_mb),
            max_processes=_int_env("BUG_REPAIR_AGENT_SHELL_MAX_PROCESSES", default.max_processes),
        )


def _int_env(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return max(0, int(float(raw)))
    except ValueError:
        return default


# ---------------------------------------------------------------- 策略


@dataclass(frozen=True)
class SandboxPolicy:
    """一次命令的沙箱策略。路径一律是字面绝对路径。"""

    roots: tuple[str, ...] = ()
    deny_write: tuple[str, ...] = ()
    deny_read: tuple[str, ...] = ()
    allow_read: tuple[str, ...] = ()
    allowed_domains: tuple[str, ...] = ()
    scratch_dir: str | None = None
    safe_directories: tuple[str, ...] = ()
    allow_git_config: bool = False
    extra_env: dict = field(default_factory=dict)

    def normalized(self) -> "SandboxPolicy":
        def norm(items) -> tuple[str, ...]:
            seen: list[str] = []
            for item in items:
                if not item:
                    continue
                absolute = os.path.abspath(str(item))
                if absolute not in seen:
                    seen.append(absolute)
            return tuple(seen)

        return replace(
            self,
            roots=norm(self.roots),
            deny_write=norm(self.deny_write),
            deny_read=norm(self.deny_read),
            allow_read=norm(self.allow_read),
            safe_directories=norm(self.safe_directories),
            scratch_dir=os.path.abspath(self.scratch_dir) if self.scratch_dir else None,
        )


GIT_HOOKS = os.path.join(".git", "hooks")
GIT_CONFIG = os.path.join(".git", "config")


def renderSettings(policy: SandboxPolicy) -> dict:
    """把策略渲染成 srt 的 settings JSON。

    denyWrite 永远包含每个 root 下的 `.git/hooks`（防「改 hook 再等一次提交」）；
    `allow_git_config=True` 时放开 `.git/config`。
    `allowRead` 用于把 scratch 从 `denyRead` 里放行出来（SRT 里 allowRead 优先）。
    """
    policy = policy.normalized()
    allow_write: list[str] = list(policy.roots)
    if policy.scratch_dir:
        allow_write.append(policy.scratch_dir)

    deny_write: list[str] = []
    for root in policy.roots:
        deny_write.append(os.path.join(root, GIT_HOOKS))
        if not policy.allow_git_config:
            deny_write.append(os.path.join(root, GIT_CONFIG))
    deny_write.extend(policy.deny_write)

    # srt 0.0.83 的 schema：filesystem 的 denyRead / allowWrite / denyWrite 与
    # network 的 allowedDomains / deniedDomains 都是必填数组；缺一项直接拒绝运行。
    filesystem = {
        "allowWrite": _dedupe(allow_write),
        "denyWrite": _dedupe(deny_write),
        "denyRead": _dedupe(policy.deny_read),
        "allowRead": _dedupe(
            list(policy.allow_read) + ([policy.scratch_dir] if policy.scratch_dir else [])
        ),
    }

    settings: dict = {
        "network": {
            "allowedDomains": _dedupe(policy.allowed_domains),
            "deniedDomains": [],
            "strictAllowlist": True,
        },
        "filesystem": filesystem,
    }
    if policy.safe_directories:
        settings["git"] = {"safeDirectories": _dedupe(policy.safe_directories)}
    return settings


def _dedupe(items) -> list[str]:
    seen: list[str] = []
    for item in items:
        if not item:
            continue
        text = str(item)
        if text not in seen:
            seen.append(text)
    return seen


def settingsPath(home: str | os.PathLike, session_id: str, nonce: str) -> Path:
    safe_session = re.sub(r"[^A-Za-z0-9_.-]", "-", str(session_id or "unknown"))[:64]
    return Path(home) / "sandbox" / safe_session / f"settings-{nonce}.json"


def writeSettings(policy: SandboxPolicy, home: str | os.PathLike, session_id: str, nonce: str) -> Path:
    """原子写：srt 对「存在但不合法」的文件会直接报错，不能留半截 JSON。"""
    target = settingsPath(home, session_id, nonce)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(renderSettings(policy), ensure_ascii=False, indent=2)
    handle, temp = tempfile.mkstemp(dir=str(target.parent), prefix=".settings-", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, target)
    except Exception:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    return target


def removeSettings(path: str | os.PathLike | None) -> bool:
    if not path:
        return False
    try:
        os.unlink(str(path))
        return True
    except OSError:
        return False


# ---------------------------------------------------------------- 包裹


def wrapArgv(argv: list[str], settings_path: str | os.PathLike, *, node: str, entry: str) -> list[str]:
    """`[node, entry, --settings, p, --] + argv`。

    注意：Windows 上 srt 会把 `--` 之后的 argv 用空格拼成**一个字符串**再交给
    `cmd /d /s /c`，含空格的 token 会被打碎。真正可用的形态是
    `-c "<shell> <script>"`，见 `buildSandboxArgv`。本函数保留给测试与 POSIX 使用。

    绝不返回 `.cmd` / `.bat` / `.ps1`：经 cmd.exe 会展开参数，
    模型命令里的引号与 `&` 能在沙箱之外注入（BatBadBut）。
    """
    for item in (node, entry):
        if str(item).lower().endswith(_SHELL_SHIM_SUFFIXES):
            raise ValueError(f"refusing to run a shell shim as the sandbox wrapper: {item}")
    return [str(node), str(entry), "--settings", str(settings_path), "--", *[str(a) for a in argv]]


class SandboxPathError(Exception):
    """路径含空格或缺失，无法安全地交给 `cmd /d /s /c`。"""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(reason if not detail else f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


def writeCommandScript(text: str, scratch_dir: str | os.PathLike, nonce: str) -> Path:
    """把要执行的脚本落到 scratch（沙箱可读），命令行里只出现路径。"""
    target_dir = Path(scratch_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"cmd-{nonce}.sh"
    target.write_text(text, encoding="utf-8", newline="\n")
    return target


def buildSandboxArgv(
    prefix: list[str],
    settings_path: str | os.PathLike,
    shell_path: str | os.PathLike,
    script_path: str | os.PathLike,
) -> list[str]:
    """Windows 上唯一实测可用的包裹形态：`... -c "<shell> <script>"`。

    - `-c` 表示"命令串原样交给 shell"，不额外转义
    - 两个路径都必须不含空格、用反斜杠：`cmd /d /s /c` 会按空格切分，
      含空格的路径会被撕开（`C:\\Program Files\\...` 直接报 "文件名、目录名或卷标语法不正确"）
    """
    shell = str(shell_path)
    script = str(script_path).replace("/", os.sep)
    for label, value in (("shell", shell), ("script", script)):
        if not value:
            raise SandboxPathError("empty_path", label)
        if " " in value:
            raise SandboxPathError("path_has_space", f"{label}={value}")
    shell = shell.replace("/", os.sep) if os.name == "nt" else shell
    return [*prefix, "--settings", str(settings_path), "-c", f"{shell} {script}"]


def removeCommandScript(path: str | os.PathLike | None) -> bool:
    if not path:
        return False
    try:
        os.unlink(str(path))
        return True
    except OSError:
        return False


# ---------------------------------------------------------------- 违规


def parseViolations(stderr: str) -> list[str]:
    """从 `<sandbox_violations>` 块逐行提取，去控制字符，每条截 500 字符。"""
    if not stderr:
        return []
    found: list[str] = []
    for block in VIOLATION_RE.findall(stderr):
        for line in block.splitlines():
            text = _CONTROL_RE.sub("", line).strip(" \t-*")
            if text and text not in found:
                found.append(text[:500])
    return found


PROXY_DENY_HINTS = ("host is not on the allow list", "blocked-by-sandbox-runtime")


def detectProxyDenial(text: str) -> str | None:
    """代理层拒绝不走 <sandbox_violations>，只返回 403，需要在客户端输出里认出来。"""
    lowered = (text or "").lower()
    if any(hint in lowered for hint in PROXY_DENY_HINTS):
        return "deny network-outbound (blocked by sandbox proxy allowlist)"
    return None


PROXY_DENY_HINTS = ("host is not on the allow list", "blocked-by-sandbox-runtime")


def detectProxyDenial(text: str) -> str | None:
    """代理层拒绝不走 <sandbox_violations>，只返回 403，需要在客户端输出里认出来。"""
    lowered = (text or "").lower()
    if any(hint in lowered for hint in PROXY_DENY_HINTS):
        return "deny network-outbound (blocked by sandbox proxy allowlist)"
    return None


def formatViolations(violations: list[str]) -> str:
    if not violations:
        return ""
    joined = "; ".join(violations[:5])
    more = f" (+{len(violations) - 5} more)" if len(violations) > 5 else ""
    return (
        f"[sandbox] {len(violations)} violation(s): {joined}{more}\n"
        "Commands run in a sandbox: writes are limited to the working directories; "
        "network is limited to the allowed domains."
    )


# ---------------------------------------------------------------- 定位与探测


def _packageEntry(package_dir: Path) -> str | None:
    manifest = package_dir / "package.json"
    if not manifest.exists():
        return None
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    bin_field = data.get("bin")
    relative = bin_field.get("srt") if isinstance(bin_field, dict) else bin_field
    if not relative:
        return None
    entry = package_dir / str(relative)
    return str(entry) if entry.exists() else None


def _npmRootGlobal() -> str | None:
    npm = shutil.which("npm")
    if not npm:
        return None
    try:
        out = subprocess.run(
            [npm, "root", "-g"], capture_output=True, text=True, timeout=20,
            encoding="utf-8", errors="replace",
        )
        text = (out.stdout or "").strip().splitlines()
        return text[-1].strip() if text else None
    except Exception:
        return None


def findEntry(config: SandboxConfig | None = None) -> str | None:
    """显式配置 → 项目内安装 → 全局 npm 目录。返回的是 .js 入口，不是 shim。"""
    config = config or SandboxConfig()
    if config.entry:
        candidate = Path(config.entry)
        if candidate.exists() and candidate.suffix.lower() not in _SHELL_SHIM_SUFFIXES:
            return str(candidate)

    relative = Path("node_modules/@anthropic-ai/sandbox-runtime")
    project_roots = [Path.cwd(), Path(__file__).resolve().parent.parent]
    for base in project_roots:
        for parent in (base, base / ".sandbox-runtime"):
            found = _packageEntry(parent / relative)
            if found:
                return found

    npm_root = _npmRootGlobal()
    if npm_root:
        found = _packageEntry(Path(npm_root) / "@anthropic-ai/sandbox-runtime")
        if found:
            return found
    return None


def resolveSrt(config: SandboxConfig | None = None) -> tuple[list[str] | None, str | None]:
    """返回 (argv 前缀, 失败原因)。失败原因要能直接告诉模型。"""
    config = config or SandboxConfig()
    node = config.node or shutil.which("node")
    if not node:
        return None, "node_not_found"
    entry = findEntry(config)
    if not entry:
        return None, "srt_not_installed"
    return [str(node), str(entry)], None


def _cacheKey(config: SandboxConfig) -> str:
    return f"{config.node}|{config.entry}|{sys.platform}"


def probe(config: SandboxConfig | None = None, *, force: bool = False) -> dict:
    """探测沙箱是否真的可用（缓存 60 s）。运行一条 `echo` 是最便宜的「等价探测」。"""
    config = config or SandboxConfig()
    key = _cacheKey(config)
    now = time.time()
    with _probe_lock:
        cached = _probe_cache.get(key)
        if cached and not force and now - cached[0] < PROBE_TTL_SECONDS:
            return dict(cached[1])

    prefix, reason = resolveSrt(config)
    result: dict = {
        "available": False,
        "egressFence": False,
        "allowLocalBinding": None,
        "version": None,
        "reason": reason,
        "mechanism": "srt-win" if sys.platform == "win32" else "srt",
    }
    if prefix is not None:
        try:
            version = subprocess.run(
                [*prefix, "--version"], capture_output=True, text=True, timeout=20,
                encoding="utf-8", errors="replace",
            )
            text = (version.stdout or "").strip().splitlines()
            result["version"] = text[0] if text else None
        except Exception:
            pass
        try:
            run = subprocess.run(
                [*prefix, "echo", "srt-probe"], capture_output=True, text=True, timeout=30,
                encoding="utf-8", errors="replace",
            )
            stderr = run.stderr or ""
            if run.returncode == 0 and "srt-probe" in (run.stdout or ""):
                result.update({"available": True, "egressFence": True, "reason": None})
            elif "not provisioned" in stderr or "not available" in stderr.lower():
                result["reason"] = "not_provisioned"
            else:
                result["reason"] = (stderr.strip().splitlines() or ["probe_failed"])[0][:200]
        except Exception as exc:  # noqa: BLE001
            result["reason"] = f"{type(exc).__name__}: {exc}"[:200]

    with _probe_lock:
        _probe_cache[key] = (now, dict(result))
    return result


def resetProbeCache() -> None:
    with _probe_lock:
        _probe_cache.clear()


def volumeFileSystem(path: str | os.PathLike) -> str | None:
    """探测卷类型：srt-win 的 ACL 方案只在 NTFS 上成立。"""
    target = str(path)
    if sys.platform != "win32":
        return "posix"
    try:
        import ctypes
        from ctypes import wintypes

        drive = os.path.splitdrive(os.path.abspath(target))[0] + "\\"
        buffer = ctypes.create_unicode_buffer(261)
        ok = ctypes.windll.kernel32.GetVolumeInformationW(
            wintypes.LPCWSTR(drive), None, 0, None, None, None, buffer, 261
        )
        return buffer.value if ok else None
    except Exception:
        return None
