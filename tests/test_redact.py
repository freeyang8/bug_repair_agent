"""redact 层：Secret/PII 遮罩、Telemetry allowlist、Typed Safe Error。"""
import pydantic
import pytest
from langgraph.errors import GraphRecursionError

from agent_logging import redact as R


def test_mask_openai_style_key():
    masked = R.redact("key=sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    assert "sk-***" in masked
    assert "ABCDEFGH" not in masked


def test_mask_env_secret(monkeypatch):
    monkeypatch.setenv("MY_SERVICE_TOKEN", "tok_1234567890abcdef")
    assert R.loadSecretValues() >= 1
    masked = R.redact("Bearer tok_1234567890abcdef rest")
    assert "tok_1234567890abcdef" not in masked


def test_mask_pii():
    text = "mail a.b@example.com phone 13812345678 id 11010119900307123X"
    masked = R.redact(text)
    assert "[EMAIL]" in masked
    assert "[PHONE]" in masked
    assert "[ID_CARD]" in masked
    assert "a.b@example.com" not in masked
    assert "13812345678" not in masked


def test_redact_deep():
    masked = R.redactDeep({"k": ["x sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ", 1], "n": None})
    assert "sk-ABCDEF" not in masked["k"][0]
    assert masked["k"][1] == 1
    assert masked["n"] is None


def test_sanitize_for_telemetry_drops_non_allowlisted():
    clean, dropped = R.sanitizeForTelemetry(
        {"session_id": "s", "file_path": "E:\\x.py", "code": "print(1)", "n": None, "obj": object()}
    )
    assert clean == {"session_id": "s"}
    assert dropped == 3


def test_to_safe_error_has_no_message():
    safe = R.toSafeError(ValueError("sk-secret msg"))
    assert set(safe) == {"error_type", "error_module", "error_code"}
    assert "secret" not in "".join(str(v) for v in safe.values())
    assert safe["error_type"] == "ValueError"


def test_classify_error():
    assert R.classifyError(GraphRecursionError("x")) == "GRAPH_RECURSION_ERROR"

    class RateLimitError(Exception):
        pass

    assert R.classifyError(RateLimitError("x")) == "MODEL_RATE_LIMIT_ERROR"
    assert R.classifyError(ValueError("x"), source="tool") == "TOOL_ERROR"
    assert R.classifyError(ValueError("x"), source="model") == "MODEL_API_ERROR"
    assert R.classifyError(ValueError("x")) == "UNEXPECTED_ERROR"
    validation = pydantic.ValidationError.from_exception_data(
        "M", [{"type": "int_type", "loc": ("x",), "input": "s"}]
    )
    assert R.classifyError(validation) == "VALIDATION_ERROR"


def test_redaction_stats_counted():
    R.redact("sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ a@b.com")
    stats = R.getRedactionStats()
    assert stats["secrets_masked"] >= 1
    assert stats["pii_masked"] >= 1


def test_generic_secret_does_not_double_mask():
    once = R.redact("token=sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    twice = R.redact(once)
    assert twice == once
