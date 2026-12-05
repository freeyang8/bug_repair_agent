"""工具生命周期钩子：PreToolUse / PostToolUse / PostToolUseFailure / PostToolBatch /
PermissionRequest / PermissionDenied。

两条权限钩子的语义与其余钩子不同：
  - PermissionRequest 在"权限层已经决定要问"之后、审批通道之前运行，可以 allow / deny / ask
  - PermissionDenied 是观察者：最终拒绝后触发，不能撤销拒绝
  - 超时 = 没答复 = 失败；`on_error="block"` 时失败直接拒绝（fail-closed）
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Callable, Iterable

from .types import PermissionResult, ToolContext, ToolResult, ToolUse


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
    blocking_error: str | None = None
    errors: list[str] = field(default_factory=list)


@dataclass
class TaskCompletedOutcome:
    blocked: bool = False
    message: str = ""
    errors: list[str] = field(default_factory=list)


@dataclass
class StopHookOutcome:
    blocked: bool = False
    reason: str = ""
    errors: list[str] = field(default_factory=list)


@dataclass
class PostToolBatchOutcome:
    additional_context: list[str] = field(default_factory=list)
    system_message: str | None = None
    errors: list[str] = field(default_factory=list)


@dataclass
class PermissionRequestOutcome:
    behavior: str = "ask"  # allow | deny | ask
    message: str | None = None
    reason: str | None = None
    errors: list[str] = field(default_factory=list)
    timed_out: bool = False
    failed: bool = False


class HookManager:
    """钩子只做观察与补充，不允许撤销已经发生的文件副作用。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._pre: list[tuple[Callable, int | None, str]] = []
        self._post: list[Callable] = []
        self._post_failure: list[Callable] = []
        self._post_batch: list[Callable] = []
        self._permission_request: list[tuple[Callable, int, str]] = []
        self._permission_denied: list[tuple[Callable, int, str]] = []
        self._task_completed: list[tuple[Callable, int, str]] = []
        self._stop: list[tuple[Callable, int, str]] = []

    # ---------------------------------------------------------- 注册

    def register_pre_tool_use(
        self, fn: Callable, *, timeout_ms: int | None = None, on_error: str = "log"
    ) -> None:
        """`on_error="block"` 时钩子异常/超时直接拒绝该次调用（默认仍记录后继续）。"""
        if not callable(fn):
            raise TypeError("hook must be callable")
        if on_error not in ("block", "log"):
            raise ValueError(f"unknown on_error policy: {on_error!r}")
        with self._lock:
            self._pre.append((fn, None if timeout_ms is None else max(1, int(timeout_ms)), on_error))

    def register_post_tool_use(self, fn: Callable) -> None:
        self._add(self._post, fn)

    def register_post_tool_use_failure(self, fn: Callable) -> None:
        self._add(self._post_failure, fn)

    def register_post_tool_batch(self, fn: Callable) -> None:
        self._add(self._post_batch, fn)

    def register_permission_request(
        self, fn: Callable, *, timeout_ms: int = 10_000, on_error: str = "block"
    ) -> None:
        self._addPolicy(self._permission_request, fn, timeout_ms, on_error)

    def register_permission_denied(
        self, fn: Callable, *, timeout_ms: int = 5_000, on_error: str = "log"
    ) -> None:
        self._addPolicy(self._permission_denied, fn, timeout_ms, on_error)

    def register_task_completed(
        self, fn: Callable, *, timeout_ms: int = 5_000, on_error: str = "block"
    ) -> None:
        """TaskUpdate(completed) 之前的门禁；返回 blockingError 时状态不写入。"""
        self._addPolicy(self._task_completed, fn, timeout_ms, on_error)

    def register_stop(
        self, fn: Callable, *, timeout_ms: int = 5_000, on_error: str = "log"
    ) -> None:
        """turn 结束时的 Stop hook；返回 decision="block" 时继续同一轮。"""
        self._addPolicy(self._stop, fn, timeout_ms, on_error)

    def _add(self, bucket: list, fn: Callable) -> None:
        if not callable(fn):
            raise TypeError("hook must be callable")
        with self._lock:
            bucket.append(fn)

    def _addPolicy(self, bucket: list, fn: Callable, timeout_ms: int, on_error: str) -> None:
        if not callable(fn):
            raise TypeError("hook must be callable")
        if on_error not in ("block", "log"):
            raise ValueError(f"unknown on_error policy: {on_error!r}")
        with self._lock:
            bucket.append((fn, max(1, int(timeout_ms)), on_error))

    def clear(self) -> None:
        with self._lock:
            self._pre.clear()
            self._post.clear()
            self._post_failure.clear()
            self._post_batch.clear()
            self._permission_request.clear()
            self._permission_denied.clear()
            self._task_completed.clear()
            self._stop.clear()

    def counts(self) -> dict:
        with self._lock:
            return {
                "pre_tool_use": len(self._pre),
                "post_tool_use": len(self._post),
                "post_tool_use_failure": len(self._post_failure),
                "post_tool_batch": len(self._post_batch),
                "permission_request": len(self._permission_request),
                "permission_denied": len(self._permission_denied),
                "task_completed": len(self._task_completed),
                "stop": len(self._stop),
            }

    def has_permission_request(self) -> bool:
        with self._lock:
            return bool(self._permission_request)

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
        for hook, timeout_ms, on_error in hooks:
            if timeout_ms is None:
                try:
                    raw = hook(dict(payload))
                except Exception as exc:  # noqa: BLE001 - 默认策略：记录后继续
                    if on_error == "block":
                        outcome.behavior = "deny"
                        outcome.message = f"PreToolUse hook failed: {exc}"
                        break
                    outcome.errors.append(str(exc))
                    continue
            else:
                ok, raw, error, _timed = _callWithTimeout(hook, dict(payload), timeout_ms)
                if not ok:
                    if on_error == "block":
                        outcome.behavior = "deny"
                        outcome.message = f"PreToolUse hook failed or timed out: {error}"
                        break
                    outcome.errors.append(error)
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
            "cwd": str(context.cwd),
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
                    blocking_error=raw.get("blocking_error") or raw.get("blockingError"),
                )
            else:
                continue
            outcome.additional_context.extend(data.additional_context)
            if data.system_message:
                outcome.system_message = data.system_message
            if data.updated_output is not None:
                outcome.updated_output = data.updated_output
            if data.blocking_error:
                outcome.blocking_error = data.blocking_error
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

    # ---------------------------------------------------------- 任务 / Stop 钩子

    def run_task_completed(self, task: dict, *, session_id: str) -> TaskCompletedOutcome:
        """TaskUpdate(completed) 前的门禁；任何一个 hook 返回 blockingError 都阻止写入。"""
        payload = {
            "hook": "TaskCompleted",
            "task": dict(task),
            "session_id": session_id,
        }
        outcome = TaskCompletedOutcome()
        with self._lock:
            hooks = list(self._task_completed)
        for hook, timeout_ms, on_error in hooks:
            ok, raw, error, _timed_out = _callWithTimeout(hook, dict(payload), timeout_ms)
            if not ok:
                outcome.errors.append(error)
                if on_error == "block":
                    return TaskCompletedOutcome(
                        blocked=True,
                        message=f"TaskCompleted hook failed or timed out: {error}",
                        errors=list(outcome.errors),
                    )
                continue
            blocked, message = _taskCompletedDecision(raw)
            if blocked:
                return TaskCompletedOutcome(
                    blocked=True,
                    message=message or "Task completion blocked by TaskCompleted hook.",
                    errors=list(outcome.errors),
                )
        return outcome

    def run_stop(self, payload: dict) -> StopHookOutcome:
        """turn 结束钩子；返回 decision="block" 时由调用方继续同一轮。"""
        data = dict(payload or {})
        data.setdefault("hook", "Stop")
        outcome = StopHookOutcome()
        with self._lock:
            hooks = list(self._stop)
        for hook, timeout_ms, on_error in hooks:
            ok, raw, error, _timed_out = _callWithTimeout(hook, dict(data), timeout_ms)
            if not ok:
                outcome.errors.append(error)
                if on_error == "block":
                    return StopHookOutcome(
                        blocked=True,
                        reason=f"Stop hook failed or timed out: {error}",
                        errors=list(outcome.errors),
                    )
                continue
            blocked, reason = _stopDecision(raw)
            if blocked:
                return StopHookOutcome(
                    blocked=True,
                    reason=reason or "Turn blocked by Stop hook.",
                    errors=list(outcome.errors),
                )
        return outcome

    # ---------------------------------------------------------- 权限钩子

    def run_permission_request(
        self, tool_use: ToolUse, permission: PermissionResult, context: ToolContext
    ) -> PermissionRequestOutcome:
        """在审批通道之前运行；deny 最先返回，其次 allow，默认 ask。"""
        with self._lock:
            hooks = list(self._permission_request)
        payload = {
            "hook": "PermissionRequest",
            "tool_name": tool_use.name,
            "tool_use_id": tool_use.id,
            "input": dict(tool_use.input or {}),
            "reason": permission.reason,
            "message": permission.message,
            "suggestions": list(permission.suggestions or ()),
            "session_id": context.session_id,
        }
        outcome = PermissionRequestOutcome()
        allowed: PermissionRequestOutcome | None = None
        for hook, timeout_ms, on_error in hooks:
            ok, raw, error, timed_out = _callWithTimeout(hook, dict(payload), timeout_ms)
            if not ok:
                outcome.errors.append(error)
                outcome.failed = True
                outcome.timed_out = outcome.timed_out or timed_out
                if on_error == "block":
                    return PermissionRequestOutcome(
                        behavior="deny",
                        message=f"PermissionRequest hook failed or timed out: {error}",
                        reason="permission_request_hook_failed",
                        errors=list(outcome.errors),
                        timed_out=outcome.timed_out,
                        failed=True,
                    )
                continue
            behavior, message, reason = _permissionBehavior(raw)
            if behavior == "deny":
                return PermissionRequestOutcome(
                    behavior="deny",
                    message=message or "Tool use blocked by PermissionRequest hook.",
                    reason=reason or "permission_request_hook",
                    errors=list(outcome.errors),
                    timed_out=outcome.timed_out,
                    failed=outcome.failed,
                )
            if behavior == "allow":
                allowed = PermissionRequestOutcome(
                    behavior="allow",
                    message=message,
                    reason=reason or "permission_request_hook",
                    errors=list(outcome.errors),
                    timed_out=outcome.timed_out,
                    failed=outcome.failed,
                )
        if allowed is not None:
            return allowed
        outcome.behavior = "ask"
        return outcome

    def run_permission_denied(
        self,
        tool_use: ToolUse,
        permission: PermissionResult,
        context: ToolContext,
        message: str | None = None,
    ) -> list[str]:
        """最终拒绝后的观察者：只记录，不能撤销拒绝。"""
        with self._lock:
            hooks = list(self._permission_denied)
        payload = {
            "hook": "PermissionDenied",
            "tool_name": tool_use.name,
            "tool_use_id": tool_use.id,
            "input": dict(tool_use.input or {}),
            "reason": permission.reason,
            "rule": permission.rule,
            "message": message or permission.message,
            "session_id": context.session_id,
        }
        errors: list[str] = []
        for hook, timeout_ms, _on_error in hooks:
            ok, _raw, error, _timed_out = _callWithTimeout(hook, dict(payload), timeout_ms)
            if not ok:
                errors.append(error)
        return errors


