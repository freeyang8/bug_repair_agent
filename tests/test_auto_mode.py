"""auto 模式：接管三条路径的 ask、fail-closed、plan 优先、缓存命中。"""
import pytest

from tool_runtime import (
    AutoVerdict,
    ModelAutoClassifier,
    PermissionManager,
    ToolContext,
    configureAutoClassifier,
)


class StubClassifier:
    def __init__(self, behavior="allow", reason=None):
        self.behavior = behavior
        self.reason = reason
        self.calls: list = []

    def classify(self, tool_name, subject, action, context):
        self.calls.append((tool_name, subject, action))
        return AutoVerdict(self.behavior, self.reason)


def _ctx(tmp_path, mode="auto", session="auto-1"):
    return ToolContext(cwd=tmp_path, permission_mode=mode, session_id=session)


def test_command_ask_is_allowed_by_classifier(tmp_path):
    stub = StubClassifier("allow")
    configureAutoClassifier(classifier=stub)
    manager = PermissionManager()
    result = manager.check_command("Bash", ("Shell",), "rm -rf build", _ctx(tmp_path))
    assert result.allowed
    assert result.reason == "auto_classifier"
    assert stub.calls and stub.calls[0][2] == "command"


def test_command_ask_is_denied_by_classifier(tmp_path):
    configureAutoClassifier(classifier=StubClassifier("deny", "too destructive"))
    manager = PermissionManager()
    result = manager.check_command("Bash", ("Shell",), "rm -rf build", _ctx(tmp_path))
    assert result.denied
    assert result.reason == "auto_classifier"
    assert "too destructive" in result.message


def test_unavailable_classifier_is_fail_closed(tmp_path):
    configureAutoClassifier()  # NullAutoClassifier
    manager = PermissionManager()
    result = manager.check_command("Bash", ("Shell",), "rm -rf build", _ctx(tmp_path))
    assert result.denied
    assert result.reason == "auto_unavailable"
    # 比 acceptEdits 更严：同样的命令在 acceptEdits 下是 ask
    accept = manager.check_command(
        "Bash", ("Shell",), "rm -rf build", _ctx(tmp_path, mode="acceptEdits")
    )
    assert accept.needs_approval


def test_write_outside_roots_goes_to_classifier(tmp_path):
    stub = StubClassifier("allow")
    configureAutoClassifier(classifier=stub)
    manager = PermissionManager()
    outside = tmp_path.parent / "outside.txt"
    result = manager.check_write("Write", (), outside, _ctx(tmp_path))
    assert result.allowed and result.reason == "auto_classifier"
    assert stub.calls[0][2] == "write"


def test_write_inside_roots_keeps_accept_edits(tmp_path):
    stub = StubClassifier("deny")
    configureAutoClassifier(classifier=stub)
    manager = PermissionManager()
    result = manager.check_write("Write", (), tmp_path / "a.txt", _ctx(tmp_path))
    assert result.allowed
    assert result.reason == "accept_edits"
    assert stub.calls == []


def test_read_outside_roots_goes_to_classifier(tmp_path):
    stub = StubClassifier("deny")
    configureAutoClassifier(classifier=stub)
    manager = PermissionManager()
    result = manager.check_read("Read", (), tmp_path.parent / "x.txt", _ctx(tmp_path))
    assert result.denied
    assert stub.calls[0][2] == "read"


def test_plan_mode_wins_over_auto(tmp_path):
    stub = StubClassifier("allow")
    configureAutoClassifier(classifier=stub)
    manager = PermissionManager()
    result = manager.check_write("Write", (), tmp_path / "a.txt", _ctx(tmp_path, mode="plan"))
    assert result.denied
    assert result.reason == "plan_mode"
    assert stub.calls == []


def test_allow_cache_avoids_second_model_call(tmp_path):
    class Model:
        def __init__(self):
            self.calls = 0

        def invoke(self, messages):
            self.calls += 1
            from types import SimpleNamespace

            return SimpleNamespace(content='{"decision": "allow"}')

    model = Model()
    configureAutoClassifier(classifier=ModelAutoClassifier(model))
    manager = PermissionManager()
    first = manager.check_command("Bash", ("Shell",), "rm -rf build", _ctx(tmp_path))
    second = manager.check_command("Bash", ("Shell",), "rm -rf build", _ctx(tmp_path))
    assert first.allowed and second.allowed
    assert model.calls == 1
