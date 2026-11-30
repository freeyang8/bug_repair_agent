"""压缩阈值、常量与错误码。"""
import pytest

from compaction import config as cfg
from compaction.errors import (
    ERROR_MESSAGES,
    AbortSignal,
    BlockedError,
    CompactionError,
    blockedMessage,
    precompactBlockedMessage,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in (
        "COMPACT_AUTO",
        "COMPACT_WINDOW_OVERRIDE",
        "COMPACT_KEEP_RECENT_TOKENS",
        "COMPACT_EARLIER_MESSAGES_MODE",
        "COMPACT_MICROCOMPACT",
        "MICROCOMPACT_KEEP_RECENT",
    ):
        monkeypatch.delenv(key, raising=False)


def test_window_override_thresholds():
    import os

    os.environ["COMPACT_WINDOW_OVERRIDE"] = "100000"
    window = cfg.autoCompactWindow("deepseek-chat")
    assert window["contextWindow"] == 100000
    assert window["warnThreshold"] == 67000
    assert window["compactThreshold"] == 87000
    assert window["blockedThreshold"] == 97000
    assert window["source"] == "override"
    assert window["autoCompactEnabled"] is True


def test_window_override_floors_float(monkeypatch):
    monkeypatch.setenv("COMPACT_WINDOW_OVERRIDE", "99999.7")
    window = cfg.autoCompactWindow("deepseek-chat")
    assert window["contextWindow"] == 99999
    assert window["warnThreshold"] == 99999 - 33000
    assert window["compactThreshold"] == 99999 - 13000
    assert window["blockedThreshold"] == 99999 - 3000


def test_window_from_model_table(monkeypatch):
    window = cfg.autoCompactWindow("deepseek-chat")
    assert window["contextWindow"] == 1000000
    assert window["source"] == "model"
    assert window["warnThreshold"] == 967000
    assert window["compactThreshold"] == 987000
    assert window["blockedThreshold"] == 997000


def test_unknown_model_has_no_thresholds(monkeypatch):
    window = cfg.autoCompactWindow("gpt-unknown")
    assert window["contextWindow"] is None
    assert window["warnThreshold"] is None
    assert window["compactThreshold"] is None
    assert window["blockedThreshold"] is None
    assert window["source"] == "unknown"


def test_auto_compact_can_be_disabled(monkeypatch):
    monkeypatch.setenv("COMPACT_AUTO", "0")
    assert cfg.autoCompactWindow("deepseek-chat")["autoCompactEnabled"] is False
    monkeypatch.setenv("COMPACT_AUTO", "1")
    assert cfg.autoCompactWindow("deepseek-chat")["autoCompactEnabled"] is True


def test_flags_and_env_budgets(monkeypatch):
    assert cfg.isMicrocompactEnabled() is True
    monkeypatch.setenv("COMPACT_MICROCOMPACT", "0")
    assert cfg.isMicrocompactEnabled() is False

    assert cfg.keepRecentTokens() == 0
    monkeypatch.setenv("COMPACT_KEEP_RECENT_TOKENS", "100000")
    assert cfg.keepRecentTokens() == 100000

    assert cfg.microcompactKeepRecent() == 3
    monkeypatch.setenv("MICROCOMPACT_KEEP_RECENT", "1")
    assert cfg.microcompactKeepRecent() == 1

    assert cfg.earlierMessagesMode() == "off"
    monkeypatch.setenv("COMPACT_EARLIER_MESSAGES_MODE", "messages")
    assert cfg.earlierMessagesMode() == "messages"
    monkeypatch.setenv("COMPACT_EARLIER_MESSAGES_MODE", "bogus")
    assert cfg.earlierMessagesMode() == "off"


def test_constants():
    assert cfg.WARN_MARGIN == 33000
    assert cfg.COMPACT_MARGIN == 13000
    assert cfg.BLOCKED_MARGIN == 3000
    assert cfg.bee == 3
    assert cfg.compactionApiAttemptsLeft == 2
    assert cfg.KEEP_RECENT_TOKENS == 0
    assert cfg.EARLIER_MESSAGES_TOKEN_BUDGET == 10000
    assert cfg.MAX_MEDIA_BYTES == 10 * 1024 * 1024
    assert cfg.COMPACT_SUMMARY_MAX_TOKENS == 4096


def test_level_for():
    window = {"warnThreshold": 67000, "compactThreshold": 87000, "blockedThreshold": 97000}
    assert cfg.levelFor(1000, window) == "ok"
    assert cfg.levelFor(67000, window) == "warn"
    assert cfg.levelFor(87000, window) == "compact"
    assert cfg.levelFor(97000, window) == "blocked"
    assert cfg.levelFor(1000, {}) == "unknown"


def test_estimate_tokens_and_text():
    from langchain_core.messages import HumanMessage

    assert cfg.estimateTokens([HumanMessage(content="你好")]) == 2
    assert cfg.estimateTokens([]) == 0
    assert cfg.estimateText("abc") == 1
    assert cfg.estimateText("") == 0
    assert cfg.estimateText(None) == 0


def test_error_messages_verbatim():
    assert ERROR_MESSAGES["not_enough_messages"] == "Not enough messages to compact."
    assert (
        ERROR_MESSAGES["no_summary_block"]
        == "Failed to generate conversation summary - the model's reply has no <summary> block"
    )
    assert ERROR_MESSAGES["empty_summary"] == "summarization produced empty response"
    assert ERROR_MESSAGES["media_too_large"] == "media_too_large"
    assert (
        ERROR_MESSAGES["interrupted"]
        == "Compaction interrupted · This may be due to network issues — please try again."
    )
    assert (
        ERROR_MESSAGES["conversation_too_long"]
        == "Conversation too long. Press esc twice to go up a few messages and try again."
    )
    assert ERROR_MESSAGES["dangling_preserved_graph"] == "Compaction produced a dangling preserved graph"
    assert precompactBlockedMessage("policy") == "Compaction blocked by PreCompact hook: policy"
    assert blockedMessage(98000, 97000) == "Context window blocked: 98000 >= 97000"


def test_error_class_shapes():
    err = CompactionError("not_enough_messages")
    assert err.code == "not_enough_messages"
    assert err.message == "Not enough messages to compact."
    assert str(err) == err.message
    assert err.reason is None
    assert err.to_dict()["error_code"] == "not_enough_messages"

    blocked = BlockedError(tokens=98000, threshold=97000)
    assert isinstance(blocked, CompactionError)
    assert blocked.code == "context_blocked"
    assert blocked.message == "Context window blocked: 98000 >= 97000"
    assert blocked.tokens == 98000 and blocked.threshold == 97000


def test_abort_signal():
    signal = AbortSignal()
    assert signal.aborted is False
    signal.abort()
    assert signal.aborted is True
    signal.reset()
    assert signal.aborted is False
