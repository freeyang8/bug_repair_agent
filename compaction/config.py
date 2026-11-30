"""压缩阈值与常量。所有环境变量都在函数内读取，import 时无 IO。"""
from __future__ import annotations

import json
import math
import os

# ---------------------------------------------------------------- 阈值
WARN_MARGIN = 33_000        # warn    = W - 33000
COMPACT_MARGIN = 13_000     # compact = W - 13000
BLOCKED_MARGIN = 3_000      # blocked = W - 3000

# ---------------------------------------------------------------- 重试与预算
bee = 3                     # Prompt Too Long 最多重试 3 次
compactionApiAttemptsLeft = 2
KEEP_RECENT_TOKENS = 0      # 保留段的 Token 预算；0 = 只留摘要（附件除外）
EARLIER_MESSAGES_TOKEN_BUDGET = 10_000
COMPACT_EARLIER_MESSAGES_MODE = "off"
keepRecent = 3              # 微压缩保留最近 3 条 tool_result
MAX_MEDIA_BYTES = 10 * 1024 * 1024
COMPACT_SUMMARY_MAX_TOKENS = 4096

EARLIER_MESSAGES_MODES = ("messages", "messages_and_replies", "off")

_FALSE_VALUES = {"0", "false", "no", "off"}


def _flag(name: str, default: bool = True) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw not in _FALSE_VALUES


def _intEnv(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return int(default)
    try:
        return int(float(raw))
    except ValueError:
        return int(default)


def isAutoCompactEnabled() -> bool:
    return _flag("COMPACT_AUTO", True)


def isMicrocompactEnabled() -> bool:
    return _flag("COMPACT_MICROCOMPACT", True)


def keepRecentTokens() -> int:
    return max(0, _intEnv("COMPACT_KEEP_RECENT_TOKENS", KEEP_RECENT_TOKENS))


def earlierMessagesBudget() -> int:
    return max(0, int(EARLIER_MESSAGES_TOKEN_BUDGET))


def earlierMessagesMode() -> str:
    raw = (os.environ.get("COMPACT_EARLIER_MESSAGES_MODE") or "").strip().lower()
    if raw in EARLIER_MESSAGES_MODES:
        return raw
    return COMPACT_EARLIER_MESSAGES_MODE


def microcompactKeepRecent() -> int:
    return max(0, _intEnv("MICROCOMPACT_KEEP_RECENT", keepRecent))


# ---------------------------------------------------------------- 窗口与阈值

def _resolveModel(model):
    if model:
        return model
    try:
        from .access import model as access_model

        return access_model()
    except Exception:
        return None


def _modelWindow(model):
    try:
        from token_management.models import contextWindowFor

        found = contextWindowFor(model)
    except Exception:
        found = None
    if not found:
        return None
    try:
        return math.floor(int(found))
    except (TypeError, ValueError):
        return None


def autoCompactWindow(model=None) -> dict:
    """配置收集器：override → 模型表 → 未知。阈值一律基于 floor 后的 W。"""
    resolved = _resolveModel(model)
    result = {
        "model": resolved,
        "contextWindow": None,
        "warnThreshold": None,
        "compactThreshold": None,
        "blockedThreshold": None,
        "autoCompactEnabled": isAutoCompactEnabled(),
        "source": "unknown",
    }

    window = None
    source = "unknown"
    raw = (os.environ.get("COMPACT_WINDOW_OVERRIDE") or "").strip()
    if raw:
        try:
            window = math.floor(float(raw))
            source = "override"
        except ValueError:
            window = None

    if window is None:
        window = _modelWindow(resolved)
        if window is not None:
            source = "model"

    if window is None:
        return result

    result.update(
        {
            "contextWindow": window,
            "warnThreshold": window - WARN_MARGIN,
            "compactThreshold": window - COMPACT_MARGIN,
            "blockedThreshold": window - BLOCKED_MARGIN,
            "source": source,
        }
    )
    return result


def levelFor(tokens: int, window: dict | None) -> str:
    """ok / warn / compact / blocked / unknown。"""
    window = window or {}
    blocked = window.get("blockedThreshold")
    compact = window.get("compactThreshold")
    warn = window.get("warnThreshold")
    if blocked is None or compact is None or warn is None:
        return "unknown"
    tokens = int(tokens or 0)
    if tokens >= blocked:
        return "blocked"
    if tokens >= compact:
        return "compact"
    if tokens >= warn:
        return "warn"
    return "ok"


# ---------------------------------------------------------------- Token 估算

def estimateTokens(messages) -> int:
    """消息列表的本地估算：优先借 token_management，失败退回 bytes/3。"""
    sequence = list(messages or [])
    try:
        from token_management.estimate import Tf

        return int(Tf(sequence, 3))
    except Exception:
        return _fallbackTokens(sequence)


def estimateText(text) -> int:
    if text is None:
        return 0
    payload = text if isinstance(text, str) else str(text)
    if not payload:
        return 0
    try:
        from token_management.estimate import kM

        return int(kM(payload, 3))
    except Exception:
        return int(math.ceil(len(payload.encode("utf-8")) / 3))


def _jsonText(value) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, default=str)
    except Exception:
        return str(value)


def _fallbackTokens(messages) -> int:
    total = 0
    for message in messages:
        content = getattr(message, "content", "")
        text = content if isinstance(content, str) else _jsonText(content)
        total += int(math.ceil(len(str(text).encode("utf-8")) / 3))
        for call in getattr(message, "tool_calls", None) or []:
            args = call.get("args") if isinstance(call, dict) else getattr(call, "args", None)
            total += int(math.ceil(len(_jsonText(args or {}).encode("utf-8")) / 3))
    return total


def _resetConfigForTests() -> None:
    """配置没有模块级状态（全部读环境变量），保留空实现供 resetForTests 调用。"""
    return None
