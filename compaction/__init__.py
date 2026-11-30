"""上下文压缩：全量压缩（compact）+ 工具结果微压缩（microcompact）。

两套机制分属不同模块、不同数据结构、不同阈值，互不替代：
  - compact：把旧消息压成一条摘要边界，重写 LangGraph state（不可逆，但 transcript 保留全量）
  - micro：把旧 tool_result 原位替换成占位符，可按键恢复（可逆，零模型调用）

通过 access.py 的注入访问器读写图状态，不 import agent_loop / server / session_store。
"""
from .access import configureCompaction
from .boundary import (
    G4n,
    R9n,
    VWe,
    computeMessagesToKeep,
    kOi,
    m9n,
    qho,
    validatePreservedGraph,
)
from .compact import O_s, bJ, beforeTurn, selectTemplate, status
from .config import (
    BLOCKED_MARGIN,
    COMPACT_EARLIER_MESSAGES_MODE,
    COMPACT_MARGIN,
    COMPACT_SUMMARY_MAX_TOKENS,
    EARLIER_MESSAGES_TOKEN_BUDGET,
    KEEP_RECENT_TOKENS,
    MAX_MEDIA_BYTES,
    WARN_MARGIN,
    autoCompactWindow,
    bee,
    compactionApiAttemptsLeft,
    earlierMessagesMode,
    estimateText,
    estimateTokens,
    isAutoCompactEnabled,
    isMicrocompactEnabled,
    keepRecentTokens,
    levelFor,
    microcompactKeepRecent,
)
from .errors import (
    ERROR_MESSAGES,
    AbortSignal,
    BlockedError,
    CompactionError,
    blockedMessage,
    precompactBlockedMessage,
)
from .hooks import Udt, clearPreCompactHooks, registerPreCompactHook, x9n
from .micro import (
    Cfo,
    FRi,
    Ysl,
    hint,
    maybeMicrocompact,
    persist,
    replaceToolResults,
    restoreToolResult,
)
from .prompts import (
    BOUNDARY_EPILOGUE,
    BOUNDARY_PREAMBLE,
    HEADER,
    HRi,
    Ihe,
    NOTE,
    PLACEHOLDER,
    SUMMARY_FORMAT,
    TOOL_BAN,
    TOOL_BAN_END,
    TRUNCATION_META,
    Eas,
    compactToolPolicy,
    l4n,
    renderConversation,
    vas,
)
from .summary import A9n, AWe, RM, Whe, _4n, isPromptTooLong, mOi, runSummaryLoop

__all__ = [
    # access
    "configureCompaction",
    # config
    "BLOCKED_MARGIN",
    "COMPACT_EARLIER_MESSAGES_MODE",
    "COMPACT_MARGIN",
    "COMPACT_SUMMARY_MAX_TOKENS",
    "EARLIER_MESSAGES_TOKEN_BUDGET",
    "KEEP_RECENT_TOKENS",
    "MAX_MEDIA_BYTES",
    "WARN_MARGIN",
    "autoCompactWindow",
    "bee",
    "compactionApiAttemptsLeft",
    "earlierMessagesMode",
    "estimateText",
    "estimateTokens",
    "isAutoCompactEnabled",
    "isMicrocompactEnabled",
    "keepRecentTokens",
    "levelFor",
    "microcompactKeepRecent",
    # errors
    "ERROR_MESSAGES",
    "AbortSignal",
    "BlockedError",
    "CompactionError",
    "blockedMessage",
    "precompactBlockedMessage",
    # prompts
    "BOUNDARY_EPILOGUE",
    "BOUNDARY_PREAMBLE",
    "HEADER",
    "HRi",
    "Ihe",
    "NOTE",
    "PLACEHOLDER",
    "SUMMARY_FORMAT",
    "TOOL_BAN",
    "TOOL_BAN_END",
    "TRUNCATION_META",
    "Eas",
    "compactToolPolicy",
    "l4n",
    "renderConversation",
    "vas",
    # hooks
    "Udt",
    "clearPreCompactHooks",
    "registerPreCompactHook",
    "x9n",
    # summary
    "A9n",
    "AWe",
    "RM",
    "Whe",
    "_4n",
    "isPromptTooLong",
    "mOi",
    "runSummaryLoop",
    # boundary
    "G4n",
    "R9n",
    "VWe",
    "computeMessagesToKeep",
    "kOi",
    "m9n",
    "qho",
    "validatePreservedGraph",
    # compact
    "O_s",
    "bJ",
    "beforeTurn",
    "selectTemplate",
    "status",
    # micro
    "Cfo",
    "FRi",
    "Ysl",
    "hint",
    "maybeMicrocompact",
    "persist",
    "replaceToolResults",
    "restoreToolResult",
    # tests
    "resetForTests",
]


def resetForTests() -> None:
    """复位所有模块级状态（仅测试用）。幂等、不抛异常。"""
    for reset in (_resetAccess, _resetHooks, _resetCompact, _resetMicro):
        try:
            reset()
        except Exception:
            pass


def _resetAccess() -> None:
    from .access import _resetAccessForTests

    _resetAccessForTests()


def _resetHooks() -> None:
    from .hooks import clearPreCompactHooks

    clearPreCompactHooks()


def _resetCompact() -> None:
    from .compact import _resetCompactForTests

    _resetCompactForTests()


def _resetMicro() -> None:
    from .micro import _resetMicroForTests

    _resetMicroForTests()
