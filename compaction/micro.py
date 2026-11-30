"""工具结果微压缩：旧 tool_result 原位替换成占位符，可按引用恢复。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from datetime import datetime
from pathlib import Path

from langchain_core.messages import ToolMessage

from agent_logging import emit, logError, logForDebugging

from . import access, config
from .prompts import PLACEHOLDER

Cfo = 20000  # tokensSaved 低于它就什么都不做
REF_PREFIX = "compact://tool_result/"

_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_lock = threading.RLock()
_hints: set[str] = set()


# ---------------------------------------------------------------- 持久化


def _home() -> Path:
    raw = (os.environ.get("BUG_REPAIR_AGENT_HOME") or "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".bug_repair_agent"


def _safeName(value) -> str:
    text = str(value)
    if _SAFE_NAME.match(text):
        return text
    return "s-" + hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def _resultPath(session_id, tool_use_id) -> Path:
    return _home() / "compact" / "tool_results" / _safeName(session_id) / f"{_safeName(tool_use_id)}.json"


def _contentText(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
        return "\n".join(parts)
    return str(content)


def persist(content, tool_use_id, *, session_id, message_id=None):
    """把被清理的工具结果落盘，成功返回引用字符串，失败返回 None。"""
    if not content or not session_id or not tool_use_id:
        return None
    try:
        path = _resultPath(session_id, tool_use_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "session_id": str(session_id),
            "tool_use_id": str(tool_use_id),
            "message_id": message_id,
            "content": content,
            "saved_at": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "chars": len(str(content)),
        }
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001 - 落盘失败用占位符兜底
        try:
            logError(exc, source="compaction")
        except Exception:
            pass
        return None
    return f"{REF_PREFIX}{session_id}/{tool_use_id}"


def _readPersisted(session_id, tool_use_id):
    try:
        path = _resultPath(session_id, tool_use_id)
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


# ---------------------------------------------------------------- 候选与替换


def FRi(messages, keepRecent) -> dict:
    tool_messages = [
        message for message in (messages or []) if getattr(message, "type", None) == "tool"
    ]
    keep_recent = max(0, int(keepRecent or 0))
    keep_set = {message.id for message in tool_messages[len(tool_messages) - keep_recent:]} if keep_recent else set()

    candidates = []
    for message in tool_messages:
        if getattr(message, "id", None) in keep_set:
            continue
        content = _contentText(getattr(message, "content", ""))
        if not content:
            continue
        if PLACEHOLDER in content or content.startswith(REF_PREFIX):
            continue
        candidates.append(
            {
                "tool_use_id": getattr(message, "tool_call_id", None),
                "message_id": getattr(message, "id", None),
                "content": content,
                "tokens": config.estimateTokens([message]),
            }
        )

    placeholder_tokens = config.estimateTokens(
        [ToolMessage(content=PLACEHOLDER, tool_call_id="placeholder")]
    )
    tokens_saved = sum(item["tokens"] for item in candidates) - len(candidates) * placeholder_tokens
    return {"keepSet": keep_set, "tokensSaved": tokens_saved, "candidates": candidates}


def replaceToolResults(messages, clearedIds, refs) -> list:
    cleared = set(clearedIds or ())
    refs = refs or {}
    result = []
    for message in messages:
        if getattr(message, "type", None) == "tool" and getattr(message, "id", None) in cleared:
            reference = refs.get(getattr(message, "tool_call_id", None)) or PLACEHOLDER
            result.append(message.model_copy(update={"content": reference}))
        else:
            result.append(message)
    return result


def Ysl(messages, keepRecent, *, session_id, trigger="auto"):
    data = FRi(messages, keepRecent)
    if data["tokensSaved"] < Cfo:
        return None

    refs = {}
    cleared_ids = set()
    for candidate in data["candidates"]:
        reference = persist(
            candidate["content"],
            candidate["tool_use_id"],
            session_id=session_id,
            message_id=candidate["message_id"],
        )
        refs[candidate["tool_use_id"]] = reference or PLACEHOLDER
        cleared_ids.add(candidate["message_id"])

    new_messages = replaceToolResults(messages, cleared_ids, refs)
    return {
        "newMessages": new_messages,
        "toolsCleared": len(cleared_ids),
        "toolsKept": len(data["keepSet"]),
        "keepRecent": keepRecent,
        "tokensSaved": data["tokensSaved"],
        "trigger": trigger,
        "refs": refs,
        "candidates": data["candidates"],
    }


# ---------------------------------------------------------------- 会话级入口


def hint(session_id) -> None:
    """标记：下一轮微压缩的触发原因是 context_hint。"""
    with _lock:
        _hints.add(str(session_id))


def consumeHint(session_id) -> bool:
    with _lock:
        key = str(session_id)
        if key in _hints:
            _hints.discard(key)
            return True
        return False


def maybeMicrocompact(session_id, *, trigger=None):
    if not config.isMicrocompactEnabled():
        return None
    messages = access.get_messages(session_id)
    if not messages:
        return None

    resolved = trigger or ("context_hint" if consumeHint(session_id) else "auto")
    result = Ysl(
        messages,
        config.microcompactKeepRecent(),
        session_id=session_id,
        trigger=resolved,
    )
    if not result:
        return None

    # 传完整投影：update_state 同 id 原位替换，落盘才是完整会话
    access.replace_in_place(session_id, result["newMessages"])

    fields = {
        "tools_cleared": result["toolsCleared"],
        "tools_kept": result["toolsKept"],
        "keep_recent": result["keepRecent"],
        "tokens_saved": result["tokensSaved"],
        "trigger": result["trigger"],
    }
    try:
        emit("tengu_time_based_microcompact", fields)
    except Exception:
        pass
    try:
        logForDebugging(
            f"microcompact toolsCleared={result['toolsCleared']} "
            f"toolsKept={result['toolsKept']} tokensSaved={result['tokensSaved']} "
            f"trigger={result['trigger']}",
            {"level": "info", "category": "compaction"},
        )
    except Exception:
        pass
    return result


def restoreToolResult(session_id, tool_use_id) -> bool:
    """按引用把原文写回同一条 ToolMessage（位置与 id 不变）。"""
    payload = _readPersisted(session_id, tool_use_id)
    if payload is None:
        return False
    content = payload.get("content")
    messages = access.get_messages(session_id)
    target = None
    for message in messages:
        if getattr(message, "type", None) == "tool" and getattr(message, "tool_call_id", None) == tool_use_id:
            target = message
            break
    if target is None:
        return False

    restored = target.model_copy(update={"content": content})
    new_messages = [restored if message is target else message for message in messages]
    access.replace_in_place(session_id, new_messages)
    return True


def _resetMicroForTests() -> None:
    with _lock:
        _hints.clear()
