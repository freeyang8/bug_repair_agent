"""压缩错误码与文案（文案按规范原样保留，不要改写）。"""
from __future__ import annotations


def precompactBlockedMessage(blocked_by) -> str:
    return f"Compaction blocked by PreCompact hook: {blocked_by}"


def blockedMessage(tokens, threshold) -> str:
    return f"Context window blocked: {tokens} >= {threshold}"


# 固定文案表：code -> message
ERROR_MESSAGES = {
    "precompact_blocked": "Compaction blocked by PreCompact hook: {blockedBy}",
    "not_enough_messages": "Not enough messages to compact.",
    "no_summary_block": "Failed to generate conversation summary - the model's reply has no <summary> block",
    "empty_summary": "summarization produced empty response",
    "media_too_large": "media_too_large",
    "aborted": "Compaction aborted",
    "interrupted": "Compaction interrupted · This may be due to network issues — please try again.",
    "conversation_too_long": "Conversation too long. Press esc twice to go up a few messages and try again.",
    "dangling_preserved_graph": "Compaction produced a dangling preserved graph",
    "context_blocked": "Context window blocked: {tokens} >= {threshold}",
}


class CompactionError(Exception):
    """压缩失败：code 用于程序判断，message 用于展示（原文案）。"""

    def __init__(self, code: str, message: str | None = None, *, reason: str | None = None):
        text = message or ERROR_MESSAGES.get(code, code)
        super().__init__(text)
        self.code = str(code)
        self.message = text
        self.reason = reason

    def to_dict(self) -> dict:
        return {"error_code": self.code, "message": self.message, "reason": self.reason}


class BlockedError(CompactionError):
    """上下文超过阻断线：本轮不调用模型，提示先手动压缩。"""

    def __init__(self, tokens=None, threshold=None, *, message=None, reason=None):
        super().__init__(
            "context_blocked",
            message or blockedMessage(tokens, threshold),
            reason=reason,
        )
        self.tokens = tokens
        self.threshold = threshold


class AbortSignal:
    """最小取消信号：beforeTurn / O_s / runSummaryLoop 都会检查它。"""

    def __init__(self) -> None:
        self.aborted = False

    def abort(self) -> None:
        self.aborted = True

    def reset(self) -> None:
        self.aborted = False


def abortIfRequested(signal) -> None:
    if signal is not None and getattr(signal, "aborted", False):
        raise CompactionError("aborted", ERROR_MESSAGES["aborted"], reason="aborted")


def _resetErrorsForTests() -> None:
    return None
