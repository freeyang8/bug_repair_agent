"""上下文分类账本：14 个类别（全部保留）+ 公式 + 精确模式合并。

公式（规范 3.2，原样实现）：
    fixed     = system_prompt + system_tools + mcp_tools + mcp_instructions
              + agents + memory_files + skills + slash_commands
    buffer    = autocompact_buffer + compact_buffer
    available = window - fixed - buffer
    有锚点：messages_raw = max(0, anchor.input_tokens - fixed) + Tf(锚点之后的消息)
    无锚点：messages_raw = Tf(全部消息)
    total     = fixed + min(messages_raw, available)

上下文 Token 与计费 Token 独立统计：这里的结果从不作为账单依据。
"""
from __future__ import annotations

import json
import threading
from datetime import datetime

from langchain_core.utils.function_calling import convert_to_openai_tool

from agent_logging import logForDebugging

from .estimate import Tf, bytesPerTokenForModel, dIn, kM
from .models import (
    DEFAULT_BYTES_PER_TOKEN,
    canonicalModelName,
    resolveModel,
)
from .usage import anchorToDict, findLastUsageAnchor

CATEGORY_NAMES = (
    "system_prompt",
    "system_tools",
    "mcp_tools",
    "mcp_instructions",
    "deferred_mcp_tools",
    "deferred_system_tools",
    "agents",
    "memory_files",
    "skills",
    "slash_commands",
    "messages",
    "autocompact_buffer",
    "compact_buffer",
    "free_space",
)
FIXED_CATEGORY_NAMES = CATEGORY_NAMES[:10]
NAMED_CATEGORY_NAMES = ("mcp_tools", "memory_files", "agents", "skills")
TOOL_CATEGORY_NAMES = ("system_tools", "deferred_mcp_tools", "deferred_system_tools")

_SOURCE_KEYS = (
    "model_requested",
    "messages_provider",
    "system_prompt",
    "tools",
    "mcp_tools",
    "mcp_instructions",
    "deferred_mcp_tools",
    "deferred_system_tools",
    "agents",
    "memory_files",
    "skills",
    "slash_commands",
)

_lock = threading.RLock()
_sources: dict = {
    "model_requested": None,
    "messages_provider": None,
    "system_prompt": "",
    "tools": (),
    "mcp_tools": (),
    "mcp_instructions": "",
    "deferred_mcp_tools": (),
    "deferred_system_tools": (),
    "agents": (),
    "memory_files": (),
    "skills": (),
    "slash_commands": "",
}
_state = {"anchor_provider": None, "last_exact_method": None}


def _compactJson(value) -> str:
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, default=str
    )


def _nowIso() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


# ---------------------------------------------------------------- 配置

def configureContextSources(**sources) -> None:
    """注册各类别的来源。默认全部为空/0，调用方只传自己有的。"""
    with _lock:
        for key, value in sources.items():
            if key in _SOURCE_KEYS:
                _sources[key] = value


def setAnchorProvider(provider) -> None:
    """tracking 注册"取内存锚点"的函数，避免 context_usage 反向依赖 tracking。"""
    with _lock:
        _state["anchor_provider"] = provider


def _source(key):
    with _lock:
        return _sources.get(key)


# ---------------------------------------------------------------- 类别来源 → 估算

def _toolJson(tool) -> dict:
    if isinstance(tool, dict):
        return tool
    try:
        return convert_to_openai_tool(tool)
    except Exception:
        return {}


def _toolTokens(tools, bytesPerToken: int) -> int:
    return sum(kM(_compactJson(_toolJson(tool)), bytesPerToken) for tool in tools or [])


def _normalizeEntries(entries) -> list[dict]:
    """具名条目统一成 [{"name", "content"}]。"""
    normalized = []
    for entry in entries or []:
        if isinstance(entry, dict):
            name = str(entry.get("name") or "")
            content = entry.get("content")
            if content is None:
                content = entry.get("text") or ""
        else:
            name = str(entry)
            content = str(entry)
        normalized.append({"name": name, "content": str(content)})
    return normalized


def _entryText(entries: list[dict]) -> str:
    return "\n\n".join(
        f"{entry['name']}\n{entry['content']}".strip() for entry in entries
    )


