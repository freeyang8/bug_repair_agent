"""摘要请求、解析与重试。"""
import pytest
from langchain_core.messages import AIMessage, HumanMessage

from compaction import summary
from compaction.errors import AbortSignal, CompactionError
from compaction.prompts import compactToolPolicy, l4n
from compaction.summary import A9n, AWe, RM, Whe, _4n, isPromptTooLong, mOi, runSummaryLoop
from compaction_fakes import (
    SUMMARY_EMPTY,
    SUMMARY_NO_BLOCK,
    SUMMARY_OK,
    RecordingLLM,
    install,
)


class BadRequestError(Exception):
    pass


class AbortingLLM(RecordingLLM):
    def __init__(self, signal):
        super().__init__([SUMMARY_OK])
        self.signal = signal

    def invoke(self, messages, **kwargs):
        response = super().invoke(messages, **kwargs)
        self.signal.abort()
        return response


def _ten_groups():
    messages = []
    for index in range(10):
        messages.append(HumanMessage(content=f"问{index}"))
        messages.append(AIMessage(content=f"答{index}"))
    return messages


@pytest.fixture()
def ctx(tmp_path):
    app, llm, persisted = install(tmp_path)
    return app, llm, persisted


def test_request_shape():
    request = _4n(
        kind="full",
        summaryRequest=["m1", "m2"],
        forkContextMessages=["c1"],
        context={"foo": "bar"},
    )
    assert request["promptMessages"] == ["m1", "m2"]
    assert request["cacheSafeParams"] == {"foo": "bar", "forkContextMessages": ["c1"]}
    assert request["canUseTool"] is compactToolPolicy
    assert request["querySource"] == "compact"
    assert request["forkLabel"] == "reactive-compact"
    assert request["maxTurns"] == 1
    assert request["compactionRequestKind"] == "full"
    assert request["skipTranscript"] is True
    assert request["skipCacheWrite"] is True
    assert set(request) == {
        "promptMessages",
        "cacheSafeParams",
        "canUseTool",
        "querySource",
        "forkLabel",
        "maxTurns",
        "compactionRequestKind",
        "skipTranscript",
        "skipCacheWrite",
    }


def test_RM_calls_model_once_without_tools(ctx):
    _, llm, _ = ctx
    params = _4n(kind="full", summaryRequest=[HumanMessage(content="x")], forkContextMessages=[], context=None)
    response = RM(params)
    assert isinstance(response, AIMessage)
    assert len(llm.calls) == 1
    assert "tools" not in llm.calls[0]["kwargs"]
    assert llm.calls[0]["kwargs"]["max_tokens"] == 4096


def test_RM_rejects_wrong_max_turns(ctx):
    params = _4n(kind="full", summaryRequest=[], forkContextMessages=[], context=None)
    params["maxTurns"] = 2
    with pytest.raises(ValueError):
        RM(params)


def test_AWe_picks_last_summary_block():
    assert AWe(["a", "<summary>x</summary>", "b"]) == "<summary>x</summary>"
    assert AWe(["a", "b"]) is None
    assert AWe([]) is None


def test_mOi_normalizes():
    assert mOi("<analysis>t</analysis><summary>\n正文\n</summary>") == "Summary:\n正文"
    assert mOi("<analysis>多行\n分析</analysis>\n<summary>要点</summary>") == "Summary:\n要点"


def test_is_prompt_too_long():
    assert isPromptTooLong(BadRequestError("boom")) is True
    assert isPromptTooLong(Exception("prompt is too long")) is True
    assert isPromptTooLong(Exception("maximum context length exceeded")) is True
    assert isPromptTooLong(ConnectionError("connection reset")) is False


def test_run_summary_loop_success(ctx):
    _, llm, _ = ctx
    llm.outcomes = [SUMMARY_OK]
    text, attempts = runSummaryLoop("s", _ten_groups(), template=l4n)
    assert text.startswith("Summary:\n")
    assert "用户叫小明" in text
    assert attempts == 0
    assert len(llm.calls) == 1


def test_run_summary_loop_retries_missing_block(ctx):
    _, llm, _ = ctx
    llm.outcomes = [SUMMARY_NO_BLOCK, SUMMARY_OK]
    text, _ = runSummaryLoop("s", _ten_groups(), template=l4n)
    assert text.startswith("Summary:")
    assert len(llm.calls) == 2


def test_run_summary_loop_gives_up_after_two_attempts(ctx):
    _, llm, _ = ctx
    llm.outcomes = [SUMMARY_NO_BLOCK, SUMMARY_NO_BLOCK]
    with pytest.raises(CompactionError) as exc_info:
        runSummaryLoop("s", _ten_groups(), template=l4n)
    assert exc_info.value.code == "no_summary_block"
    assert (
        exc_info.value.message
        == "Failed to generate conversation summary - the model's reply has no <summary> block"
    )
    assert len(llm.calls) == 2


def test_run_summary_loop_empty_summary(ctx):
    _, llm, _ = ctx
    llm.outcomes = [SUMMARY_EMPTY]
    with pytest.raises(CompactionError) as exc_info:
        runSummaryLoop("s", _ten_groups(), template=l4n)
    assert exc_info.value.code == "empty_summary"
    assert exc_info.value.message == "summarization produced empty response"


