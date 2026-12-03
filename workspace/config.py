"""启动期配置：把 CLI 参数/环境变量收敛成 WorkspaceDefaults。

为什么走环境变量：`uvicorn.run("server:api")` 是按字符串再导入一次模块，
用进程内全局变量传递启动参数会在 reload / 子进程场景下丢值；
环境变量在两种启动方式下行为一致，也方便测试 monkeypatch。
"""
from __future__ import annotations

import os
from pathlib import Path

from .paths import expand_path

TRUTHY = {"1", "true", "yes", "on"}

ENV_CWD = "BUG_REPAIR_AGENT_CWD"
ENV_ORIGINAL_CWD = "BUG_REPAIR_AGENT_ORIGINAL_CWD"
ENV_RESTRICTED = "BUG_REPAIR_AGENT_RESTRICTED"
ENV_ADD_DIRS = "BUG_REPAIR_AGENT_ADD_DIRS"
ENV_PERMISSION_MODE = "BUG_REPAIR_AGENT_PERMISSION_MODE"
ENV_TRUST = "BUG_REPAIR_AGENT_TRUST"
ENV_BLOCK_READS = "BUG_REPAIR_AGENT_BLOCK_READS_OUTSIDE"
ENV_BLOCK_WRITES = "BUG_REPAIR_AGENT_BLOCK_WRITES_OUTSIDE"
# 命令行规则：JSON 数组，元素为 {"behavior": "...", "rule": "..."} 或纯字符串（按 allow）
ENV_RULES_CLI = "BUG_REPAIR_AGENT_RULES_CLI"
# bypassPermissions 的额外开关：默认关，只能由 --dangerously-skip-permissions 打开
ENV_ALLOW_BYPASS = "BUG_REPAIR_AGENT_ALLOW_BYPASS"


def truthy(value) -> bool:
    if value is None:
        return False
    return str(value).strip().lower() in TRUTHY


def envList(name: str) -> list[str]:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return []
    return [item for item in raw.split(os.pathsep) if item.strip()]


def bypassAllowed(env=None) -> bool:
    """bypassPermissions 的额外开关；未打开时该模式不可用。"""
    source = os.environ if env is None else env
    return truthy(source.get(ENV_ALLOW_BYPASS))


def defaultsFromEnv(project_root) -> dict:
    """返回 WorkspaceManager 的构造参数（未配置的项回落到项目根）。"""
    root = expand_path(project_root)
    cwd = expand_path(os.environ.get(ENV_CWD) or root, root)
    original = expand_path(os.environ.get(ENV_ORIGINAL_CWD) or cwd, root)

    share = truthy(os.environ.get(ENV_RESTRICTED))
    mode = (os.environ.get(ENV_PERMISSION_MODE) or "acceptEdits").strip()
    trust_raw = (os.environ.get(ENV_TRUST) or "").strip().lower() or None
    if trust_raw not in (None, "trusted", "untrusted", "unknown"):
        trust_raw = None

    return {
        "cwd": cwd,
        "original_cwd": original,
        "restricted": share,
        "permission_mode": mode,
        "trust_status": trust_raw,
        "additional_directories": envList(ENV_ADD_DIRS),
        "block_reads_outside": truthy(os.environ.get(ENV_BLOCK_READS)),
        "block_writes_outside": truthy(os.environ.get(ENV_BLOCK_WRITES)),
    }
