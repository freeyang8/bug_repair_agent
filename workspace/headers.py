"""SessionHeader：会话的不可变身份元数据。

与 Workspace 快照分开存放：
  - `header.cwd` 是会话创建时的原始项目目录，生命周期内不变；
  - 有效工作目录（`cwd`）变化只改 Workspace 快照，不回头改 header；
  - Workspace 归属只认 header.cwd 的 canonical 路径。

文件：`<sessions>/<sid>.header.json`。与会话消息同目录，但后缀不同，
`GET /sessions` 只认列表型 `.json`，不会把 header 当会话。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

SUFFIX = ".header.json"


def _sessions_dir() -> Path:
    from session_store import SESSIONS_DIR

    return Path(SESSIONS_DIR)


def pathFor(session_id) -> Path:
    # 与会话存储一致：只取 basename，防路径穿越
    return _sessions_dir() / f"{Path(str(session_id)).name}{SUFFIX}"


def nowIso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _writeAtomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def read(session_id) -> dict | None:
    path = pathFor(session_id)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    cwd = data.get("cwd")
    if not isinstance(cwd, str) or not cwd.strip():
        return None
    return {
        "sessionId": str(data.get("sessionId") or session_id),
        "cwd": cwd,
        "createdAt": str(data.get("createdAt") or nowIso()),
    }


def ensure(session_id, cwd, *, created_at: str | None = None) -> dict:
    """header 已存在时原样返回，绝不覆盖原始项目目录。"""
    existing = read(session_id)
    if existing is not None:
        return existing
    data = {
        "sessionId": str(session_id),
        "cwd": str(cwd),
        "createdAt": created_at or nowIso(),
    }
    _writeAtomic(pathFor(session_id), data)
    return data


def listHeaders() -> list[dict]:
    directory = _sessions_dir()
    if not directory.exists():
        return []
    items: list[dict] = []
    for path in directory.glob(f"*{SUFFIX}"):
        header = read(path.name[: -len(SUFFIX)])
        if header is not None:
            items.append(header)
    items.sort(key=lambda item: item["createdAt"])
    return items


def clear(session_id) -> bool:
    path = pathFor(session_id)
    if path.exists():
        path.unlink()
        return True
    return False
