"""OS Sandbox 适配层：应用层权限之外的系统级兜底。

现实情况（必须诚实）：本项目的文件工具在**当前进程内**用 Python 直接读写，
没有把工具执行放进子进程。因此：

  - Linux 的 bwrap、macOS 的 sandbox-exec 需要"启动一个被沙箱包裹的子进程"才能生效，
    在当前架构下**没有可用实现**；
  - Windows 也没有接入 AppContainer / Job Object。

所以默认适配器是 `NullSandbox`：`available=False`，不做任何拦截，也不假装做了。
接口保留完整，将来把工具执行改成子进程（或接入容器）时，只需要实现一个新的适配器，
Workspace Roots 直接作为可读写目录传入。

`SandboxViolation.code == "sandbox_violation"`，与工具错误码一致，会原样返回给模型。
"""
from __future__ import annotations

import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, Sequence


class SandboxViolation(Exception):
    """系统层拒绝：应用层放行也不能执行。"""

    code = "sandbox_violation"

    def __init__(self, message: str, *, path=None, access: str | None = None):
        super().__init__(message)
        self.message = str(message)
        self.path = str(path) if path is not None else None
        self.access = access


@dataclass(frozen=True)
class SandboxCapabilities:
    platform: str
    available: bool
    mechanism: str
    restrict_reads: bool
    restrict_writes: bool
    notes: str

    def to_dict(self) -> dict:
        return {
            "platform": self.platform,
            "available": self.available,
            "mechanism": self.mechanism,
            "restrictReads": self.restrict_reads,
            "restrictWrites": self.restrict_writes,
            "notes": self.notes,
        }


class SandboxAdapter(Protocol):
    def capabilities(self) -> SandboxCapabilities: ...

    def check(self, path, access: str) -> None: ...


class NullSandbox:
    """没有系统级沙箱：只报告能力，不拦截。"""

    def __init__(self, notes: str | None = None) -> None:
        self._notes = notes

    def capabilities(self) -> SandboxCapabilities:
        platform = sys.platform
        notes = self._notes or (
            "文件工具（Read / Write / Edit）在当前进程内直接读写，没有 OS 沙箱。"
            "Bash 拉起的子进程在 Windows 上经 srt-win 沙箱（WFP 出口围栏 + 受限令牌 + NTFS ACL）；"
            "Linux / macOS 未实现。"
            "对文件工具而言，应用层 Workspace 边界与权限规则仍是唯一防线。"
        )
        return SandboxCapabilities(
            platform=platform,
            available=False,
            mechanism="none",
            restrict_reads=False,
            restrict_writes=False,
            notes=notes,
        )

    def check(self, path, access: str) -> None:
        return None


_lock = threading.RLock()
_adapter: SandboxAdapter = NullSandbox()


def setSandbox(adapter: SandboxAdapter | None) -> None:
    """注入适配器（测试或将来接入容器时使用）。"""
    global _adapter
    with _lock:
        _adapter = adapter or NullSandbox()


def getSandbox() -> SandboxAdapter:
    with _lock:
        return _adapter


def capabilities() -> SandboxCapabilities:
    return getSandbox().capabilities()


def checkAccess(path, access: str) -> None:
    """在执行前调用：适配器抛出 SandboxViolation 就中止。"""
    getSandbox().check(path, access)


def sandboxPlan(roots: Sequence) -> dict:
    """把 Workspace Roots 映射成沙箱配置（供将来的适配器使用）。"""
    return {
        "readableRoots": [str(Path(item)) for item in roots],
        "writableRoots": [str(Path(item)) for item in roots],
        "capabilities": capabilities().to_dict(),
    }


def _resetSandboxForTests() -> None:
    setSandbox(None)
