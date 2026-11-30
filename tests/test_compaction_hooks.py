"""PreCompact Hook：注册、执行顺序、否决与异常处理。"""
import pytest

from compaction import access, hooks
from compaction.errors import AbortSignal, CompactionError


@pytest.fixture(autouse=True)
def _clean_hooks():
    hooks.clearPreCompactHooks()
    yield
    hooks.clearPreCompactHooks()


def test_no_hooks_returns_empty_shape():
    result = hooks.Udt("s1", {"trigger": "manual"})
    assert result == {
        "hookResults": [],
        "blockedBy": None,
        "newCustomInstructions": None,
        "userDisplayMessage": None,
    }


def test_blocked_hook_raises():
    hooks.registerPreCompactHook(lambda payload: {"blockedBy": "policy"})
    result = hooks.Udt("s1", {"trigger": "manual"})
    assert result["blockedBy"] == "policy"

    with pytest.raises(CompactionError) as exc_info:
        hooks.x9n(result)
    assert exc_info.value.code == "precompact_blocked"
    assert exc_info.value.message == "Compaction blocked by PreCompact hook: policy"


def test_blocked_notification_called_once():
    notes = []
    result = {"blockedBy": "policy"}
    with pytest.raises(CompactionError):
        hooks.x9n(result, onNotification=lambda kind, message: notes.append((kind, message)))
    assert notes == [("warning", "Compaction blocked by PreCompact hook: policy")]

    # 不传回调也不能报错
    with pytest.raises(CompactionError):
        hooks.x9n(result)


def test_hook_can_override_instructions_and_message():
    hooks.registerPreCompactHook(
        lambda payload: {"newCustomInstructions": "保留用户姓名", "userDisplayMessage": "已压缩"}
    )
    result = hooks.Udt("s1", {"customInstructions": "原始指令"})
    assert result["newCustomInstructions"] == "保留用户姓名"
    assert result["userDisplayMessage"] == "已压缩"
    assert result["blockedBy"] is None


def test_hook_order_and_short_circuit():
    calls = []

    def first(payload):
        calls.append("first")
        return {"newCustomInstructions": "a"}

    def second(payload):
        calls.append("second")
        return {"blockedBy": "nope"}

    def third(payload):
        calls.append("third")
        return {}

    for fn in (first, second, third):
        hooks.registerPreCompactHook(fn)

    result = hooks.Udt("s1", {})
    assert calls == ["first", "second"]
    assert result["blockedBy"] == "nope"
    assert len(result["hookResults"]) == 2


def test_hook_exception_becomes_blocked():
    def boom(payload):
        raise ValueError("bad hook")

    hooks.registerPreCompactHook(boom)
    result = hooks.Udt("s1", {})
    assert result["blockedBy"].startswith("error: ")
    assert "bad hook" in result["blockedBy"]


def test_hook_input_shape():
    seen = {}

    def capture(payload):
        seen.update(payload)
        return None

    hooks.registerPreCompactHook(capture)
    hooks.Udt("sess-9", {"trigger": "auto", "customInstructions": "x"}, context={"k": 1})
    assert seen["session"] == "sess-9"
    assert seen["trigger"] == "auto"
    assert seen["customInstructions"] == "x"
    assert seen["context"] == {"k": 1}
    assert seen["message_count"] == 0  # 未配置 access 时不炸


def test_aborted_signal():
    signal = AbortSignal()
    signal.abort()
    with pytest.raises(CompactionError) as exc_info:
        hooks.Udt("s1", {}, signal=signal)
    assert exc_info.value.code == "aborted"


def test_message_count_from_state(tmp_path):
    from compaction_fakes import install, make_conversation, seed

    app, _, _ = install(tmp_path)
    seed(app, "s-cnt", make_conversation())
    seen = {}
    hooks.registerPreCompactHook(lambda payload: seen.update(payload) or None)
    hooks.Udt("s-cnt", {})
    assert seen["message_count"] == 6