def _categoryInputs(bytesPerToken: int) -> dict:
    """每个固定类别的本地估算值、差分计数载荷、具名明细。"""
    with _lock:
        sources = dict(_sources)

    inputs: dict[str, dict] = {}

    system_text = str(sources.get("system_prompt") or "")
    inputs["system_prompt"] = {
        "tokens": kM(system_text, bytesPerToken),
        "payload": {"kind": "system", "value": system_text},
        "items": None,
    }

    tools = list(sources.get("tools") or ())
    inputs["system_tools"] = {
        "tokens": _toolTokens(tools, bytesPerToken),
        "payload": {"kind": "tools", "value": tools},
        "items": None,
    }

    for name in NAMED_CATEGORY_NAMES:
        entries = _normalizeEntries(sources.get(name) or ())
        inputs[name] = {
            "tokens": sum(kM(entry["content"], bytesPerToken) for entry in entries),
            "payload": {"kind": "text", "value": _entryText(entries)},
            "items": [
                {"name": entry["name"], "tokens": kM(entry["content"], bytesPerToken)}
                for entry in entries
            ],
        }

    instructions = str(sources.get("mcp_instructions") or "")
    inputs["mcp_instructions"] = {
        "tokens": kM(instructions, bytesPerToken),
        "payload": {"kind": "text", "value": instructions},
        "items": None,
    }

    for name in ("deferred_mcp_tools", "deferred_system_tools"):
        deferred = list(sources.get(name) or ())
        inputs[name] = {
            "tokens": _toolTokens(deferred, bytesPerToken),
            "payload": {"kind": "tools", "value": deferred},
            "items": None,
        }

    slash = str(sources.get("slash_commands") or "")
    inputs["slash_commands"] = {
        "tokens": kM(slash, bytesPerToken),
        "payload": {"kind": "text", "value": slash},
        "items": None,
    }
    return inputs


# ---------------------------------------------------------------- 公式（纯函数）

def _categoryTokens(entry) -> tuple[int, bool, str, dict | None]:
    if isinstance(entry, dict):
        tokens = int(entry.get("tokens") or 0)
        is_estimated = bool(entry.get("is_estimated", True))
        method = entry.get("method") or ("local_estimate" if is_estimated else "exact_count")
        return tokens, is_estimated, str(method), entry.get("detail")
    return int(entry or 0), True, "local_estimate", None


def qmo(messages, *, anchor, fixed_items: dict, model_info, messages_exact=None) -> dict:
    """分类账本 + 混合总量（纯函数，不读环境、不发请求）。"""
    bytes_per_token = (
        model_info.bytes_per_token if model_info is not None else DEFAULT_BYTES_PER_TOKEN
    )
    window = model_info.context_window if model_info is not None else None
    autocompact_buffer = model_info.autocompact_buffer if model_info is not None else 0
    output_reserve = model_info.output_reserve if model_info is not None else 0
    buffer = int(autocompact_buffer) + int(output_reserve)

    categories: list[dict] = []
    fixed = 0
    for name in FIXED_CATEGORY_NAMES:
        tokens, is_estimated, method, detail = _categoryTokens(fixed_items.get(name, 0))
        fixed += tokens
        entry = {
            "name": name,
            "tokens": tokens,
            "is_estimated": is_estimated,
            "method": method,
        }
        if detail:
            entry["detail"] = detail
        categories.append(entry)

    available = None if window is None else max(0, int(window) - fixed - buffer)

    sequence = list(messages or [])
    new_tokens = 0
    new_count = 0
    if messages_exact is not None:
        messages_raw = int(messages_exact)
        messages_tokens = messages_raw if available is None else min(messages_raw, available)
        is_total_estimated = False
        messages_is_estimated = False
        messages_method = "exact_count"
        detail = {"exact_count": messages_raw}
    elif anchor is not None:
        new_tokens, new_count = dIn(sequence, bytes_per_token, anchor=anchor)
        api_part = max(0, int(anchor.input_tokens) - fixed)
        messages_raw = api_part + new_tokens
        messages_tokens = messages_raw if available is None else min(messages_raw, available)
        is_total_estimated = False
        messages_is_estimated = new_tokens > 0
        messages_method = "api_usage"
        detail = {"api_usage": api_part, "local_estimate": new_tokens}
    else:
        new_tokens, new_count = Tf(sequence, bytes_per_token), len(sequence)
        messages_raw = new_tokens
        messages_tokens = messages_raw if available is None else min(messages_raw, available)
        is_total_estimated = True
        messages_is_estimated = True
        messages_method = "local_estimate"
        detail = {"local_estimate": new_tokens}

    total_tokens = fixed + messages_tokens
    over_limit = None if available is None else messages_raw > available
    free_space = None if available is None else max(0, available - messages_tokens)
    percentage = None if not window else round(100 * total_tokens / int(window), 1)

    categories.append(
        {
            "name": "messages",
            "tokens": messages_tokens,
            "raw_tokens": messages_raw,
            "is_estimated": messages_is_estimated,
            "method": messages_method,
            "detail": detail,
            "new_messages_tokens": new_tokens,
            "new_messages_count": new_count,
        }
    )
    categories.append(
        {
            "name": "autocompact_buffer",
            "tokens": int(autocompact_buffer),
            "is_estimated": False,
            "method": "config",
        }
    )
    categories.append(
        {
            "name": "compact_buffer",
            "tokens": int(output_reserve),
            "is_estimated": False,
            "method": "config",
        }
    )
    categories.append(
        {
            "name": "free_space",
            "tokens": int(free_space or 0),
            "is_estimated": False,
            "method": "config",
        }
    )

    return {
        "context_window": window,
        "bytes_per_token": bytes_per_token,
        "fixed": fixed,
        "buffer": buffer,
        "available": available,
        "messages_tokens": messages_tokens,
        "messages_tokens_raw": messages_raw,
        "total_tokens": total_tokens,
        "is_total_estimated": is_total_estimated,
        "over_limit": over_limit,
        "anchor": anchorToDict(anchor) if anchor is not None else None,
        "new_messages_tokens": new_tokens,
        "new_messages_count": new_count,
        "categories": categories,
        "free_space": free_space,
        "percentage": percentage,
    }