def _callWithTimeout(fn: Callable, payload: dict, timeout_ms: int):
    """在工作线程里跑钩子；超时按失败处理（没答复不是放行）。"""
    box: dict = {}

    def run():
        try:
            box["value"] = fn(payload)
        except Exception as exc:  # noqa: BLE001 - 钩子异常统一记为失败
            box["error"] = exc

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(max(1, int(timeout_ms)) / 1000.0)
    if worker.is_alive():
        return False, None, f"timeout after {timeout_ms} ms", True
    if "error" in box:
        return False, None, str(box["error"]), False
    return True, box.get("value"), "", False


def _taskCompletedDecision(raw) -> tuple[bool, str]:
    if isinstance(raw, TaskCompletedOutcome):
        return raw.blocked, raw.message
    if isinstance(raw, dict):
        blocking = raw.get("blockingError") or raw.get("blocking_error")
        if blocking:
            return True, str(blocking)
        if str(raw.get("decision") or "").lower() == "block":
            return True, str(raw.get("reason") or raw.get("message") or "")
        if raw.get("blocked"):
            return True, str(raw.get("message") or "")
    return False, ""


def _stopDecision(raw) -> tuple[bool, str]:
    if isinstance(raw, StopHookOutcome):
        return raw.blocked, raw.reason
    if isinstance(raw, dict):
        blocking = raw.get("blockingError") or raw.get("blocking_error")
        if blocking:
            return True, str(blocking)
        if str(raw.get("decision") or "").lower() == "block":
            return True, str(raw.get("reason") or raw.get("message") or "")
        if raw.get("blocked"):
            return True, str(raw.get("reason") or raw.get("message") or "")
    return False, ""


def _permissionBehavior(raw) -> tuple[str, str | None, str | None]:
    if isinstance(raw, PermissionRequestOutcome):
        return raw.behavior, raw.message, raw.reason
    if isinstance(raw, dict):
        behavior = str(raw.get("behavior") or "ask")
        if behavior not in ("allow", "deny", "ask"):
            behavior = "ask"
        return behavior, raw.get("message"), raw.get("reason")
    if isinstance(raw, str):
        text = raw.strip().lower()
        if text in ("allow", "deny", "ask"):
            return text, None, None
    return "ask", None, None


hooks = HookManager()
