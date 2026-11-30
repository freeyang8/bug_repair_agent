"""PreCompact Hook：注册、按序执行、否决压缩。"""
from __future__ import annotations

import threading

from . import access
from .errors import ERROR_MESSAGES, CompactionError, abortIfRequested, precompactBlockedMessage

_lock = threading.RLock()
_hooks: list = []


def registerPreCompactHook(fn) -> None:
    """注册一个 fn(hook_input) -> dict | None。"""
    if not callable(fn):
        raise TypeError("PreCompact hook must be callable")
    with _lock:
        _hooks.append(fn)


def clearPreCompactHooks() -> None:
    with _lock:
        _hooks.clear()


def _hookCount() -> int:
    with _lock:
        return len(_hooks)


def Udt(session, options=None, context=None, signal=None) -> dict:
    """执行全部 PreCompact Hook；任一 blockedBy 立即停止（不在这里抛）。"""
    abortIfRequested(signal)
    options = options or {}

    message_count = 0
    try:
        message_count = len(access.get_messages(session))
    except Exception:
        message_count = 0

    hook_input = {
        "session": session,
        "trigger": options.get("trigger"),
        "customInstructions": options.get("customInstructions"),
        "message_count": message_count,
        "context": context,
    }

    with _lock:
        hooks = list(_hooks)

    results: list = []
    blocked_by = None
    new_custom = None
    display = None

    for fn in hooks:
        try:
            outcome = fn(dict(hook_input))
        except Exception as exc:  # Hook 自己炸了 → 视为否决
            outcome = {"blockedBy": f"error: {exc}"}
        if not isinstance(outcome, dict):
            outcome = {}
        results.append(outcome)
        if outcome.get("newCustomInstructions") is not None:
            new_custom = outcome["newCustomInstructions"]
        if outcome.get("userDisplayMessage") is not None:
            display = outcome["userDisplayMessage"]
        if outcome.get("blockedBy"):
            blocked_by = str(outcome["blockedBy"])
            break

    return {
        "hookResults": results,
        "blockedBy": blocked_by,
        "newCustomInstructions": new_custom,
        "userDisplayMessage": display,
    }


def x9n(result, onNotification=None):
    """Hook 否决时：可选发通知，然后抛错。"""
    blocked_by = result.get("blockedBy") if isinstance(result, dict) else None
    message = precompactBlockedMessage(blocked_by)
    if onNotification is not None:
        try:
            onNotification("warning", message)
        except Exception:
            pass
    raise CompactionError("precompact_blocked", message)


def _resetHooksForTests() -> None:
    clearPreCompactHooks()
