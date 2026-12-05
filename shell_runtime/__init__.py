"""Shell Runtime：Agent 的通用动作层。

分层：
  config    常量与环境变量
  classify  命令分类（纯函数，决定"只读/非只读"）
  output    缓冲 / 解码 / 截断
  process   发现 shell / 启动 / 杀进程树
  tasks     任务注册表
  manager   编排：执行、超时转后台、停止、翻页、通知

依赖方向：tool_runtime → shell_runtime → agent_logging。
本包**不** import tool_runtime / workspace；cwd 变更通过返回值报回去。
"""
from __future__ import annotations

import threading

from .classify import CommandAnalysis, classify, extractPaths, isReadOnlyTestRun, splitSegments
from .config import ShellConfig
from .manager import RunOutcome, ShellRuntime
from .output import OutputBuffer, decodeOutput, formatResult, stripAnsi
from .process import capabilities, discoverShell, pidAlive, scrubEnv, shellEnv
from .sandbox import (
    SANDBOX_MODES,
    SandboxConfig,
    SandboxMode,
    SandboxPolicy,
    findEntry,
    formatViolations,
    parseViolations,
    probe,
    renderSettings,
    resetProbeCache,
    resolveSrt,
    volumeFileSystem,
    wrapArgv,
    writeSettings,
    removeSettings,
)
from .tasks import ShellTask, TaskRegistry

__all__ = [
    "CommandAnalysis",
    "OutputBuffer",
    "SANDBOX_MODES",
    "SandboxConfig",
    "SandboxMode",
    "SandboxPolicy",
    "findEntry",
    "formatViolations",
    "parseViolations",
    "probe",
    "renderSettings",
    "resetProbeCache",
    "resolveSrt",
    "volumeFileSystem",
    "wrapArgv",
    "writeSettings",
    "removeSettings",
    "RunOutcome",
    "ShellConfig",
    "ShellRuntime",
    "ShellTask",
    "TaskRegistry",
    "capabilities",
    "classify",
    "decodeOutput",
    "discoverShell",
    "extractPaths",
    "formatResult",
    "getShellRuntime",
    "isReadOnlyTestRun",
    "pidAlive",
    "resetForTests",
    "scrubEnv",
    "setShellRuntime",
    "shellEnv",
    "splitSegments",
    "stripAnsi",
]

_lock = threading.RLock()
_runtime: ShellRuntime | None = None


def getShellRuntime() -> ShellRuntime:
    """进程级默认实例：多个 ToolRuntime 共享任务注册表（否则 TaskStop 找不到任务）。"""
    global _runtime
    with _lock:
        if _runtime is None:
            _runtime = ShellRuntime.fromEnv()
        return _runtime


def setShellRuntime(runtime: ShellRuntime | None) -> None:
    global _runtime
    with _lock:
        if _runtime is not None and _runtime is not runtime:
            try:
                _runtime.sweep()
            except Exception:
                pass
        _runtime = runtime


def resetForTests() -> None:
    global _runtime
    with _lock:
        if _runtime is not None:
            try:
                _runtime.resetForTests()
            except Exception:
                pass
        _runtime = None
