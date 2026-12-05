"""从 ToolContext / Workspace 生成一次命令的沙箱策略。

这里**允许** import workspace（沙箱策略需要工作根与敏感路径定义）；
`shell_runtime` 本身仍然不认识 workspace。

策略依据 P0 实测收敛（见 `执行计划_Windows 沙箱.md`）：
  - `denyRead` 在 profile 内会挂死、在 write root 外会 acl 失败
    → 只对 **write root 内部** 的敏感文件做 denyRead/denyWrite
  - profile 级凭据目录由 `windows-install` 的 profile 授权兜底（实测 .ssh/.aws 均 denied）
  - scratch 放 `<home>/sandbox/<sid>/scratch`，用 allowRead 放行（实测可读）
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable

from shell_runtime.sandbox import (
    DEFAULT_ALLOWED_DOMAINS,
    SandboxPolicy,
)
from workspace.boundary import DEFAULT_SENSITIVE_PATTERNS  # noqa: F401  (口径来源，供文档对照)

# root 内部永远拒绝写入的路径（相对 root）
FORCED_DENY_WRITE = (".git/hooks", ".git/config")
# root 内部需要同时拒绝读的文件名前缀
SENSITIVE_NAMES = (".env",)


def agentHome() -> Path:
    raw = (os.environ.get("BUG_REPAIR_AGENT_HOME") or "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".bug_repair_agent"


def sessionsDir() -> Path:
    try:
        import session_store

        return Path(session_store.SESSIONS_DIR)
    except Exception:  # noqa: BLE001 - 拿不到就退化成 <home>/sessions
        return agentHome() / "sessions"


def _sensitiveFilesIn(root: Path) -> list[str]:
    """root 下的 .env / .env.* —— 字面路径，不用 glob（Windows 上 srt 的 glob 行为未验证）。"""
    found: list[str] = []
    for name in SENSITIVE_NAMES:
        candidate = root / name
        if candidate.exists():
            found.append(str(candidate))
        for extra in root.glob(f"{name}.*"):
            if extra.is_file():
                found.append(str(extra))
    return found


def policyFromContext(
    context,
    *,
    allowed_domains: Iterable[str] = (),
    allow_git_config: bool = False,
    extra_deny_read: Iterable[str] = (),
    include_default_deny: bool = True,
) -> SandboxPolicy:
    """按当前会话的工作根生成策略。roots 之外的东西不写进策略（写了会 acl 失败）。"""
    write_roots = context.write_roots() if hasattr(context, "write_roots") else context.roots()
    roots = [Path(item).expanduser().absolute() for item in write_roots]
    session_id = str(getattr(context, "session_id", None) or "adhoc")
    scratch = agentHome() / "sandbox" / session_id / "scratch"
    scratch.mkdir(parents=True, exist_ok=True)

    deny_write: list[str] = []
    deny_read: list[str] = []
    for root in roots:
        for relative in FORCED_DENY_WRITE:
            if relative == ".git/config" and allow_git_config:
                continue
            candidate = root / relative
            if candidate.exists():
                deny_write.append(str(candidate))
        sensitive = _sensitiveFilesIn(root)
        deny_write.extend(sensitive)
        deny_read.extend(sensitive)
        agent_state = root / ".bug_repair_agent"
        if agent_state.exists():
            deny_write.append(str(agent_state))
            deny_read.append(str(agent_state))

    if include_default_deny:
        deny_read.extend(str(item) for item in extra_deny_read)

    domains = list(DEFAULT_ALLOWED_DOMAINS)
    for item in allowed_domains:
        text = str(item).strip()
        if text and text not in domains:
            domains.append(text)

    return SandboxPolicy(
        roots=tuple(str(item) for item in roots),
        scratch_dir=str(scratch),
        deny_write=tuple(deny_write),
        deny_read=tuple(deny_read),
        allow_read=(str(scratch),),
        allowed_domains=tuple(domains),
        safe_directories=tuple(str(item) for item in roots),
        allow_git_config=allow_git_config,
    )


def policyForRoots(
    roots: Iterable[str | os.PathLike],
    *,
    allowed_domains: Iterable[str] = (),
    session_id: str = "adhoc",
) -> SandboxPolicy:
    """给验收脚本用：只有 roots，没有 ToolContext。"""

    class _Ctx:
        def __init__(self, items):
            self._roots = tuple(Path(item).expanduser().absolute() for item in items)
            self.session_id = session_id

        def roots(self):
            return self._roots

    return policyFromContext(_Ctx(roots), allowed_domains=allowed_domains)


def validateDomains(entries: Iterable[str]) -> tuple[list[str], str | None]:
    """`host` / `host:port` / `*.host`，最多 20 条。返回 (合法项, 错误原因)。"""
    cleaned: list[str] = []
    for raw in entries or ():
        text = str(raw).strip()
        if not text:
            continue
        if len(text) > 253:
            return [], f"domain too long: {text[:40]}"
        host = text[2:] if text.startswith("*.") else text
        if ":" in host:
            host, _, port = host.partition(":")
            if not port.isdigit() or not (1 <= int(port) <= 65535):
                return [], f"bad port in: {text}"
        if not host or any(ch in host for ch in " /*?[]"):
            return [], f"bad domain: {text}"
        if text not in cleaned:
            cleaned.append(text)
    if len(cleaned) > 20:
        return [], "at most 20 domains per call"
    return cleaned, None
