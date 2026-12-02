"""Workspace Trust：项目配置与项目级 Hooks 是否可以被采用。

与工作目录授权是两件事：
  - Trust 决定"这个项目里的配置/Hooks 我信不信"
  - 目录权限决定"这个路径能不能读写"

默认 `unknown`，按不可信处理（fail-closed）：不认识的项目不放宽任何限制。
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

TRUST_STATUSES = ("trusted", "untrusted", "unknown")
DEFAULT_STATUS = "unknown"

_lock = threading.RLock()
_cache: dict | None = None
_stats = {"decisions": 0, "loaded": 0, "errors": 0}


def _home() -> Path:
    raw = (os.environ.get("BUG_REPAIR_AGENT_HOME") or "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".bug_repair_agent"


def trustFile() -> Path:
    return _home() / "trust.json"


def _key(path) -> str:
    text = str(path).replace("\\", "/")
    return text.lower() if os.name == "nt" else text


def _load() -> dict:
    global _cache
    with _lock:
        if _cache is not None:
            return _cache
        data: dict = {}
        path = trustFile()
        try:
            if path.exists():
                import json

                payload = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(payload, dict):
                    data = payload.get("projects") or {}
                _stats["loaded"] += 1
        except Exception:
            _stats["errors"] += 1
            data = {}
        _cache = data
        return _cache


def _save() -> None:
    import json

    path = trustFile()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schemaVersion": 1, "projects": _load()}
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def getTrust(project) -> str:
    """查这个项目已记录的信任状态；没记录过返回 unknown。"""
    entry = _load().get(_key(project))
    status = (entry or {}).get("status") if isinstance(entry, dict) else None
    return status if status in TRUST_STATUSES else DEFAULT_STATUS


def setTrust(project, status: str, *, source: str = "user") -> dict:
    if status not in TRUST_STATUSES:
        raise ValueError(f"unknown trust status: {status!r}")
    with _lock:
        project_key = _key(project)
        _load()[project_key] = {
            "status": status,
            "source": source,
            "decided_at": time.time(),
        }
        _stats["decisions"] += 1
        _save()
        return dict(_load()[project_key])


def effectiveTrust(project, explicit: str | None = None) -> str:
    """显式参数（CLI）优先，其次用户决定，最后 unknown。"""
    if explicit:
        return explicit if explicit in TRUST_STATUSES else DEFAULT_STATUS
    return getTrust(project)


def allowsProjectConfig(status: str) -> bool:
    """只有明确 trusted 才采纳项目级配置；unknown 一律不采纳。"""
    return status == "trusted"


def snapshot() -> dict:
    with _lock:
        return {
            "file": str(trustFile()),
            "projects": dict(_load()),
            "stats": dict(_stats),
        }


def _resetTrustForTests() -> None:
    global _cache
    with _lock:
        _cache = None
        for key in _stats:
            _stats[key] = 0
