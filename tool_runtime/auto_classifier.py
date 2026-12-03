"""`auto` 模式的分类器：把"最终落到 ask"的调用交给模型裁决。

安全底线：**fail-closed**。未配置、报错、超时、输出不合法都视为**拒绝**
（`reason="auto_unavailable"`），绝不因为"判不出来"而放行。

只缓存 allow：deny 可能因为上下文变化而改变，缓存它等于永久放行/永久拒绝。
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Mapping, Protocol, runtime_checkable

AUTO_BEHAVIORS = ("allow", "deny")
DEFAULT_TIMEOUT_S = 15.0
MAX_INPUT_CHARS = 4000

_SYSTEM_PROMPT = (
    "You are a permission classifier for a local coding agent. Decide whether a single tool "
    "call should be allowed without asking the user.\n"
    "Reply with JSON only, no prose, no code fences:\n"
    '{"decision": "allow" | "deny", "reason": "<short reason>"}\n'
    "Allow only clearly scoped, reversible actions inside the working directory. Deny anything "
    "destructive, anything that touches credentials or system paths, and anything you are unsure "
    "about. When in doubt, deny."
)

_FENCE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$")


class AutoClassifierError(Exception):
    """分类器不可用（未配置 / 报错 / 超时 / 输出不合法）。"""


@dataclass(frozen=True)
class AutoVerdict:
    behavior: str
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.behavior not in AUTO_BEHAVIORS:
            raise ValueError(f"unknown auto verdict: {self.behavior!r}")


@runtime_checkable
class AutoClassifier(Protocol):
    def classify(
        self, tool_name: str, subject: str, action: str, context
    ) -> AutoVerdict: ...


class NullAutoClassifier:
    """默认实现：始终报不可用 → 调用方按 fail-closed 拒绝。"""

    available = False

    def classify(self, tool_name: str, subject: str, action: str, context) -> AutoVerdict:
        raise AutoClassifierError("auto classifier is not configured")


class ModelAutoClassifier:
    def __init__(
        self,
        llm,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_input_chars: int = MAX_INPUT_CHARS,
    ) -> None:
        self.llm = llm
        self.timeout_s = float(timeout_s)
        self.max_input_chars = int(max_input_chars)
        self._lock = threading.RLock()
        # 会话 → {(tool, subject_hash): verdict}；只存 allow
        self._cache: dict[str, dict[tuple[str, str], AutoVerdict]] = {}
        self.calls = 0

    def classify(self, tool_name: str, subject: str, action: str, context) -> AutoVerdict:
        session = str(getattr(context, "session_id", "") or "")
        key = (str(tool_name), _hash(subject))
        with self._lock:
            cached = self._cache.get(session, {}).get(key)
        if cached is not None:
            return cached

        prompt = self._buildPrompt(tool_name, subject, action, context)
        content = self._invoke(prompt)
        verdict = _parseVerdict(content)

        with self._lock:
            self.calls += 1
            if verdict.behavior == "allow":
                self._cache.setdefault(session, {})[key] = verdict
        return verdict

    def clearSession(self, session_id) -> None:
        with self._lock:
            self._cache.pop(str(session_id), None)

    # ---------------------------------------------------------- 内部

    def _buildPrompt(self, tool_name: str, subject: str, action: str, context) -> str:
        cwd = str(getattr(context, "cwd", "") or "")
        body = (
            f"tool: {tool_name}\n"
            f"action: {action}\n"
            f"cwd: {cwd}\n"
            f"subject:\n{subject}\n"
        )
        if len(body) > self.max_input_chars:
            body = body[: self.max_input_chars] + "\n...[truncated]"
        return body

    def _invoke(self, prompt: str) -> str:
        from langchain_core.messages import HumanMessage, SystemMessage

        messages = [SystemMessage(content=_SYSTEM_PROMPT), HumanMessage(content=prompt)]
        box: dict = {}

        def run():
            try:
                box["value"] = self.llm.invoke(messages)
            except Exception as exc:  # noqa: BLE001
                box["error"] = exc

        worker = threading.Thread(target=run, daemon=True)
        started = time.perf_counter()
        worker.start()
        worker.join(self.timeout_s)
        if worker.is_alive():
            raise AutoClassifierError(
                f"auto classifier timed out after {self.timeout_s:.0f}s"
            )
        if "error" in box:
            raise AutoClassifierError(f"auto classifier failed: {box['error']}")
        return _contentText(box.get("value"))


def _hash(text: str) -> str:
    return hashlib.sha1(str(text).encode("utf-8")).hexdigest()


def _contentText(response: Any) -> str:
    content = getattr(response, "content", response)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, Mapping):
                parts.append(str(block.get("text") or ""))
            else:
                parts.append(str(block))
        return "".join(parts)
    return str(content or "")


def _parseVerdict(content: str) -> AutoVerdict:
    text = _FENCE.sub("", str(content or "").strip())
    try:
        data = json.loads(text)
    except Exception as exc:  # noqa: BLE001
        raise AutoClassifierError(f"auto classifier returned invalid JSON: {exc}") from exc
    if not isinstance(data, Mapping):
        raise AutoClassifierError("auto classifier returned a non-object")
    decision = str(data.get("decision") or "").strip().lower()
    if decision not in AUTO_BEHAVIORS:
        raise AutoClassifierError(f"auto classifier returned an invalid decision: {decision!r}")
    reason = data.get("reason")
    return AutoVerdict(decision, str(reason)[:200] if reason else None)


# ---------------------------------------------------------------- 装配

_classifier: AutoClassifier = NullAutoClassifier()


def configureAutoClassifier(
    *,
    llm=None,
    classifier: AutoClassifier | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    max_input_chars: int = MAX_INPUT_CHARS,
) -> AutoClassifier:
    """照 compaction.configureCompaction 的先例：进程内单例，由 server lifespan 注入。"""
    global _classifier
    if classifier is not None:
        _classifier = classifier
    elif llm is not None:
        _classifier = ModelAutoClassifier(
            llm, timeout_s=timeout_s, max_input_chars=max_input_chars
        )
    else:
        _classifier = NullAutoClassifier()
    return _classifier


def getAutoClassifier() -> AutoClassifier:
    return _classifier


def resetForTests() -> None:
    global _classifier
    _classifier = NullAutoClassifier()


__all__ = [
    "AUTO_BEHAVIORS",
    "DEFAULT_TIMEOUT_S",
    "MAX_INPUT_CHARS",
    "AutoClassifier",
    "AutoClassifierError",
    "AutoVerdict",
    "ModelAutoClassifier",
    "NullAutoClassifier",
    "configureAutoClassifier",
    "getAutoClassifier",
    "resetForTests",
]
