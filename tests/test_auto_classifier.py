"""AutoClassifier：五种模型输出、超时、输入截断、只缓存 allow。"""
import threading
import time
from types import SimpleNamespace

import pytest

from tool_runtime import (
    AutoClassifierError,
    AutoVerdict,
    ModelAutoClassifier,
    NullAutoClassifier,
    ToolContext,
    configureAutoClassifier,
    getAutoClassifier,
)


class StubModel:
    def __init__(self, content="", *, error=None, delay=0.0):
        self.content = content
        self.error = error
        self.delay = delay
        self.calls: list = []

    def invoke(self, messages):
        self.calls.append(list(messages))
        if self.delay:
            time.sleep(self.delay)
        if self.error:
            raise self.error
        return SimpleNamespace(content=self.content)


def _ctx(tmp_path, session="s1"):
    return ToolContext(cwd=tmp_path, session_id=session)


def _classifier(content=None, **kwargs):
    return ModelAutoClassifier(StubModel(content, **kwargs), timeout_s=0.2)


def test_allow(tmp_path):
    model = StubModel('{"decision": "allow", "reason": "read-only"}')
    classifier = ModelAutoClassifier(model)
    verdict = classifier.classify("Bash", "pytest -q", "command", _ctx(tmp_path))
    assert verdict.behavior == "allow"
    assert verdict.reason == "read-only"


def test_deny(tmp_path):
    classifier = _classifier('{"decision": "deny", "reason": "too broad"}')
    assert classifier.classify("Bash", "rm -rf /", "command", _ctx(tmp_path)).behavior == "deny"


def test_code_fence_is_tolerated(tmp_path):
    classifier = _classifier('```json\n{"decision": "allow"}\n```')
    assert classifier.classify("Read", "a.txt", "read", _ctx(tmp_path)).behavior == "allow"


def test_invalid_json_is_failure(tmp_path):
    classifier = _classifier("sure, go ahead")
    with pytest.raises(AutoClassifierError):
        classifier.classify("Read", "a.txt", "read", _ctx(tmp_path))


def test_invalid_decision_is_failure(tmp_path):
    classifier = _classifier('{"decision": "maybe"}')
    with pytest.raises(AutoClassifierError):
        classifier.classify("Read", "a.txt", "read", _ctx(tmp_path))


def test_model_error_is_failure(tmp_path):
    classifier = _classifier(error=RuntimeError("provider down"))
    with pytest.raises(AutoClassifierError):
        classifier.classify("Read", "a.txt", "read", _ctx(tmp_path))


def test_timeout_is_failure(tmp_path):
    classifier = ModelAutoClassifier(StubModel('{"decision":"allow"}', delay=0.3), timeout_s=0.05)
    with pytest.raises(AutoClassifierError) as excinfo:
        classifier.classify("Read", "a.txt", "read", _ctx(tmp_path))
    assert "timed out" in str(excinfo.value)


def test_input_is_truncated(tmp_path):
    model = StubModel('{"decision": "deny"}')
    classifier = ModelAutoClassifier(model, max_input_chars=200)
    classifier.classify("Bash", "x" * 5000, "command", _ctx(tmp_path))
    prompt = model.calls[0][-1].content
    assert len(prompt) < 400
    assert prompt.endswith("[truncated]")


def test_allow_is_cached_per_session(tmp_path):
    model = StubModel('{"decision": "allow"}')
    classifier = ModelAutoClassifier(model)
    classifier.classify("Read", "a.txt", "read", _ctx(tmp_path, "a"))
    classifier.classify("Read", "a.txt", "read", _ctx(tmp_path, "a"))
    assert len(model.calls) == 1
    # 另一个会话不共享缓存
    classifier.classify("Read", "a.txt", "read", _ctx(tmp_path, "b"))
    assert len(model.calls) == 2


def test_deny_is_not_cached(tmp_path):
    model = StubModel('{"decision": "deny"}')
    classifier = ModelAutoClassifier(model)
    classifier.classify("Read", "a.txt", "read", _ctx(tmp_path))
    classifier.classify("Read", "a.txt", "read", _ctx(tmp_path))
    assert len(model.calls) == 2


def test_null_classifier_is_unavailable(tmp_path):
    classifier = NullAutoClassifier()
    with pytest.raises(AutoClassifierError):
        classifier.classify("Read", "a.txt", "read", _ctx(tmp_path))


def test_configure_and_reset(tmp_path):
    model = StubModel('{"decision": "allow"}')
    configured = configureAutoClassifier(llm=model)
    assert getAutoClassifier() is configured
    assert configured.classify("Read", "a", "read", _ctx(tmp_path)).behavior == "allow"


def test_classifier_protocol_accepts_custom(tmp_path):
    class Fixed:
        def classify(self, tool_name, subject, action, context):
            return AutoVerdict("deny", "custom")

    configureAutoClassifier(classifier=Fixed())
    assert getAutoClassifier().classify("x", "y", "z", _ctx(tmp_path)).reason == "custom"
