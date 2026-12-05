"""危险命令硬拦截：不依赖审批，任何权限模式都拒绝。

只拦"执行即可能不可逆破坏系统"的命令；普通 `rm -rf build` 不在此列，
仍走既有权限规则与审批。这样误报少，闸门又足够硬。
"""
from __future__ import annotations

import re

_PATTERNS = (
    (re.compile(r"\brm\s+(?:-[a-z]+\s+)*/(?:\s|$|\*)", re.IGNORECASE), "rm_root"),
    (re.compile(r"\brm\s+(?:-[a-z]+\s+)*~(?:\s|/|$)", re.IGNORECASE), "rm_home"),
    (
        re.compile(r"\brm\s+(?:-[a-z]+\s+)*[a-z]:[\\/]?(?:\s|$|\*)", re.IGNORECASE),
        "rm_drive_root",
    ),
    (re.compile(r"\bmkfs(?:\.[a-z0-9]+)?\b", re.IGNORECASE), "mkfs"),
    (re.compile(r"\bdd\b[^\n]*\bof\s*=\s*/dev/", re.IGNORECASE), "dd_device"),
    (re.compile(r"\bformat\s+[a-z]:", re.IGNORECASE), "format_drive"),
    (re.compile(r"\b(?:shutdown|reboot|halt|poweroff)\b", re.IGNORECASE), "system_power"),
    (re.compile(r"\bdel\s+/[a-z]*[sfq][a-z]*\s+[a-z]:[\\/]", re.IGNORECASE), "del_drive"),
    (re.compile(r"\brd\s+/s\b[^\n]*[a-z]:[\\/]", re.IGNORECASE), "rd_drive"),
    (re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:", re.IGNORECASE), "fork_bomb"),
    (
        re.compile(
            r"\b(?:curl|wget)\b[^\n|]*\|\s*(?:sh|bash|zsh|pwsh|powershell)\b",
            re.IGNORECASE,
        ),
        "pipe_to_shell",
    ),
)


def catastrophicCommand(command: str) -> str | None:
    """返回命中的危险类型；None 表示未命中。"""
    text = " ".join(str(command or "").split())
    if not text:
        return None
    for pattern, reason in _PATTERNS:
        if pattern.search(text):
            return reason
    return None
