"""全量压缩入口：摘要 → 结果结构 → 校验 → 两步写回 → transcript / telemetry。"""
from __future__ import annotations

import json
import threading
import time

from agent_logging import emit, logError, logForDebugging, recordTranscript

from . import access, config, hooks, summary
from .boundary import computeMessagesToKeep, kOi, m9n, VWe, validatePreservedGraph
from .errors import ERROR_MESSAGES, BlockedError, CompactionError, abortIfRequested
from .prompts import BOUNDARY_EPILOGUE, BOUNDARY_PREAMBLE, HRi, PLACEHOLDER, Eas, l4n, vas

_lock = threading.RLock()
_last_compaction: dict[str, dict] = {}


# ---------------------------------------------------------------- 模板选择


def _previousBoundary(messages):
    for message in messages or []:
        kwargs = getattr(message, "additional_kwargs", None) or {}
        if kwargs.get("subtype") == "compact_boundary":
            return message
    return None


def _isBoundary(message) -> bool:
    kwargs = getattr(message, "additional_kwargs", None) or {}
    return kwargs.get("subtype") == "compact_boundary"


def _summaryText(message) -> str:
    content = str(getattr(message, "content", "") or "")
    if BOUNDARY_PREAMBLE in content:
        content = content.split(BOUNDARY_PREAMBLE, 1)[1]
    if BOUNDARY_EPILOGUE in content:
        content = content.rsplit(BOUNDARY_EPILOGUE, 1)[0]
    return content.strip()


def selectTemplate(options=None, messages=None, customInstructions=""):
    """手动 → l4n；首次自动 → vas；已有边界 → Eas（auto/manual 都一样）。"""
    options = options or {}
    previous = _previousBoundary(messages)
    if previous is not None:
        prior = _summaryText(previous)

        def ongoing(conversation, _prior=prior, _custom=customInstructions):
            return Eas(_prior, conversation, customInstructions=_custom)

        return ongoing, True
    if options.get("isAutoCompact"):
        return lambda conversation: vas(conversation, customInstructions=customInstructions), False
    return lambda conversation: l4n(conversation, customInstructions=customInstructions), False


# ---------------------------------------------------------------- 媒体检查


def _checkMedia(messages) -> None:
    for message in messages or []:
        content = getattr(message, "content", None)
        if not isinstance(content, (list, tuple)):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            try:
                size = len(json.dumps(block, ensure_ascii=False).encode("utf-8"))
            except Exception:
                size = 0
            if size > config.MAX_MEDIA_BYTES:
                raise CompactionError("media_too_large", ERROR_MESSAGES["media_too_large"])


# ---------------------------------------------------------------- 写回


def _transcriptMessage(result, trigger, is_auto, is_recompaction, pre_total, display) -> dict:
    payload = {
        "subtype": "compact_boundary",
        "trigger": trigger,
        "isAutoCompact": bool(is_auto),
        "isRecompaction": bool(is_recompaction),
        "preTokens": result["preTokens"],
        "preTotalTokens": pre_total,
        "postTokens": result["postTokens"],
        "summary": result["compactMetadata"].get("summary")
        or _summaryText(result["boundaryMarker"]),
        "hookResults": result["hookResults"],
        "compactMetadata": result["compactMetadata"],
        "postCompact": result["postCompact"],
    }
    if display:
        payload["userDisplayMessage"] = display
    return payload


def bJ(session, result, *, old_messages) -> None:
    """两步写回（先删后加、都 as_node="tools"）+ 落盘 + 清锚点 + transcript + 事件。"""
    access.apply_projection(session, result["projection"], remove_first=old_messages)

    try:
        import token_management as tm

        tm.clearAnchor(session)
    except Exception:
        pass

    recordTranscript(
        session,
        {
            "type": "compact_boundary",
            "message": _transcriptMessage(
                result,
                result["compactMetadata"].get("trigger"),
                result["compactMetadata"].get("isAutoCompact"),
                result["compactMetadata"].get("isRecompaction"),
                result["compactMetadata"].get("preTotalTokens"),
                result["compactMetadata"].get("userDisplayMessage"),
            ),
        },
    )
    emit(
        "compact_succeeded",
        {
            "success": True,
            "kind": result["compactMetadata"].get("trigger"),
            "message_count": len(result["messagesToKeep"]),
            "pre_tokens": result["preTokens"],
            "post_tokens": result["postTokens"],
        },
    )


def _recordFailure(session, error, trigger) -> None:
    code = getattr(error, "code", "unexpected")
    try:
        emit(
            "compact_failed",
            {
                "success": False,
                "error_code": code,
                "reason": code,
                "kind": trigger,
            },
        )
    except Exception:
        pass
    try:
        logError(error, source="compaction")
    except Exception:
        pass


# ---------------------------------------------------------------- 入口


