"""Transcript 层：模型可见事实的 append-only JSONL，会话复现的主干。

设计要点（见执行计划 4.6 与任务 4）：
  - 文件只以 append 模式打开，永不 truncate / 覆盖 / 删除
  - uuid 去重、parentUuid 建链，进程重启后从文件最后一条完整行续链
  - 内容是模型可见事实，原样保存（不做脱敏）；写失败只降级，不影响主流程
"""
import json
import os
import sys
import threading
import uuid
from collections import OrderedDict

from . import config
from .config import transcriptPath

TRANSCRIPT_TYPES = (
    "user",
    "assistant",
    "tool_result",
    "session_metadata",
    "compact_boundary",
    "checkpoint",
    "turn",
    "session_event",
)

_ENTRY_KEYS = ("type", "uuid", "parentUuid", "sessionId", "timestamp", "cwd", "version", "message")
MAX_SEEN_UUIDS = 10000
_UNSET = object()

_lock = threading.Lock()
_sessions: dict[str, dict] = {}
_stats = {
    "appended": 0,
    "duplicates_ignored": 0,
    "rejected_after_seal": 0,
    "write_failures": 0,
    "bytes_written": 0,
}
_warned = False


def _state(session_id: str) -> dict:
    key = str(session_id)
    with _lock:
        state = _sessions.get(key)
        if state is None:
            state = {
                "lock": threading.RLock(),
                "leaf": _UNSET,
                "seen": OrderedDict(),
                "sealed": False,
            }
            _sessions[key] = state
        return state


def _bump(key: str, count: int = 1) -> None:
    with _lock:
        _stats[key] = _stats.get(key, 0) + count


def _stderr_once(message: str) -> None:
    global _warned
    with _lock:
        if _warned:
            return
        _warned = True
    try:
        print(f"[agentlog] {message}", file=sys.stderr)
    except Exception:
        pass


def _lazyLogError(exc, source: str) -> None:
    """延迟 import，避免 Transcript（最底层）与 Error Log 形成循环依赖。"""
    try:
        from .error_log import logError

        logError(exc, source=source)
    except Exception:
        pass


def _lazyDebug(message: str, level: str = "warn") -> None:
    try:
        from .debug_log import logForDebugging

        logForDebugging(message, {"level": level, "category": "transcript"})
    except Exception:
        pass


def _tailUuid(path) -> str | None:
    """读文件最后一条完整行的 uuid（半行/坏行跳过）。"""
    last = None
    try:
        if not path.exists():
            return None
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                try:
                    item = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict) and isinstance(item.get("uuid"), str):
                    last = item["uuid"]
    except OSError:
        return None
    return last


def appendEntryToCurrentTranscriptNow(session_id: str, entry: dict) -> int:
    """同步追加一条记录，返回写入字节数。调用方负责建链与去重。"""
    path = transcriptPath(session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"), default=str) + "\n"
    state = _state(session_id)
    with state["lock"]:
        with open(path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(line)
            handle.flush()
    return len(line.encode("utf-8"))


def recordTranscript(session_id: str, entry: dict) -> str | None:
    """归一化 + 去重 + 建链 + 追加。返回本条 uuid；重复或被拒返回 None。"""
    if not isinstance(entry, dict):
        raise ValueError("transcript entry must be a dict")
    entry_type = entry.get("type")
    if entry_type not in TRANSCRIPT_TYPES:
        raise ValueError(f"invalid transcript type: {entry_type!r}")
    try:
        state = _state(session_id)
        with state["lock"]:
            if state["sealed"]:
                _bump("rejected_after_seal")
                _lazyDebug("transcript append rejected after seal")
                return None
            item = dict(entry)
            uid = item.get("uuid") or str(uuid.uuid4())
            item["uuid"] = uid
            seen: OrderedDict = state["seen"]
            if uid in seen:
                _bump("duplicates_ignored")
                return None
            if state["leaf"] is _UNSET:
                state["leaf"] = _tailUuid(transcriptPath(session_id))
            item.setdefault("parentUuid", state["leaf"])
            item.setdefault("sessionId", str(session_id))
            item.setdefault("timestamp", config.nowIso())
            item.setdefault("cwd", str(config.PROJECT_ROOT))
            item.setdefault("version", config.TRANSCRIPT_SCHEMA_VERSION)
            item.setdefault("message", {})
            ordered = {key: item[key] for key in _ENTRY_KEYS if key in item}
            for key, value in item.items():
                ordered.setdefault(key, value)
            written = appendEntryToCurrentTranscriptNow(session_id, ordered)
            seen[uid] = True
            while len(seen) > MAX_SEEN_UUIDS:
                seen.popitem(last=False)
            state["leaf"] = uid
        _bump("appended")
        _bump("bytes_written", written)
        return uid
    except Exception as exc:  # 写日志失败不能拖垮主流程
        _bump("write_failures")
        _stderr_once(f"transcript write failed: {exc}")
        _lazyLogError(exc, "transcript")
        if config.isHardFail():
            raise
        return None


def sealTranscriptAppendsForShutdown(session_id: str | None = None) -> dict:
    targets = [str(session_id)] if session_id is not None else list(_sessions.keys())
    sealed = 0
    for target in targets:
        state = _state(target)
        with state["lock"]:
            if not state["sealed"]:
                state["sealed"] = True
                sealed += 1
    with _lock:
        rejected = _stats["rejected_after_seal"]
    return {"sealed_sessions": sealed, "rejected_after_seal": rejected}


def readTranscript(session_id: str) -> list[dict]:
    """读回全部条目；末尾半行或坏行直接跳过。"""
    path = transcriptPath(session_id)
    items: list[dict] = []
    try:
        if not path.exists():
            return items
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                try:
                    item = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict):
                    items.append(item)
    except OSError:
        pass
    return items


def listTouchedSessions() -> list[str]:
    with _lock:
        return list(_sessions.keys())


def getTranscriptStats() -> dict:
    with _lock:
        stats = dict(_stats)
        stats["sessions"] = len(_sessions)
    return stats


def _resetTranscriptForTests() -> None:
    global _warned
    with _lock:
        _sessions.clear()
        for key in _stats:
            _stats[key] = 0
        _warned = False
