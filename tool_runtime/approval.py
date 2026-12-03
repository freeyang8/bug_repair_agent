"""审批通道：`ask` 的唯一去处。

流程：Dispatcher `_ask` → `ApprovalBroker.decide_request` 挂起 → 前端 `GET /approvals/{sid}/pending`
→ 用户点按钮 `POST /approvals/{sid}/{aid}/decide` → 挂起的线程继续。

铁律：
  - **超时 = 拒绝**，不是放行。"没答复"绝不能实现成"继续"。
  - 只到 session 层：`allow_always / deny_always` 落 `RuleStore` 的会话规则，随会话重置清空。
  - 不拿会话锁：`/chat` 正持有 `_locks[sid]`，这里只用自己的锁。
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Mapping

from agent_logging.redact import redactDeep
from workspace.paths import expand_path, to_posix

from .permissions import PermissionRule
from .rule_store import (
    RuleStore,
    parseRule,
    resolveCanonicalTool,
    suggestRule,
)
from .types import PermissionResult, ToolContext, ToolUse

DECISIONS = ("allow_once", "allow_always", "deny_once", "deny_always")
DEFAULT_TIMEOUT_MS = 300_000
_MAX_SUMMARY = 500

FILE_TOOLS = {"Read", "Write", "Edit"}


class ApprovalError(Exception):
    """审批操作失败：code 供 HTTP 映射，message 直接给用户。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)


@dataclass
class PendingApproval:
    id: str
    session_id: str
    tool_use_id: str
    tool_name: str
    reason: str | None
    message: str | None
    suggestions: tuple[str, ...]
    created_at: float
    expires_at: float
    input_summary: str
    cwd: str
    _input: dict = field(default_factory=dict, repr=False)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "session_id": self.session_id,
            "tool_use_id": self.tool_use_id,
            "tool_name": self.tool_name,
            "reason": self.reason,
            "message": self.message,
            "suggestions": list(self.suggestions),
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "input_summary": self.input_summary,
        }


@dataclass
class _Waiter:
    event: threading.Event = field(default_factory=threading.Event)
    result: PermissionResult | None = None


