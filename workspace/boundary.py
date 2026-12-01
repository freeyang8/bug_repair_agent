"""Workspace 边界与敏感路径：路径是否能进、进了之后是否还不该碰。

两件事分开判：
  1. 边界：目标是否落在工作根集合内（不是字符串前缀，而是 realpath + 分隔符）
  2. 敏感：即使落在工作根内，Agent 自己的状态目录、会话文件、凭据也必须拒绝

判定结果带上具体原因，拒绝时能直接回答"为什么读不了/写不了"。
"""
from __future__ import annotations

import fnmatch
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

from .paths import (
    canonical_path,
    display_path,
    is_within,
    normalize_for_match,
    relative_to_roots,
    spellings_contained,
)

# Agent 自身状态、凭据、版本库内部状态：无论权限模式如何都拒绝
DEFAULT_SENSITIVE_PATTERNS: tuple[str, ...] = (
    "**/.ssh/**",
    "**/.aws/**",
    "**/.gnupg/**",
    "**/.kube/config",
    "**/id_rsa",
    "**/id_ed25519",
    "**/.netrc",
    "**/credentials.json",
    "**/.env",
    "**/.env.*",
    "**/.bug_repair_agent",
    "**/.bug_repair_agent/**",
)

READ_HINT = (
    "The path is outside the working directories. "
    "Ask the user to add this directory with /add-dir."
)
WRITE_HINT = (
    "The path is outside the working directories. "
    "Ask the user to add this directory with /add-dir."
)


def _home() -> Path:
    raw = (os.environ.get("BUG_REPAIR_AGENT_HOME") or "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".bug_repair_agent"


def _sessions_dir() -> Path | None:
    try:
        from session_store import SESSIONS_DIR

        return Path(SESSIONS_DIR)
    except Exception:
        return None


def dynamicSensitivePatterns() -> tuple[str, ...]:
    """运行时才知道的敏感目录：日志/成本/审计根、会话文件目录。

    这些路径随 BUG_REPAIR_AGENT_HOME 与 SESSIONS_DIR 变化，不能写成常量。
    """
    patterns: list[str] = []
    home = _home()
    if str(home):
        text = str(home).replace("\\", "/")
        # 目录本身与目录下的一切都要拒绝（不能靠 /add-dir 把状态目录加进工作根）
        patterns.append(text.lower() if os.name == "nt" else text)
        patterns.append((text + "/**").lower() if os.name == "nt" else text + "/**")
    sessions = _sessions_dir()
    if sessions is not None:
        text = str(sessions).replace("\\", "/")
        patterns.append(text.lower() if os.name == "nt" else text)
        patterns.append((text + "/**").lower() if os.name == "nt" else text + "/**")
    return tuple(patterns)


def matchesSensitive(path, patterns: Iterable[str]) -> bool:
    """原始路径、规范化路径、真实路径、相对路径、文件名都要参与匹配。

    只匹配用户输入是不够的：`link -> ~/.ssh/id_rsa` 的表面路径完全正常。
    """
    candidates = [normalize_for_match(path)]
    raw = str(path).replace("\\", "/")
    candidates.append(raw.lower() if os.name == "nt" else raw)
    canonical = str(canonical_path(path)).replace("\\", "/")
    candidates.append(canonical.lower() if os.name == "nt" else canonical)
    candidates.append(os.path.basename(canonical).lower() if os.name == "nt" else os.path.basename(canonical))

    for pattern in patterns or ():
        normalized = str(pattern).replace("\\", "/")
        if os.name == "nt":
            normalized = normalized.lower()
        if any(fnmatch.fnmatch(candidate, normalized) for candidate in candidates):
            return True
    return False


def sensitiveReason(path, patterns: Iterable[str]) -> str | None:
    return "sensitive_path" if matchesSensitive(path, patterns) else None


@dataclass(frozen=True)
class BoundaryResult:
    """一次边界判定的完整解释，可直接进审计日志。"""

    path: Path
    canonical: Path
    access: str
    inside: bool
    root: Path | None = None
    reason: str = ""
    message: str | None = None

    def to_dict(self) -> dict:
        return {
            "requestedPath": str(self.path),
            "canonicalPath": str(self.canonical),
            "access": self.access,
            "inside": self.inside,
            "workspaceRoot": str(self.root) if self.root else None,
            "reason": self.reason,
        }


def checkBoundary(path, roots: Sequence, *, access: str = "read") -> BoundaryResult:
    """判定路径是否位于工作根集合内。

    所有拼写都要落在某个根内：符号链接的表面路径可能在根内、真实路径在根外。
    """
    target = Path(path)
    canonical = canonical_path(target)
    if not roots:
        return BoundaryResult(
            path=target,
            canonical=canonical,
            access=access,
            inside=False,
            reason="no_working_directories",
            message=f"{target} is outside the working directories (none configured). "
            + (WRITE_HINT if access == "write" else READ_HINT),
        )

    if spellings_contained(target, roots):
        root = next(
            (Path(canonical_path(item)) for item in roots if is_within(target, (item,))),
            None,
        )
        return BoundaryResult(
            path=target,
            canonical=canonical,
            access=access,
            inside=True,
            root=root,
            reason="inside_working_directory",
        )

    hint = WRITE_HINT if access == "write" else READ_HINT
    return BoundaryResult(
        path=target,
        canonical=canonical,
        access=access,
        inside=False,
        reason="outside_working_directory",
        message=f"{display_path(target, roots)} is outside the working directories. {hint}",
    )