# ---------------------------------------------------------------- 采集

def _messagesFor(session_id) -> list:
    provider = _source("messages_provider")
    if provider is None:
        return []
    try:
        return list(provider(session_id) or [])
    except Exception as e:  # noqa: BLE001 - 取不到消息就按空上下文算
        logForDebugging(
            f"messages_provider failed: {e}", {"level": "warn", "category": "context"}
        )
        return []


def _resolveAnchor(session_id, sequence, anchor):
    if anchor is not None:
        return anchor
    provider = _state.get("anchor_provider")
    if provider is not None:
        try:
            found = provider(session_id)
        except Exception:
            found = None
        if found is not None:
            return found
    return findLastUsageAnchor(sequence)


def collectContextData(
    session_id, messages=None, *, exact=False, anchor=None, model=None
) -> dict:
    """取锚点、算各类别、调 qmo，组装成账本（exact=True 时走差分计数）。"""
    sequence = list(messages) if messages is not None else _messagesFor(session_id)
    model_requested = _source("model_requested")
    resolved_anchor = _resolveAnchor(session_id, sequence, anchor)
    requested_name = model or (resolved_anchor.model if resolved_anchor else None) or model_requested
    model_info = resolveModel(requested_name)
    bytes_per_token = bytesPerTokenForModel(requested_name)

    inputs = _categoryInputs(bytes_per_token)
    fixed_items: dict[str, dict] = {}
    for name in FIXED_CATEGORY_NAMES:
        fixed_items[name] = {
            "tokens": inputs[name]["tokens"],
            "is_estimated": True,
            "method": "local_estimate",
        }

    count_method = "local_estimate"
    count_requests = 0
    messages_exact = None

    if exact:
        from .count_tokens import differentialCount, setCountSession

        payloads = {
            name: inputs[name]["payload"]
            for name in FIXED_CATEGORY_NAMES
            if inputs[name]["payload"] is not None
        }
        setCountSession(session_id)
        try:
            diff = differentialCount(requested_name, sequence, categories=payloads)
        except Exception as e:  # noqa: BLE001 - 精确模式失败退回估算
            logForDebugging(
                f"exact count failed, fallback to estimate: {e}",
                {"level": "warn", "category": "token"},
            )
            diff = {"categories": {}, "messages": None, "total": None, "requests": 0, "failed": ["all"], "method": None}
        count_requests = int(diff.get("requests") or 0)
        if diff.get("total") is not None:
            for name in FIXED_CATEGORY_NAMES:
                value = diff["categories"].get(name)
                if value is not None:
                    fixed_items[name] = {
                        "tokens": int(value),
                        "is_estimated": False,
                        "method": "exact_count",
                    }
            messages_exact = diff.get("messages")
            if messages_exact is None:
                # 某个固定类别计数失败：用本地估算补齐后反推 messages
                estimated_sum = sum(
                    item["tokens"] for item in fixed_items.values()
                )
                messages_exact = max(0, int(diff["total"]) - estimated_sum)
            method = diff.get("method")
            if method:
                with _lock:
                    _state["last_exact_method"] = method
            with _lock:
                count_method = _state["last_exact_method"] or "count_tokens"
        else:
            logForDebugging(
                "exact count total unavailable, fallback to local estimate",
                {"level": "warn", "category": "token"},
            )

    core = qmo(
        sequence,
        anchor=resolved_anchor,
        fixed_items=fixed_items,
        model_info=model_info,
        messages_exact=messages_exact,
    )

    named = {name: inputs[name]["items"] or [] for name in NAMED_CATEGORY_NAMES}
    effective_model = canonicalModelName(requested_name) if requested_name else None
    ledger = {
        "session_id": str(session_id),
        "model": effective_model or model_requested or "unknown",
        "model_requested": model_requested,
        "model_known": model_info is not None,
        "count_method": count_method,
        "count_requests": count_requests,
        "measured_at": _nowIso(),
        "message_count": len(sequence),
        "mcp_tools": named["mcp_tools"],
        "memory_files": named["memory_files"],
        "agents": named["agents"],
        "skills": named["skills"],
    }
    ledger.update(core)
    return ledger


