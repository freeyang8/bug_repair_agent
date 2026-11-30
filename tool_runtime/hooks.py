"""工具生命周期钩子：PreToolUse / PostToolUse / PostToolUseFailure / PostToolBatch。"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Callable, Iterable

from .types import ToolContext, ToolResult, ToolUse


@dataclass
class PreToolUseOutcome:
    behavior: str = "allow"  # allow | deny
    message: str | None = None
    updated_input: dict | None = None
    additional_context: list[str] = field(default_factory=list)
    system_message: str | None = None
    errors: list[str] = field(default_factory=list)


@dataclass
class PostToolUseOutcome:
    additional_context: list[str] = field(default_factory=list)
    system_message: str | None = None
    updated_output: str | None = None
    errors: list[str] = field(default_factory=list)


@dataclass
class PostToolBatchOutcome:
    additional_context: list[str] = field(default_factory=list)
    system_message: str | None = None
    errors: list[str] = field(default_factory=list)


class HookManager:
    """钩子只做观察与补充，不允许撤销已经发生的文件副作用。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._pre: list[Callable] = []
        self._post: list[Callable] = []
        self._post_failure: list[Callable] = []
        self._post_batch: list[Callable] = []

    # ---------------------------------------------------------- 注册

    def register_pre_tool_use(self, fn: Callable) -> None:
        self._add(self._pre, fn)

    def register_post_tool_use(self, fn: Callable) -> None:
        self._add(self._post, fn)

    def register_post_tool_use_failure(self, fn: Callable) -> None:
        self._add(self._post_failure, fn)

    def register_post_tool_batch(self, fn: Callable) -> None:
        self._add(self._post_batch, fn)

    def _add(self, bucket: list, fn: Callable) -> None:
        if not callable(fn):
            raise TypeError("hook must be callable")
        with self._lock:
            bucket.append(fn)

    def clear(self) -> None:
        with self._lock:
            self._pre.clear()
            self._post.clear()
            self._post_failure.clear()
            self._post_batch.clear()

    def counts(self) -> dict:
        with self._lock:
            return {
                "pre_tool_use": len(self._pre),
                "post_tool_use": len(self._post),
                "post_tool_use_failure": len(self._post_failure),
                "post_tool_batch": len(self._post_batch),
            }

    # ---------------------------------------------------------- 执行

    def run_pre_tool_use(self, tool_use: ToolUse, context: ToolContext) -> PreToolUseOutcome:
        payload = {
            "hook": "PreToolUse",
            "tool_name": tool_use.name,
            "tool_use_id": tool_use.id,
            "input": dict(tool_use.input),
            "session_id": context.session_id,
        }
        outcome = PreToolUseOutcome()
        with self._lock:
            hooks = list(self._pre)
        for hook in hooks:
            try:
                raw = hook(dict(payload))
            except Exception as exc:  # noqa: BLE001 - 钩子异常不吞掉工具调用
                outcome.errors.append(str(exc))
                continue
            if raw is None:
                continue
            if isinstance(raw, PreToolUseOutcome):
                data = raw
            elif isinstance(raw, dict):
                data = PreToolUseOutcome(
                    behavior=raw.get("behavior", "allow"),
                    message=raw.get("message"),
                    updated_input=raw.get("updated_input"),
                    additional_context=list(raw.get("additional_context") or []),
                    system_message=raw.get("system_message"),
                )
            else:
                continue
            outcome.additional_context.extend(data.additional_context)
            if data.system_message:
                outcome.system_message = data.system_message
            if data.updated_input is not None:
                outcome.updated_input = dict(data.updated_input)
            if data.behavior == "deny":
                outcome.behavior = "deny"
                outcome.message = data.message or "Tool use blocked by PreToolUse hook."
                break
        return outcome

    def run_post_tool_use(
        self, tool_use: ToolUse, context: ToolContext, result: ToolResult
    ) -> PostToolUseOutcome:
        payload = {
            "hook": "PostToolUse",
            "tool_name": tool_use.name,
            "tool_use_id": tool_use.id,
            "input": dict(tool_use.input),
            "is_error": result.is_error,
            "result": result.data,
            "session_id": context.session_id,
        }
        outcome = PostToolUseOutcome()
        with self._lock:
            hooks = list(self._post)
        for hook in hooks:
            try:
                raw = hook(dict(payload))
            except Exception as exc:  # noqa: BLE001
                outcome.errors.append(str(exc))
                continue
            if raw is None:
                continue
            if isinstance(raw, PostToolUseOutcome):
                data = raw
            elif isinstance(raw, dict):
                data = PostToolUseOutcome(
                    additional_context=list(raw.get("additional_context") or []),
                    system_message=raw.get("system_message"),
                    updated_output=raw.get("updated_output"),
                )
            else:
                continue
            outcome.additional_context.extend(data.additional_context)
            if data.system_message:
                outcome.system_message = data.system_message
            if data.updated_output is not None:
                outcome.updated_output = data.updated_output
        return outcome

    def run_post_tool_use_failure(
        self, tool_use: ToolUse, context: ToolContext, error: BaseException
    ) -> PostToolUseOutcome:
        payload = {
            "hook": "PostToolUseFailure",
            "tool_name": tool_use.name,
            "tool_use_id": tool_use.id,
            "input": dict(tool_use.input),
            "error": str(error),
            "error_code": getattr(error, "code", None),
            "session_id": context.session_id,
        }
        outcome = PostToolUseOutcome()
        with self._lock:
            hooks = list(self._post_failure)
        for hook in hooks:
            try:
                raw = hook(dict(payload))
            except Exception as exc:  # noqa: BLE001
                outcome.errors.append(str(exc))
                continue
            if isinstance(raw, dict):
                outcome.additional_context.extend(raw.get("additional_context") or [])
                if raw.get("system_message"):
                    outcome.system_message = raw["system_message"]
            elif isinstance(raw, PostToolUseOutcome):
                outcome.additional_context.extend(raw.additional_context)
                outcome.system_message = raw.system_message
        return outcome

    def run_post_tool_batch(self, results: Iterable[ToolResult]) -> PostToolBatchOutcome:
        items = list(results)
        payload = {
            "hook": "PostToolBatch",
            "count": len(items),
            "failures": sum(1 for item in items if item.is_error),
            "tools": [item.meta.get("tool_name") for item in items],
        }
        outcome = PostToolBatchOutcome()
        with self._lock:
            hooks = list(self._post_batch)
        for hook in hooks:
            try:
                raw = hook(dict(payload))
            except Exception as exc:  # noqa: BLE001
                outcome.errors.append(str(exc))
                continue
            if isinstance(raw, dict):
                outcome.additional_context.extend(raw.get("additional_context") or [])
                if raw.get("system_message"):
                    outcome.system_message = raw["system_message"]
        return outcome


hooks = HookManager()
