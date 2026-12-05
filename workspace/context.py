"""Workspace Context：一个会话（可选一个任务）当前的工作空间快照。

三件事必须分开表达，不能塞进同一个字段：
  cwd                         当前正在使用的工作目录（可切换）
  original_cwd                本次运行最初启动的目录（生命周期内不变）
  additional_working_directories  用户显式授权的追加目录

ToolContext 只是"一次工具调用手上的副本"，WorkspaceContext 才是权威来源。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Mapping

from .paths import canonical_path, expand_path

TRUST_STATUSES = ("trusted", "untrusted", "unknown")
DIRECTORY_SOURCES = ("cli", "user", "session")
SANDBOX_MODES = ("read-only", "workspace-write", "danger-full-access")


def _now() -> float:
    return time.time()


@dataclass(frozen=True)
class WorkspacePermissions:
    """工作空间相关的访问限制；与 workspace trust 是两件事。"""

    mode: str = "acceptEdits"
    block_writes_outside_working_directories: bool = False
    block_file_tool_reads_outside_working_directories: bool = False

    def to_dict(self) -> dict:
        return {
            "mode": self.mode,
            "blockWritesOutsideWorkingDirectories": self.block_writes_outside_working_directories,
            "blockFileToolReadsOutsideWorkingDirectories": (
                self.block_file_tool_reads_outside_working_directories
            ),
        }

    def replace(self, **changes) -> "WorkspacePermissions":
        return replace(self, **changes)

    @classmethod
    def from_dict(cls, data: Mapping | None) -> "WorkspacePermissions":
        data = dict(data or {})
        return cls(
            mode=str(data.get("mode") or "acceptEdits"),
            block_writes_outside_working_directories=bool(
                data.get(
                    "blockWritesOutsideWorkingDirectories",
                    data.get("block_writes_outside_working_directories", False),
                )
            ),
            block_file_tool_reads_outside_working_directories=bool(
                data.get(
                    "blockFileToolReadsOutsideWorkingDirectories",
                    data.get("block_file_tool_reads_outside_working_directories", False),
                )
            ),
        )


@dataclass(frozen=True)
class WorkspaceDirectoryEntry:
    """一条追加目录：保留用户输入、规范路径与授权来源，便于追溯。"""

    path: str
    canonical_path: str
    source: str = "user"
    added_at: float = field(default_factory=_now)

    def __post_init__(self) -> None:
        if self.source not in DIRECTORY_SOURCES:
            raise ValueError(f"unknown directory source: {self.source!r}")

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "canonicalPath": self.canonical_path,
            "source": self.source,
            "addedAt": self.added_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping) -> "WorkspaceDirectoryEntry":
        return cls(
            path=str(data.get("path") or ""),
            canonical_path=str(data.get("canonicalPath") or data.get("path") or ""),
            source=str(data.get("source") or "user"),
            added_at=float(data.get("addedAt") or _now()),
        )


@dataclass(frozen=True)
class WorkspaceContext:
    """不可变快照：任何变更都产生新对象，避免并发任务共享可变状态。"""

    session_id: str
    cwd: Path
    original_cwd: Path
    additional: tuple[WorkspaceDirectoryEntry, ...] = ()
    restricted: bool = False
    trust_status: str = "unknown"
    permissions: WorkspacePermissions = field(default_factory=WorkspacePermissions)
    task_id: str | None = None
    # 所属 WorkspaceRecord id；空串表示未分组
    workspace_id: str = ""
    # 沙箱模式：read-only / workspace-write / danger-full-access
    sandbox_mode: str = "workspace-write"
    # 仅运行时生效的额外写根；不落盘，resume/fork 后需要重新注册
    extra_writable_roots: tuple[Path, ...] = ()
    created_at: float = field(default_factory=_now)
    updated_at: float = field(default_factory=_now)

    def __post_init__(self) -> None:
        if self.trust_status not in TRUST_STATUSES:
            raise ValueError(f"unknown trust status: {self.trust_status!r}")
        if self.sandbox_mode not in SANDBOX_MODES:
            raise ValueError(f"unknown sandbox mode: {self.sandbox_mode!r}")
        object.__setattr__(self, "cwd", Path(self.cwd))
        object.__setattr__(self, "original_cwd", Path(self.original_cwd))
        object.__setattr__(
            self,
            "extra_writable_roots",
            tuple(expand_path(item) for item in self.extra_writable_roots),
        )

    # ---------------------------------------------------------- 视图

    def roots(self) -> tuple[Path, ...]:
        """工作根集合 = cwd + 追加目录（顺序稳定，cwd 永远在第一位）。"""
        return (self.cwd, *[Path(entry.canonical_path) for entry in self.additional])

    def write_roots(self) -> tuple[Path, ...]:
        """写根 = 工作根 + 运行时额外写根。"""
        return (*self.roots(), *self.extra_writable_roots)

    def root_strings(self) -> list[str]:
        return [str(root) for root in self.roots()]

    @property
    def additional_working_directories(self) -> dict[str, WorkspaceDirectoryEntry]:
        return {entry.canonical_path: entry for entry in self.additional}

    def directory_entries(self) -> list[dict]:
        return [entry.to_dict() for entry in self.additional]

    def replace(self, **changes) -> "WorkspaceContext":
        changes.setdefault("updated_at", _now())
        return replace(self, **changes)

    def with_cwd(self, path) -> "WorkspaceContext":
        return self.replace(cwd=expand_path(path, self.cwd))

    def with_permissions(self, **changes) -> "WorkspaceContext":
        return self.replace(permissions=self.permissions.replace(**changes))

    # ---------------------------------------------------------- 序列化

    def to_dict(self) -> dict:
        return {
            "schemaVersion": 1,
            "sessionId": self.session_id,
            "taskId": self.task_id,
            "cwd": str(self.cwd),
            "originalCwd": str(self.original_cwd),
            "workspaceId": self.workspace_id,
            "additionalWorkingDirectories": [entry.to_dict() for entry in self.additional],
            "restricted": self.restricted,
            "trustStatus": self.trust_status,
            "sandboxMode": self.sandbox_mode,
            "permissions": self.permissions.to_dict(),
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping) -> "WorkspaceContext":
        """恢复时不做安全检查（目录可能已被删除），由 Manager 负责校验与降级。"""
        cwd = expand_path(data.get("cwd"))
        original = expand_path(data.get("originalCwd") or cwd)
        entries = tuple(
            WorkspaceDirectoryEntry.from_dict(item)
            for item in (data.get("additionalWorkingDirectories") or [])
            if isinstance(item, Mapping)
        )
        return cls(
            session_id=str(data.get("sessionId") or ""),
            cwd=cwd,
            original_cwd=original,
            additional=entries,
            restricted=bool(data.get("restricted", False)),
            trust_status=str(data.get("trustStatus") or "unknown"),
            permissions=WorkspacePermissions.from_dict(data.get("permissions")),
            task_id=data.get("taskId"),
            workspace_id=str(data.get("workspaceId") or ""),
            sandbox_mode=str(data.get("sandboxMode") or "workspace-write"),
            created_at=float(data.get("createdAt") or _now()),
            updated_at=float(data.get("updatedAt") or _now()),
        )


def directory_entry(path, *, source: str = "user") -> WorkspaceDirectoryEntry:
    """把用户输入变成一条追加目录记录（不做存在性校验）。"""
    absolute = expand_path(path)
    return WorkspaceDirectoryEntry(
        path=str(absolute),
        canonical_path=str(canonical_path(absolute)),
        source=source,
    )
