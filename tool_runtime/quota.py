"""工具写入的磁盘配额闸门。

目标不是精确计费，而是防止一次错误写入把磁盘写满：
  - 单文件上限（默认 128 MiB）；
  - 写入后仍需保留的最小空闲空间（默认 64 MiB）。

会话消息、日志等内部写入不走这里，只约束模型可触发的文件写工具。
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

from .errors import ExecutionError

ENV_MAX_WRITE_BYTES = "BUG_REPAIR_AGENT_MAX_WRITE_BYTES"
ENV_MIN_FREE_BYTES = "BUG_REPAIR_AGENT_MIN_FREE_BYTES"

DEFAULT_MAX_WRITE_BYTES = 128 * 1024 * 1024
DEFAULT_MIN_FREE_BYTES = 64 * 1024 * 1024


def _positiveInt(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def checkWriteBudget(target, size: int) -> None:
    """在 atomic_write 之前调用；超限抛带错误码的 ExecutionError。"""
    limit = _positiveInt(ENV_MAX_WRITE_BYTES, DEFAULT_MAX_WRITE_BYTES)
    if size > limit:
        raise ExecutionError(
            f"Refusing to write {size} bytes to {target}: single-file limit is {limit} bytes.",
            code="too_large",
        )

    min_free = _positiveInt(ENV_MIN_FREE_BYTES, DEFAULT_MIN_FREE_BYTES)
    parent = Path(target).parent
    try:
        free = shutil.disk_usage(str(parent)).free
    except OSError:
        return
    if free - size < min_free:
        raise ExecutionError(
            f"Refusing to write {target}: only {free} bytes free, "
            f"the workspace reserves {min_free} bytes.",
            code="disk_full",
        )
