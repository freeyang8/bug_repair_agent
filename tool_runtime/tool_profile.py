"""工具集 profile：控制额外工具是否注册，便于做工具数量控制变量实验。

默认 ``core`` 只保留原有 10 个工具，不改变既有行为。
可选组：
  - search   : Glob / Grep
  - notebook : NotebookEdit
  - todo     : TodoWrite
  - all      : 以上全部

示例：
  BUG_REPAIR_AGENT_TOOL_PROFILE=search,todo
"""
from __future__ import annotations

import os

PROFILE_ENV = "BUG_REPAIR_AGENT_TOOL_PROFILE"
DEFAULT_PROFILE = "core"
KNOWN_GROUPS = ("core", "search", "notebook", "todo", "all")


def parse_profile(raw: str | None = None) -> set[str]:
    value = raw if raw is not None else (os.environ.get(PROFILE_ENV) or DEFAULT_PROFILE)
    groups = {part.strip().lower() for part in str(value).split(",") if part.strip()}
    return groups or {DEFAULT_PROFILE}


def profile_enabled(group: str, raw: str | None = None) -> bool:
    groups = parse_profile(raw)
    return "all" in groups or group.lower() in groups