class ApprovalBroker:
    def __init__(
        self,
        *,
        store: RuleStore | None = None,
        timeout_ms: int | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.timeout_ms = int(timeout_ms if timeout_ms is not None else DEFAULT_TIMEOUT_MS)
        self._clock = clock
        self._lock = threading.RLock()
        self._pending: dict[str, dict[str, PendingApproval]] = {}
        self._waiters: dict[str, _Waiter] = {}
        self._decided: set[str] = set()
        self._expired: set[str] = set()

    # ---------------------------------------------------------- 等待侧

    def decide_request(
        self, tool_use: ToolUse, permission: PermissionResult, context: ToolContext
    ) -> PermissionResult:
        """Dispatcher 的 approval 回调：挂起直到用户裁决或超时（超时=拒绝）。"""
        session_id = str(context.session_id or "")
        if not session_id:
            return PermissionResult.deny(
                "Approval requires a session; refusing to run without one.",
                reason="approval_unavailable",
            )

        approval = self._build(tool_use, permission, context, session_id)
        waiter = _Waiter()
        with self._lock:
            self._pending.setdefault(session_id, {})[approval.id] = approval
            self._waiters[approval.id] = waiter

        timeout_s = max(0.001, self.timeout_ms / 1000.0)
        try:
            finished = waiter.event.wait(timeout_s)
        finally:
            with self._lock:
                self._pending.get(session_id, {}).pop(approval.id, None)
                self._waiters.pop(approval.id, None)
                if not finished:
                    self._expired.add(approval.id)

        if not finished or waiter.result is None:
            return PermissionResult.deny(
                f"Approval timed out after {self.timeout_ms} ms; the tool was not run.",
                reason="approval_timeout",
                suggestions=approval.suggestions,
            )
        return waiter.result

    def _build(
        self, tool_use: ToolUse, permission: PermissionResult, context: ToolContext, session_id: str
    ) -> PendingApproval:
        payload = dict(tool_use.input or {})
        suggestions = tuple(permission.suggestions or ())
        if not suggestions:
            try:
                suggestions = suggestRule(tool_use.name, payload, context)
            except Exception:  # noqa: BLE001 - 建议失败不能挡住审批
                suggestions = ()
        now = self._clock()
        return PendingApproval(
            id=uuid.uuid4().hex,
            session_id=session_id,
            tool_use_id=str(tool_use.id),
            tool_name=str(tool_use.name),
            reason=permission.reason,
            message=permission.message,
            suggestions=suggestions,
            created_at=now,
            expires_at=now + self.timeout_ms / 1000.0,
            input_summary=self._summarize(payload),
            cwd=str(context.cwd),
            _input=payload,
        )

    @staticmethod
    def _summarize(payload: Mapping) -> str:
        try:
            safe = redactDeep(dict(payload))
            text = json.dumps(safe, ensure_ascii=False, default=str)
        except Exception:  # noqa: BLE001
            text = str(payload)
        return text[:_MAX_SUMMARY]

    # ---------------------------------------------------------- 裁决侧

    def pending(self, session_id) -> list[dict]:
        key = str(session_id)
        with self._lock:
            items = list(self._pending.get(key, {}).values())
        items.sort(key=lambda item: item.created_at)
        return [item.to_dict() for item in items]

    def get(self, session_id, approval_id) -> PendingApproval | None:
        with self._lock:
            return self._pending.get(str(session_id), {}).get(str(approval_id))

    def decide(self, session_id, approval_id, decision: str) -> dict:
        key = str(session_id)
        aid = str(approval_id)
        if decision not in DECISIONS:
            raise ApprovalError(
                "invalid_decision",
                f"Unknown decision: {decision!r}. Expected one of {list(DECISIONS)}.",
            )

        with self._lock:
            approval = self._pending.get(key, {}).get(aid)
            if approval is None:
                if aid in self._decided:
                    raise ApprovalError("approval_already_decided", "This approval was already decided.")
                if aid in self._expired:
                    raise ApprovalError("approval_expired", "This approval has expired.")
                raise ApprovalError("approval_not_found", "No such approval for this session.")

        rule = None
        if decision in ("allow_always", "deny_always"):
            rule = self._sessionRule("allow" if decision.startswith("allow") else "deny", approval)
        if decision == "allow_always" and rule is None:
            raise ApprovalError(
                "approval_not_allowed",
                "This request cannot be always-allowed; use allow_once.",
            )

        with self._lock:
            bucket = self._pending.get(key, {})
            if bucket.get(aid) is not approval:  # 已被别的请求裁决
                raise ApprovalError("approval_already_decided", "This approval was already decided.")
            bucket.pop(aid, None)
            waiter = self._waiters.pop(aid, None)
            self._decided.add(aid)

        if rule is not None and self.store is not None:
            try:
                self.store.addSessionRule(approval.session_id, rule)
            except Exception:  # noqa: BLE001 - 落规则失败不影响本次裁决
                pass

        if decision.startswith("allow"):
            result = PermissionResult.allow(
                reason="approved_always" if rule is not None else "approved",
            )
        else:
            result = PermissionResult.deny(
                "The user denied this tool call.",
                reason="approval_denied",
                suggestions=approval.suggestions,
            )

        if waiter is not None:
            waiter.result = result
            waiter.event.set()
        return {
            "approval_id": aid,
            "session_id": key,
            "decision": decision,
            "rule": str(rule) if rule is not None else None,
        }

    def _sessionRule(self, behavior: str, approval: PendingApproval) -> PermissionRule | None:
        """生成安全的会话规则；生成不出来就退化成一次性裁决。"""
        tool = resolveCanonicalTool(approval.tool_name)
        payload = approval._input or {}

        if tool == "Bash":
            command = str(payload.get("command") or "")
            if not command:
                return None
            try:
                from shell_runtime import classify

                analysis = classify(command, approval.cwd)
            except Exception:  # noqa: BLE001
                return None
            # 只允许单条命令：`ls; rm -rf` 不能被一条前缀规则放行
            if analysis.forbidden is not None or len(analysis.segments) != 1:
                return None
            head = str(analysis.head or "").strip()
            if not head:
                return None
            try:
                return parseRule(f"Bash({head}:*)", behavior=behavior, source="session")
            except Exception:  # noqa: BLE001
                return None

        if tool in FILE_TOOLS:
            value = payload.get("file_path")
            if not value:
                return None
            target = expand_path(value, approval.cwd)
            return PermissionRule(
                behavior=behavior,
                tool=tool,
                pattern=to_posix(target),
                source="session",
            )

        if behavior == "deny" and tool in ("TaskOutput", "TaskStop"):
            return PermissionRule(behavior=behavior, tool=tool, pattern="*", source="session")
        return None

    # ---------------------------------------------------------- 清理

    def clear_session(self, session_id) -> int:
        key = str(session_id)
        with self._lock:
            items = list(self._pending.pop(key, {}).values())
            count = len(items)
            for item in items:
                waiter = self._waiters.pop(item.id, None)
                if waiter is not None:
                    waiter.result = PermissionResult.deny(
                        "The session was reset while approval was pending.",
                        reason="approval_cancelled",
                    )
                    waiter.event.set()
        return count

    def pending_count(self) -> int:
        with self._lock:
            return sum(len(bucket) for bucket in self._pending.values())


__all__ = [
    "DECISIONS",
    "DEFAULT_TIMEOUT_MS",
    "ApprovalBroker",
    "ApprovalError",
    "PendingApproval",
]
