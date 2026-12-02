"""Shell Runtime 配置：所有常量集中在这里，import 时不做 IO。"""
from __future__ import annotations

import os
from dataclasses import dataclass, replace

TRUE_VALUES = {"1", "true", "yes", "on"}


def _int_env(name: str, default: int, *, minimum: int = 0) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(float(raw)))
    except ValueError:
        return default


def _flag(name: str, default: bool = True) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw in TRUE_VALUES


@dataclass(frozen=True)
class ShellConfig:
    """命令执行的边界参数。默认值来自参考实现的实测取值。"""

    shell: str | None = None
    enabled: bool = True
    default_timeout_ms: int = 120_000
    max_timeout_ms: int = 600_000
    auto_background_timeout_ms: int = 120_000
    kill_grace_ms: int = 2_000
    output_max_chars: int = 30_000
    output_head_ratio: float = 0.6
    output_file_cap: int = 10 * 1024 * 1024
    output_head_bytes: int = 64 * 1024
    output_tail_bytes: int = 64 * 1024
    approval_timeout_ms: int = 300_000

    def replace(self, **changes) -> "ShellConfig":
        return replace(self, **changes)

    def clamp_timeout(self, timeout_ms: int | None) -> int:
        """把调用方给的超时夹到 [1, max]；None 用默认值。"""
        value = self.default_timeout_ms if timeout_ms is None else int(timeout_ms)
        return max(1, min(value, self.max_timeout_ms))

    @classmethod
    def fromEnv(cls) -> "ShellConfig":
        default = cls()
        shell = (os.environ.get("BUG_REPAIR_AGENT_SHELL") or "").strip() or None
        default_timeout = _int_env(
            "BUG_REPAIR_AGENT_SHELL_DEFAULT_TIMEOUT_MS", default.default_timeout_ms, minimum=1
        )
        max_timeout = _int_env(
            "BUG_REPAIR_AGENT_SHELL_MAX_TIMEOUT_MS", default.max_timeout_ms, minimum=default_timeout
        )
        auto_background = _int_env(
            "BUG_REPAIR_AGENT_SHELL_AUTO_BACKGROUND_TIMEOUT_MS",
            default.auto_background_timeout_ms,
            minimum=2_000,
        )
        output_max = _int_env(
            "BUG_REPAIR_AGENT_SHELL_OUTPUT_MAX_CHARS", default.output_max_chars, minimum=1_000
        )
        return cls(
            shell=shell,
            enabled=_flag("BUG_REPAIR_AGENT_SHELL_ENABLED", True),
            default_timeout_ms=default_timeout,
            max_timeout_ms=max_timeout,
            auto_background_timeout_ms=auto_background,
            output_max_chars=output_max,
        )
