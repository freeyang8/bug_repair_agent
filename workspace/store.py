"""Workspace 持久化：每个会话一份 `<sessions>/<sid>.workspace.json`。

和会话消息放在同一个目录，但文件名不同（`.workspace.json`），
`GET /sessions` 只认列表型 JSON，读到字典会跳过，不会把工作空间当成会话。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

SUFFIX = ".workspace.json"


def _sessions_dir() -> Path:
    from session_store import SESSIONS_DIR

    return Path(SESSIONS_DIR)


def pathFor(session_id) -> Path:
    # 与 session_store 一致：只取 basename，防路径穿越
    return _sessions_dir() / f"{Path(str(session_id)).name}{SUFFIX}"


def save(session_id, snapshot: dict) -> None:
    path = pathFor(session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def load(session_id) -> dict | None:
    path = pathFor(session_id)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def clear(session_id) -> bool:
    path = pathFor(session_id)
    if path.exists():
        path.unlink()
        return True
    return False
