"""压缩结果结构：边界消息、保留段、原始消息层、可达性校验、Token 账本。"""
from __future__ import annotations

import uuid

from langchain_core.messages import SystemMessage

from . import config
from .errors import ERROR_MESSAGES, CompactionError
from .prompts import BOUNDARY_EPILOGUE, BOUNDARY_PREAMBLE, NOTE

_BOUNDARY_SUBTYPE = "compact_boundary"
_MEDIA_TYPES = ("image", "image_url", "document", "pdf", "attachment")


def _isBoundary(message) -> bool:
    kwargs = getattr(message, "additional_kwargs", None) or {}
    return kwargs.get("subtype") == _BOUNDARY_SUBTYPE


def _textOf(content) -> str:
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


def _withId(message):
    """进 state 前必须有唯一 id（m9n 复制出来的消息 id 为 None）。"""
    if getattr(message, "id", None):
        return message
    return message.model_copy(update={"id": str(uuid.uuid4())})


def R9n(items) -> list:
    """从后往前去重，保留最后一次出现的顺序。"""
    seen = set()
    ordered = []
    for item in reversed(list(items or [])):
        if item in seen:
            continue
        seen.add(item)
        ordered.append(item)
    return list(reversed(ordered))


def qho(candidates, boundaryId) -> dict:
    all_uuids = [getattr(message, "id", None) for message in candidates or []]
    uuids = R9n(all_uuids)
    return {
        "preservedMessages": {"uuids": uuids, "allUuids": all_uuids},
        "preservedSegment": {
            "headUuid": uuids[0] if uuids else None,
            "anchorUuid": boundaryId,
            "tailUuid": uuids[-1] if uuids else None,
        },
    }


# ---------------------------------------------------------------- 保留段


def _mediaBlocks(message) -> list[tuple[int, dict]]:
    content = getattr(message, "content", None)
    if not isinstance(content, (list, tuple)):
        return []
    found = []
    for index, block in enumerate(content):
        if isinstance(block, dict) and block.get("type") in _MEDIA_TYPES:
            found.append((index, block))
    return found


def _findToolParent(sequence, tool_call_id, before_index):
    if not tool_call_id:
        return None
    for index in range(before_index - 1, -1, -1):
        message = sequence[index]
        if getattr(message, "type", None) != "ai":
            continue
        for call in getattr(message, "tool_calls", None) or []:
            call_id = call.get("id") if isinstance(call, dict) else getattr(call, "id", None)
            if call_id == tool_call_id:
                return index
    return None


def computeMessagesToKeep(messages, budgetTokens=None) -> dict:
    """附件必留 + 尾部预算段（首条必须 Human）；旧边界不保留。"""
    sequence = list(messages or [])
    if not sequence:
        return {"messages": [], "attachments": []}

    kept_indexes: set[int] = set()
    attachments: list[dict] = []

    for index, message in enumerate(sequence):
        if _isBoundary(message):
            continue
        media = _mediaBlocks(message)
        if not media:
            continue
        kept_indexes.add(index)
        for block_index, block in media:
            attachments.append(
                {
                    "message_id": getattr(message, "id", None),
                    "block_index": block_index,
                    "type": block.get("type"),
                }
            )
        if getattr(message, "type", None) == "tool":
            parent = _findToolParent(sequence, getattr(message, "tool_call_id", None), index)
            if parent is not None:
                kept_indexes.add(parent)

    budget = config.keepRecentTokens() if budgetTokens is None else int(budgetTokens)
    if budget > 0:
        tail_indexes: list[int] = []
        total = 0
        for index in range(len(sequence) - 1, -1, -1):
            message = sequence[index]
            if _isBoundary(message):
                continue
            tokens = config.estimateTokens([message])
            if tail_indexes and total + tokens > budget:
                break
            tail_indexes.append(index)
            total += tokens
        tail_indexes.reverse()
        human_index = next(
            (index for index in tail_indexes if getattr(sequence[index], "type", None) == "human"),
            None,
        )
        if human_index is not None:
            kept_indexes.update(index for index in tail_indexes if index >= human_index)

    kept = [
        sequence[index]
        for index in sorted(kept_indexes)
        if 0 <= index < len(sequence) and not _isBoundary(sequence[index])
    ]
    return {"messages": kept, "attachments": attachments}


# ---------------------------------------------------------------- 原始消息层


def _closingReply(sequence, human_index):
    candidate = None
    for message in sequence[human_index + 1:]:
        if getattr(message, "type", None) == "human":
            break
        if getattr(message, "type", None) == "ai" and not getattr(message, "tool_calls", None):
            candidate = message
    return candidate


def m9n(messages, budgetTokens=None, *, mode=None) -> list:
    """从被压缩区间里挑原始消息（按 Token 预算从旧到新累加）。"""
    resolved = mode or config.earlierMessagesMode()
    if resolved == "off":
        return []
    sequence = [message for message in (messages or []) if not _isBoundary(message)]
    if not sequence:
        return []

    picked = []
    for index, message in enumerate(sequence):
        if getattr(message, "type", None) != "human":
            continue
        picked.append(message)
        if resolved == "messages_and_replies":
            reply = _closingReply(sequence, index)
            if reply is not None:
                picked.append(reply)

    budget = config.earlierMessagesBudget() if budgetTokens is None else int(budgetTokens)
    chosen = []
    total = 0
    for message in picked:
        tokens = config.estimateTokens([message])
        if chosen and total + tokens > budget:
            break
        chosen.append(message)
        total += tokens

    # id 置空：进 state 时由 add_messages 重新分配，避免与保留段冲突
    return [message.model_copy(update={"id": None}) for message in chosen]