def test_prompt_too_long_truncates_and_retries(ctx):
    _, llm, _ = ctx
    llm.outcomes = [BadRequestError("context_length_exceeded"), SUMMARY_OK]
    text, attempts = runSummaryLoop("s", _ten_groups(), template=l4n)
    assert text.startswith("Summary:")
    assert len(llm.calls) == 2
    first = llm.calls[0]["messages"][1].content
    second = llm.calls[1]["messages"][1].content
    assert first.count("[user]") == 10
    assert second.count("[user]") == 8  # floor(10*0.2)*1 = 2 组被丢
    assert attempts == 1


def test_whe_group_math():
    messages = _ten_groups()
    kept, truncated = Whe(messages, 1)
    assert truncated is True
    assert len(kept) == 16
    kept2, _ = Whe(messages, 2)
    assert len(kept2) == 12

    two_groups = messages[:4]
    kept3, truncated3 = Whe(two_groups, 1)
    assert truncated3 is False
    assert kept3 == two_groups

    assert Whe(messages, 0) == (messages, False)


def test_a9n_prepends_meta_when_first_is_ai(monkeypatch):
    ai = AIMessage(content="原始内容")
    monkeypatch.setattr(summary, "Whe", lambda messages, attempt: ([ai, HumanMessage(content="x")], True))
    result = A9n([HumanMessage(content="a"), ai], 1)
    assert result[0] is not ai
    assert result[0].content.startswith("[earlier conversation truncated for compaction retry]")
    assert "原始内容" in result[0].content


def test_network_error_becomes_interrupted(ctx):
    _, llm, _ = ctx
    llm.outcomes = [ConnectionError("reset by peer")]
    with pytest.raises(CompactionError) as exc_info:
        runSummaryLoop("s", _ten_groups(), template=l4n)
    assert exc_info.value.code == "interrupted"
    assert (
        exc_info.value.message
        == "Compaction interrupted · This may be due to network issues — please try again."
    )


def test_tool_call_response_is_retried(ctx):
    _, llm, _ = ctx
    llm.outcomes = [AIMessage(content="", tool_calls=[{"id": "c", "name": "t", "args": {}}]), SUMMARY_OK]
    text, _ = runSummaryLoop("s", _ten_groups(), template=l4n)
    assert text.startswith("Summary:")
    assert len(llm.calls) == 2


def test_abort_during_summary(ctx):
    _, _, _ = ctx
    signal = AbortSignal()
    from compaction import access

    access.configureCompaction(llm=AbortingLLM(signal))
    with pytest.raises(CompactionError) as exc_info:
        runSummaryLoop("s", _ten_groups(), template=l4n, signal=signal)
    assert exc_info.value.code == "aborted"


def test_exhausted_retries_raise_conversation_too_long(ctx):
    _, llm, _ = ctx
    llm.outcomes = [BadRequestError("too long") for _ in range(4)]
    with pytest.raises(CompactionError) as exc_info:
        runSummaryLoop("s", _ten_groups(), template=l4n)
    assert exc_info.value.code == "conversation_too_long"
    assert (
        exc_info.value.message
        == "Conversation too long. Press esc twice to go up a few messages and try again."
    )
    assert len(llm.calls) == 4  # 1 + bee


def test_mOi_tolerates_truncated_summary():
    text = "<analysis>想</analysis>\n<summary>\n1.Primary Request\n写到一半被截断"
    assert mOi(text) == "Summary:/n1.Primary Request\n写到一半被截断"


def test_RM_disables_thinking_for_deepseek(ctx):
    _, llm, _ = ctx
    params = _4n(kind="full", summaryRequest=[HumanMessage(content="x")], forkContextMessages=[], context=None)
    RM(params)
    assert llm.calls[0]["kwargs"]["extra_body"] == {"thinking": {"type": "disabled"}}


def test_RM_keeps_extra_body_off_for_other_models(ctx):
    from compaction import access

    _, llm, _ = ctx
    access.configureCompaction(model="gpt-x")
    params = _4n(kind="full", summaryRequest=[HumanMessage(content="x")], forkContextMessages=[], context=None)
    RM(params)
    assert "extra_body" not in llm.calls[0]["kwargs"]


def test_mOi_tolerates_truncated_summary():
    text = "<analysis>想</analysis>\n<summary>\n1.Primary Request\n写到一半被截断"
    assert mOi(text) == "Summary:\n1.Primary Request\n写到一半被截断"


def test_RM_disables_thinking_for_deepseek(ctx):
    _, llm, _ = ctx
    params = _4n(kind="full", summaryRequest=[HumanMessage(content="x")], forkContextMessages=[], context=None)
    RM(params)
    assert llm.calls[0]["kwargs"]["extra_body"] == {"thinking": {"type": "disabled"}}


def test_RM_keeps_extra_body_off_for_other_models(ctx):
    from compaction import access

    _, llm, _ = ctx
    access.configureCompaction(model="gpt-x")
    params = _4n(kind="full", summaryRequest=[HumanMessage(content="x")], forkContextMessages=[], context=None)
    RM(params)
    assert "extra_body" not in llm.calls[0]["kwargs"]