def O_s(session, options=None, context=None, signal=None) -> dict:
    """全量压缩。返回值只含 JSON 安全的标量（消息对象留在 state 里）。"""
    started = time.perf_counter()
    options = dict(options or {})
    abortIfRequested(signal)

    messages = access.get_messages(session)
    if not messages:
        raise CompactionError("not_enough_messages", ERROR_MESSAGES["not_enough_messages"])

    _checkMedia(messages)

    pre_tokens = config.estimateTokens(messages)
    pre_total = access.countContext(session, messages)
    trigger = options.get("trigger") or ("auto" if options.get("isAutoCompact") else "manual")

    try:
        hook = hooks.Udt(
            session,
            {"trigger": trigger, "customInstructions": options.get("customInstructions")},
            context,
            signal,
        )
        if hook.get("blockedBy"):
            hooks.x9n(hook, options.get("onNotification"))

        custom = hook.get("newCustomInstructions") or options.get("customInstructions") or ""
        display = hook.get("userDisplayMessage")
        is_auto = bool(options.get("isAutoCompact"))

        template, is_recompaction = selectTemplate(options, messages, custom)
        # 旧边界已通过 <earlier_summary> 提供给模型，别再塞进对话里让它重抄一遍
        summary_input = [message for message in messages if not _isBoundary(message)] or messages
        summary_text, attempt = summary.runSummaryLoop(
            session,
            summary_input,
            template=template,
            signal=signal,
            strip_non_essential=bool(options.get("stripNonEssential")),
            onResponseLength=options.get("onResponseLength"),
            kind=("ongoing" if is_recompaction else ("partial" if is_auto else "full")),
        )

        mode = options.get("mode") or config.earlierMessagesMode()
        earlier = VWe(m9n(messages, mode=mode))
        keep = computeMessagesToKeep(messages)

        result = kOi(
            messages,
            summary_text,
            trigger=trigger,
            isAutoCompact=is_auto,
            isRecompaction=is_recompaction,
            preTokens=pre_tokens,
            postTokens=0,
            hookResults=hook["hookResults"],
            earlierMessages=earlier,
            attachments=keep["attachments"],
            messagesToKeep=keep["messages"],
            attempt=attempt,
            earlierMode=mode,
            preTotalTokens=pre_total,
        )
        result["compactMetadata"]["summary"] = summary_text
        if display:
            result["compactMetadata"]["userDisplayMessage"] = display

        validatePreservedGraph(result)
        bJ(session, result, old_messages=messages)
    except CompactionError as exc:
        _recordFailure(session, exc, trigger)
        raise
    except Exception as exc:  # noqa: BLE001 - 未预期错误也要记失败事件
        _recordFailure(session, exc, trigger)
        raise

    payload = {
        "trigger": trigger,
        "preTokens": pre_tokens,
        "preTotalTokens": pre_total,
        "postTokens": result["postTokens"],
        "boundaryUuid": result["boundaryMarker"].id,
        "summary": summary_text,
        "messagesKept": len(result["messagesToKeep"]),
        "messagesDropped": result["compactMetadata"]["droppedCount"],
        "compactMetadata": result["compactMetadata"],
        "postCompact": result["postCompact"],
        "hookResults": result["hookResults"],
        "userDisplayMessage": display,
        "attempts": attempt,
        "duration_ms": int((time.perf_counter() - started) * 1000),
    }
    with _lock:
        _last_compaction[str(session)] = {
            key: payload[key]
            for key in (
                "trigger",
                "preTokens",
                "postTokens",
                "boundaryUuid",
                "messagesKept",
                "messagesDropped",
                "duration_ms",
            )
        }
    return payload


# ---------------------------------------------------------------- 每轮前置检查


def _hasNonBoundary(messages) -> bool:
    for message in messages or []:
        kwargs = getattr(message, "additional_kwargs", None) or {}
        if kwargs.get("subtype") != "compact_boundary":
            return True
    return False


def _hasPlaceholders(messages) -> bool:
    for message in messages or []:
        if getattr(message, "type", None) != "tool":
            continue
        content = getattr(message, "content", "")
        text = content if isinstance(content, str) else str(content)
        if PLACEHOLDER in text or text.startswith("compact://tool_result/"):
            return True
    return False


def _notify(kind, message) -> None:
    try:
        logForDebugging(
            f"compaction notification {kind}: {message}",
            {"level": "warn", "category": "compaction"},
        )
    except Exception:
        pass


def beforeTurn(session_id) -> dict:
    """每轮开始前：微压缩 → 重算 Token → 按阈值处置。"""
    messages = access.get_messages(session_id)
    if not messages:
        return {"level": "ok", "compaction": None, "microcompact": None, "note": "empty"}

    micro = None
    if config.isMicrocompactEnabled():
        try:
            from . import micro as micro_module

            micro = micro_module.maybeMicrocompact(session_id)
        except Exception as exc:  # noqa: BLE001 - 微压缩失败不影响对话
            logError(exc, source="compaction")
            micro = None
    if micro:
        messages = access.get_messages(session_id)

    tokens = access.countContext(session_id, messages)
    window = config.autoCompactWindow()
    level = config.levelFor(tokens, window)

    if level == "blocked":
        raise BlockedError(tokens=tokens, threshold=window.get("blockedThreshold"))

    result = None
    note = None
    if level == "compact":
        if window.get("autoCompactEnabled"):
            if _hasNonBoundary(messages):
                try:
                    result = O_s(
                        session_id,
                        {
                            "isAutoCompact": True,
                            "stripNonEssential": True,
                            "trigger": "auto",
                            "onNotification": _notify,
                        },
                    )
                except CompactionError as exc:
                    logError(exc, source="compaction")
                    result = None
            else:
                note = "nothing_to_compact"

    return {
        "level": level,
        "tokens": tokens,
        "thresholds": window,
        "microcompact": micro,
        "compaction": result,
        "note": note,
    }


def status(session_id) -> dict:
    messages = access.get_messages(session_id)
    tokens = access.countContext(session_id, messages)
    window = config.autoCompactWindow()
    placeholders = _hasPlaceholders(messages)
    with _lock:
        last = _last_compaction.get(str(session_id))
    return {
        "session_id": str(session_id),
        "thresholds": window,
        "tokens": tokens,
        "level": config.levelFor(tokens, window),
        "message_count": len(messages),
        "lastCompaction": last,
        "placeholders": placeholders,
        "hint": HRi if placeholders else None,
    }


def _resetCompactForTests() -> None:
    with _lock:
        _last_compaction.clear()
