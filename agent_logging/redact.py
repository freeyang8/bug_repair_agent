"""脱敏与上报安全：Secret / PII 遮罩、Telemetry allowlist、Typed Safe Error。

三层日志共用这里的工具函数，但用法不同：
  - Debug Log：redact()（Secret + PII 都要遮）
  - Transcript：不遮（模型可见事实要原样保存，见计划 4.6）
  - Telemetry：sanitizeForTelemetry()（allowlist，路径/代码/消息一律丢弃）
"""
import os
import re
import threading

from .context import CORRELATION_KEYS

_lock = threading.Lock()
_STATS = {"secrets_masked": 0, "pii_masked": 0, "telemetry_fields_dropped": 0}


def _bump(key: str, count: int = 1) -> None:
    if count <= 0:
        return
    with _lock:
        _STATS[key] = _STATS.get(key, 0) + count


# ---------------------------------------------------------------- Secret / PII

_SECRET_ENV_NAME = re.compile(r"(KEY|SECRET|TOKEN|PASSWORD|CREDENTIAL)", re.IGNORECASE)
_secret_values: list[str] | None = None

_GENERIC_SECRET = re.compile(
    r"\b(api[_-]?key|secret|token|password|passwd)\b\s*[:=]\s*[\"']?([^\s\"']{4,})",
    re.IGNORECASE,
)

SECRET_PATTERNS = [
    (re.compile(r"sk-[A-Za-z0-9_-]{16,}"), "sk-***"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "AKIA***"),
    (re.compile(r"\bBearer\s+\S{8,}", re.IGNORECASE), "Bearer ***"),
    (re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"), "***"),
]

PII_PATTERNS = [
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "[EMAIL]"),
    (re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"), "[ID_CARD]"),
    (re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), "[PHONE]"),
]


def loadSecretValues(env=None) -> int:
    """收集名字像密钥、且长度 >= 8 的环境变量值（用于全量遮罩）。"""
    source = os.environ if env is None else env
    values = set()
    for name, value in source.items():
        if not value or len(value) < 8:
            continue
        if _SECRET_ENV_NAME.search(name or ""):
            values.add(value)
    global _secret_values
    with _lock:
        _secret_values = sorted(values, key=len, reverse=True)
        return len(_secret_values)


def _secretValues() -> list[str]:
    if _secret_values is None:
        loadSecretValues()
    return _secret_values or []


def _mask_generic(match: re.Match) -> str:
    value = match.group(2)
    if "***" in value:
        return match.group(0)
    _bump("secrets_masked")
    return f"{match.group(1)}=***"


def redact(text: str) -> str:
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    if not text:
        return text
    for pattern, replacement in SECRET_PATTERNS:
        text, count = pattern.subn(replacement, text)
        _bump("secrets_masked", count)
    text = _GENERIC_SECRET.sub(_mask_generic, text)
    for value in _secretValues():
        hits = text.count(value)
        if hits:
            text = text.replace(value, "***")
            _bump("secrets_masked", hits)
    for pattern, replacement in PII_PATTERNS:
        text, count = pattern.subn(replacement, text)
        _bump("pii_masked", count)
    return text


def redactDeep(value):
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {key: redactDeep(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redactDeep(item) for item in value]
    return value


# ---------------------------------------------------------------- Telemetry allowlist

TELEMETRY_ALLOWLIST: tuple[str, ...] = CORRELATION_KEYS + (
    "event",
    "timestamp",
    "success",
    "process_run_id",
    "source",
    "step",
    "node",
    "tool_name",
    "model",
    "error_type",
    "error_module",
    "decision",
    "reason",
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "tool_calls",
    "message_count",
    "kind",
    "dropped",
    "rotations",
    "queue_size",
    "truncated",
    "tools_cleared",
    "tools_kept",
    "keep_recent",
    "tokens_saved",
    "trigger",
    "pre_tokens",
    "post_tokens",
)
MAX_TELEMETRY_STRING = 200


def sanitizeForTelemetry(fields: dict) -> tuple[dict, int]:
    """只保留 allowlist 内的键，字符串值做遮罩并截断；返回 (净化后的字段, 丢弃数)。"""
    clean: dict = {}
    dropped = 0
    for key, value in (fields or {}).items():
        if value is None:
            continue
        if key not in TELEMETRY_ALLOWLIST:
            dropped += 1
            continue
        if isinstance(value, bool) or isinstance(value, (int, float)):
            clean[key] = value
        elif isinstance(value, str):
            clean[key] = redact(value)[:MAX_TELEMETRY_STRING]
        else:
            dropped += 1
    _bump("telemetry_fields_dropped", dropped)
    return clean, dropped


# ---------------------------------------------------------------- Typed Safe Error

_API_ERROR_CODES = (
    ("AuthenticationError", "MODEL_AUTH_ERROR"),
    ("RateLimitError", "MODEL_RATE_LIMIT_ERROR"),
    ("APITimeoutError", "MODEL_TIMEOUT_ERROR"),
    ("APIConnectionError", "MODEL_CONNECTION_ERROR"),
    ("APIStatusError", "MODEL_API_ERROR"),
    ("APIError", "MODEL_API_ERROR"),
)


def _class_names(value) -> list[str]:
    try:
        return [cls.__name__ for cls in type(value).__mro__]
    except Exception:
        return [type(value).__name__]


def classifyError(exc, source=None) -> str:
    """按类名判断，不 import openai / langgraph，避免日志模块与具体 SDK 耦合。"""
    if isinstance(exc, KeyboardInterrupt) or type(exc).__name__ == "KeyboardInterrupt":
        return "INTERRUPTED"
    names = _class_names(exc)
    if "GraphRecursionError" in names:
        return "GRAPH_RECURSION_ERROR"
    for name, code in _API_ERROR_CODES:
        if name in names:
            return code
    if type(exc).__name__ == "ValidationError":
        return "VALIDATION_ERROR"
    if source == "tool":
        return "TOOL_ERROR"
    if source == "model":
        return "MODEL_API_ERROR"
    return "UNEXPECTED_ERROR"


def toSafeError(err) -> dict:
    """Typed Safe Error：只有类型、模块、错误码；不含 message / stack。"""
    if isinstance(err, BaseException):
        cls = type(err)
        return {
            "error_type": cls.__qualname__,
            "error_module": cls.__module__,
            "error_code": classifyError(err),
        }
    cls = type(err)
    return {
        "error_type": cls.__name__,
        "error_module": getattr(cls, "__module__", ""),
        "error_code": classifyError(err),
    }


def getRedactionStats() -> dict:
    with _lock:
        return dict(_STATS)


def _resetRedactionForTests() -> None:
    global _secret_values
    with _lock:
        for key in _STATS:
            _STATS[key] = 0
        _secret_values = None
