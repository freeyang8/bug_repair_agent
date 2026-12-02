"""Workspace 审计：记录"谁在什么范围内、对哪个路径、做了什么决定、为什么"。

约束：
  - 只记结构性字段（路径、决定、原因、规则、根目录），**绝不写入文件内容或凭据**
  - 每个会话一个 JSONL，追加写；同时打一条 debug 日志便于现场排查
  - 写失败只降级，不影响工具调用
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

_SAFE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_MAX_EVENTS = 500

_ALLOWED_FIELDS = (
    "event",
    "session_id",
    "task_id",
    "tool",
    "requested_path",
    "absolute_path",
    "canonical_path",
    "decision",
    "reason",
    "matched_rule",
    "restricted",
    "workspace_root",
    "source",
    "detail",
)

_lock = threading.RLock()
_recent: dict[str, list[dict]] = {}
_stats = {"written": 0, "failures": 0, "rejected_fields": 0}


def _home() -> Path:
    raw = (os.environ.get("BUG_REPAIR_AGENT_HOME") or "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".bug_repair_agent"


def _safe(value) -> str:
    text = str(value or "unknown")
    if _SAFE.match(text):
        return text
    return "s-" + hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def auditPath(session_id) -> Path:
    return _home() / "audit" / f"{_safe(session_id)}.jsonl"


def _nowIso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def recordWorkspaceAudit(session_id, event: str, **fields) -> dict | None:
    """记一条审计。fields 只接受 allowlist 内的键，其余丢弃并计数。"""
    if not session_id:
        return None
    entry: dict = {"timestamp": _nowIso(), "event": str(event), "session_id": str(session_id)}
    dropped = 0
    for key, value in fields.items():
        if key not in _ALLOWED_FIELDS or key in ("event", "session_id"):
            if value is not None:
                dropped += 1
            continue
        if value is None:
            continue
        if isinstance(value, (bool, int, float)):
            entry[key] = value
        elif isinstance(value, (str, Path)):
            entry[key] = str(value)[:500]
        else:
            dropped += 1
    if dropped:
        with _lock:
            _stats["rejected_fields"] += dropped

    with _lock:
        bucket = _recent.setdefault(str(session_id), [])
        bucket.append(entry)
        if len(bucket) > _MAX_EVENTS:
            del bucket[: len(bucket) - _MAX_EVENTS]

    try:
        path = auditPath(session_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
        with open(path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(line)
            handle.flush()
        with _lock:
            _stats["written"] += 1
    except Exception:
        with _lock:
            _stats["failures"] += 1

    _log(entry)
    return entry


def _log(entry: dict) -> None:
    try:
        from agent_logging import logForDebugging

        decision = entry.get("decision")
        level = "warn" if decision in ("deny",) else "info"
        logForDebugging(
            f"workspace {entry.get('event')} decision={decision or '-'} "
            f"reason={entry.get('reason') or '-'} path={entry.get('canonical_path') or entry.get('requested_path') or '-'}",
            {"level": level, "category": "workspace"},
            session_id=entry.get("session_id"),
            tool_name=entry.get("tool"),
            decision=decision,
            reason=entry.get("reason"),
        )
    except Exception:
        pass


def readWorkspaceAudit(session_id, limit: int = 100) -> list[dict]:
    """优先读磁盘（跨进程可追溯），读不到再退回内存。"""
    items: list[dict] = []
    try:
        path = auditPath(session_id)
        if path.exists():
            with open(path, "r", encoding="utf-8") as handle:
                for line in handle:
                    text = line.strip()
                    if not text:
                        continue
                    try:
                        entry = json.loads(text)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(entry, dict):
                        items.append(entry)
    except Exception:
        items = []
    if not items:
        with _lock:
            items = list(_recent.get(str(session_id), []))
    limit = max(0, int(limit or 0))
    return items[-limit:] if limit else []


def getAuditStats() -> dict:
    with _lock:
        return {**_stats, "sessions": len(_recent)}


def _resetAuditForTests() -> None:
    with _lock:
        _recent.clear()
        for key in _stats:
            _stats[key] = 0