# ---------------------------------------------------------------- 对外结构

def ead(ledger) -> dict:
    """内部映射：账本 → UI 结构。"""
    window = ledger.get("context_window")
    buffer = ledger.get("buffer") or 0
    return {
        "model": ledger.get("model"),
        "total_tokens": ledger.get("total_tokens"),
        "raw_max_tokens": window,
        "percentage": ledger.get("percentage"),
        "over_limit": ledger.get("over_limit"),
        "categories": ledger.get("categories") or [],
        # 只增不改的附加字段
        "model_requested": ledger.get("model_requested"),
        "model_known": ledger.get("model_known"),
        "effective_max_tokens": None if window is None else max(0, int(window) - int(buffer)),
        "available": ledger.get("available"),
        "messages_tokens": ledger.get("messages_tokens"),
        "fixed": ledger.get("fixed"),
        "buffer": buffer,
        "free_space": ledger.get("free_space"),
        "is_total_estimated": ledger.get("is_total_estimated"),
        "anchor": ledger.get("anchor"),
        "count_method": ledger.get("count_method"),
        "count_requests": ledger.get("count_requests"),
        "measured_at": ledger.get("measured_at"),
    }


def buildContextUsage(ledger) -> dict:
    """对外的构建函数：4.6 的结构 + 四组具名条目数组。"""
    usage = ead(ledger)
    for name in NAMED_CATEGORY_NAMES:
        usage[name] = list(ledger.get(name) or [])
    return usage


def shouldAutocompact(usage, *, threshold=0.85) -> bool:
    """只判断不压缩：消息 tokens 是否逼近可用窗口。"""
    if not usage:
        return False
    available = usage.get("available")
    messages = usage.get("messages_tokens")
    if available is None or messages is None:
        return False
    return int(messages) >= float(available) * float(threshold)


def usageFromMessages(messages, *, model=None, exact=False) -> dict:
    """便捷入口：没有会话（例如离线分析）时直接对消息列表算账本。"""
    return collectContextData(
        "adhoc", list(messages or []), exact=exact, model=model
    )


def _resetContextForTests() -> None:
    with _lock:
        _sources.update(
            {
                "model_requested": None,
                "messages_provider": None,
                "system_prompt": "",
                "tools": (),
                "mcp_tools": (),
                "mcp_instructions": "",
                "deferred_mcp_tools": (),
                "deferred_system_tools": (),
                "agents": (),
                "memory_files": (),
                "skills": (),
                "slash_commands": "",
            }
        )
        _state["anchor_provider"] = None
        _state["last_exact_method"] = None


# 语义别名
computeContextLedger = qmo
mapContextUsage = ead