def VWe(earlierMessages) -> list:
    """把 NOTE 挂到第一条的最前面。"""
    sequence = list(earlierMessages or [])
    if not sequence:
        return []
    first = sequence[0]
    text = _textOf(getattr(first, "content", ""))
    updated = first.model_copy(update={"content": f"{NOTE}\n\n{text}".rstrip()})
    return [updated] + sequence[1:]


# ---------------------------------------------------------------- 结果结构


def kOi(
    messages,
    summary,
    *,
    trigger="manual",
    isAutoCompact=False,
    isRecompaction=False,
    preTokens=0,
    postTokens=0,
    hookResults=None,
    earlierMessages=None,
    attachments=None,
    messagesToKeep=None,
    attempt=0,
    earlierMode=None,
    preTotalTokens=None,
) -> dict:
    """构建压缩结果（纯函数，不写回）。"""
    kept = list(messagesToKeep or [])
    earlier = [_withId(message) for message in (earlierMessages or [])]
    attachments = list(attachments or [])
    hook_results = list(hookResults or [])
    boundary_id = str(uuid.uuid4())

    preserved = qho(kept, boundary_id)
    metadata = {
        "trigger": trigger,
        "isAutoCompact": bool(isAutoCompact),
        "isRecompaction": bool(isRecompaction),
        "preTokens": int(preTokens),
        "postTokens": int(postTokens),
        "preservedMessages": preserved["preservedMessages"],
        "preservedSegment": preserved["preservedSegment"],
        "keptCount": len(kept),
        "droppedCount": max(0, len(list(messages or [])) - len(kept)),
        "attempt": int(attempt),
        "earlierMessages": {
            "mode": earlierMode or config.earlierMessagesMode(),
            "count": len(earlier),
            "tokens": config.estimateTokens(earlier),
        },
    }
    if preTotalTokens is not None:
        metadata["preTotalTokens"] = int(preTotalTokens)

    marker = SystemMessage(
        id=boundary_id,
        content=f"{BOUNDARY_PREAMBLE}\n{summary}\n{BOUNDARY_EPILOGUE}",
        additional_kwargs={
            "subtype": _BOUNDARY_SUBTYPE,
            "compactMetadata": metadata,
        },
    )

    result = {
        "boundaryMarker": marker,
        "summaryMessages": [marker],
        "replacement": marker,
        "messagesToKeep": kept,
        "attachments": attachments,
        "hookResults": hook_results,
        "earlierMessages": earlier,
        "projection": [marker, *earlier, *kept],
        "compactMetadata": metadata,
        "preTokens": int(preTokens),
        "postTokens": int(postTokens),
    }
    post = G4n(result)
    result["postCompact"] = post
    metadata["postTokens"] = sum(post.values())
    result["postTokens"] = metadata["postTokens"]
    return result


def validatePreservedGraph(result) -> None:
    """硬校验：失败抛 dangling_preserved_graph，调用方不得写回。"""
    projection = list(result.get("projection") or [])
    marker = result.get("boundaryMarker")
    metadata = result.get("compactMetadata") or {}

    def fail():
        raise CompactionError(
            "dangling_preserved_graph", ERROR_MESSAGES["dangling_preserved_graph"]
        )

    if not projection:
        fail()

    ids = [getattr(message, "id", None) for message in projection]
    if any(item is None for item in ids) or len(ids) != len(set(ids)):
        fail()

    if marker is not None and projection[0] is not marker:
        fail()

    reachable = set(ids)
    referenced = list((metadata.get("preservedMessages") or {}).get("uuids") or [])
    referenced += [
        item.get("message_id") for item in (result.get("attachments") or []) if isinstance(item, dict)
    ]
    for ref in referenced:
        if ref not in reachable:
            fail()

    for index, message in enumerate(projection):
        parent = ids[index - 1] if index else None
        if parent is not None and parent not in reachable:
            fail()

    seen_calls: set = set()
    for message in projection:
        mtype = getattr(message, "type", None)
        if mtype == "ai":
            for call in getattr(message, "tool_calls", None) or []:
                call_id = call.get("id") if isinstance(call, dict) else getattr(call, "id", None)
                if call_id:
                    seen_calls.add(call_id)
        elif mtype == "tool":
            if getattr(message, "tool_call_id", None) not in seen_calls:
                fail()


def G4n(result) -> dict:
    """压缩后 Token 账本：10 项全部存在（本项目只有前两项与 hooks 非零）。"""
    marker = result.get("boundaryMarker")
    kept = result.get("messagesToKeep") or []
    earlier = result.get("earlierMessages") or []
    hook_results = result.get("hookResults") or []

    hook_text = []
    for item in hook_results:
        if not isinstance(item, dict):
            continue
        for key in ("newCustomInstructions", "userDisplayMessage"):
            value = item.get(key)
            if value:
                hook_text.append(str(value))

    return {
        "postCompactSummaryTokens": config.estimateTokens([marker]) if marker else 0,
        "postCompactKeptTokens": config.estimateTokens(kept),
        "postCompactSkillListTokens": 0,
        "postCompactMcpInstructionsTokens": 0,
        "postCompactDeferredToolsTokens": 0,
        "postCompactAgentListTokens": 0,
        "postCompactFilesTokens": 0,
        "postCompactPlanTokens": 0,
        "postCompactHooksTokens": sum(config.estimateText(text) for text in hook_text),
        "postCompactRestTokens": config.estimateTokens(earlier),
    }
