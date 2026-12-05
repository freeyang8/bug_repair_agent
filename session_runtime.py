"""会话运行态：中断信号、进度快照与中断尾部修复。

这里的运行态全部是进程内瞬态数据，不是事实源：
  - 事实源仍是 `sessions/<sid>.json` 与会话 transcript；
  - 本模块只回答"当前这一轮跑到哪了、是否被要求停止"；
  - 进程重启后运行态丢失，但可以从已落盘消息里判断是否有未完成的轮次，
    并用 `repairDanglingToolCalls` 补齐缺失的 tool_result，让下一轮可继续。

取消语义与参考实现一致：停止只是发信号，不删除任何已产生的内容。
  - 已经开始的模型调用会跑完，然后把这一轮关掉；
  - 尚未分派的工具调用合成一条明确的"未执行"结果；
  - 已执行的工具结果保持原样。
"""
from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Iterable

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AnyMessage, ToolMessage

ACTIVE_STATUSES = ("running", "stopping")
TERMINAL_STATUSES = ("completed", "cancelled", "error")
_MAX_EVENTS = 60

TOOL_NOT_STARTED = (
    "Tool call {name} was not started before the turn was interrupted. "
    "It is safe to retry."
)
TOOL_OUTCOME_UNKNOWN = (
    "Tool call {name} was interrupted after dispatch; its outcome is unknown. "
    "Verify side effects before retrying; only read-only or idempotent calls "
    "may be retried directly."
)

_DETAIL_KEYS = (
    "command",
    "cmd",
    "file_path",
    "path",
    "query",
    "pattern",
    "description",
    "subject",
    "prompt",
    "url",
)


@dataclass
class RunState:
    session_id: str
    turn_id: str
    started_at: float
    status: str = "running"
    phase: str = "thinking"
    activity: str = "正在思考"
    step: int = 0
    error: str | None = None
    finished_at: float | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    events: deque = field(default_factory=lambda: deque(maxlen=_MAX_EVENTS))
    _seq: int = 0

    @property
    def cancel_requested(self) -> bool:
        return self.cancel_event.is_set()

    def addEvent(
        self,
        kind: str,
        label: str,
        *,
        detail: str = "",
        tool: str = "",
        duration_ms: int | None = None,
    ) -> None:
        self._seq += 1
        self.events.append(
            {
                "seq": self._seq,
                "at": time.time(),
                "kind": str(kind),
                "label": str(label),
                "detail": str(detail or "")[:200],
                "tool": str(tool or ""),
                "duration_ms": duration_ms,
            }
        )

    def toDict(self) -> dict:
        now = self.finished_at or time.time()
        status = self.status
        return {
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "status": status,
            "running": status in ACTIVE_STATUSES,
            "stopping": status == "stopping",
            "phase": self.phase,
            "activity": self.activity,
            "step": self.step,
            "error": self.error,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed_ms": max(0, int((now - self.started_at) * 1000)),
            "events": list(self.events),
        }


class SessionRunRegistry:
    """一个会话同时最多一个运行中的 turn；结束后保留最后一次快照。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._active: dict[str, RunState] = {}
        self._last: dict[str, RunState] = {}

    # ---------------------------------------------------------- 生命周期

    def begin(self, session_id: str, turn_id: str) -> RunState:
        sid = str(session_id)
        with self._lock:
            previous = self._active.get(sid)
            if previous is not None:
                previous.status = "cancelled"
                previous.finished_at = time.time()
                previous.addEvent("cancelled", "上一轮已被新的请求替换")
                self._last[sid] = previous
            state = RunState(session_id=sid, turn_id=str(turn_id), started_at=time.time())
            state.addEvent("start", "开始处理")
            self._active[sid] = state
            return state

    def finish(
        self,
        session_id: str,
        status: str,
        *,
        error: str | None = None,
    ) -> RunState | None:
        sid = str(session_id)
        if status not in TERMINAL_STATUSES:
            raise ValueError(f"unknown terminal status: {status!r}")
        with self._lock:
            state = self._active.get(sid)
            if state is None:
                return self._last.get(sid)
            if state.cancel_requested and status == "completed":
                status = "cancelled"
            state.status = status
            state.error = str(error)[:500] if error else None
            state.finished_at = time.time()
            state.phase = "idle"
            labels = {
                "completed": "本轮完成",
                "cancelled": "已停止",
                "error": "本轮失败",
            }
            state.addEvent(status, labels[status])
            self._last[sid] = state
            self._active.pop(sid, None)
            return state

    def reset(self, session_id: str) -> None:
        sid = str(session_id)
        with self._lock:
            self._active.pop(sid, None)
            self._last.pop(sid, None)

    def resetForTests(self) -> None:
        with self._lock:
            self._active.clear()
            self._last.clear()

    # ---------------------------------------------------------- 查询

    def active(self, session_id: str) -> RunState | None:
        with self._lock:
            return self._active.get(str(session_id))

    def isActive(self, session_id: str) -> bool:
        return self.active(session_id) is not None

    def snapshot(self, session_id: str) -> dict | None:
        sid = str(session_id)
        with self._lock:
            state = self._active.get(sid) or self._last.get(sid)
            return state.toDict() if state is not None else None

    def cancelRequested(self, session_id: str) -> bool:
        state = self.active(session_id)
        return bool(state and state.cancel_requested)

    # ---------------------------------------------------------- 停止

    def requestStop(self, session_id: str) -> dict:
        sid = str(session_id)
        with self._lock:
            state = self._active.get(sid)
            if state is None:
                return {"found": False, "status": "idle", "session_id": sid}
            if state.status == "running":
                state.status = "stopping"
                state.activity = "正在停止"
                state.addEvent("stopping", "收到停止请求")
                state.cancel_event.set()
            return {
                "found": True,
                "status": state.status,
                "session_id": sid,
            }

    # ---------------------------------------------------------- 进度更新

    def _mutate(self, session_id: str, fn) -> None:
        state = self.active(session_id)
        if state is None:
            return
        with self._lock:
            fn(state)

    def modelStarted(self, session_id: str) -> None:
        def update(state: RunState) -> None:
            state.step += 1
            state.phase = "thinking"
            state.activity = "正在思考"
            state.addEvent("thinking", f"第 {state.step} 步：正在思考")

        self._mutate(session_id, update)

    def modelEnded(self, session_id: str, *, tool_calls: int = 0) -> None:
        def update(state: RunState) -> None:
            if tool_calls:
                state.activity = f"准备调用 {tool_calls} 个工具"
                state.addEvent("thought", f"模型请求 {tool_calls} 个工具调用")
            else:
                state.activity = "正在整理回复"
                state.addEvent("thought", "模型响应完成")

        self._mutate(session_id, update)

    def modelFailed(self, session_id: str, error) -> None:
        def update(state: RunState) -> None:
            state.addEvent("error", f"模型调用失败：{error.__class__.__name__}")
            state.error = str(error)[:500]

        self._mutate(session_id, update)

    def toolStarted(self, session_id: str, name: str, inputs=None) -> None:
        tool = str(name or "tool")
        detail = describeToolInput(inputs)

        def update(state: RunState) -> None:
            state.phase = "tools"
            state.activity = f"正在执行 {tool}" + (f" · {detail}" if detail else "")
            state.addEvent("tool_start", f"调用 {tool}", detail=detail, tool=tool)

        self._mutate(session_id, update)

    def toolEnded(
        self,
        session_id: str,
        name: str,
        *,
        duration_ms: int = 0,
        is_error: bool = False,
    ) -> None:
        tool = str(name or "tool")
        label = f"{tool} {'失败' if is_error else '完成'}"

        def update(state: RunState) -> None:
            state.phase = "thinking"
            state.activity = "正在思考"
            state.addEvent(
                "tool_error" if is_error else "tool_end",
                label,
                tool=tool,
                duration_ms=max(0, int(duration_ms or 0)),
            )

        self._mutate(session_id, update)


def describeToolInput(inputs) -> str:
    """从工具入参里挑一个最能说明"在干什么"的字段，长度受限。"""
    if not isinstance(inputs, dict):
        return ""
    for key in _DETAIL_KEYS:
        value = inputs.get(key)
        if isinstance(value, (str, int, float)) and str(value).strip():
            text = " ".join(str(value).split())
            return text[:140] + ("…" if len(text) > 140 else "")
    return ""


class ProgressCallbackHandler(BaseCallbackHandler):
    """把 LangChain 的模型/工具边界折叠成会话进度；任何异常都不能影响对话。"""

    raise_error = False

    def __init__(self, registry: SessionRunRegistry, session_id: str) -> None:
        super().__init__()
        self.registry = registry
        self.session_id = str(session_id)
        self._started: dict[str, float] = {}
        self._names: dict[str, str] = {}
        self._lock = threading.RLock()

    def _safe(self, fn) -> None:
        try:
            fn()
        except Exception:  # noqa: BLE001 - 进度是 best-effort
            pass

    def on_chat_model_start(self, serialized, messages, **kwargs):
        self._safe(lambda: self.registry.modelStarted(self.session_id))

    def on_llm_end(self, response, **kwargs):
        calls = 0
        try:
            generations = getattr(response, "generations", None) or []
            if generations and generations[0]:
                message = getattr(generations[0][0], "message", None)
                calls = len(getattr(message, "tool_calls", None) or [])
        except Exception:
            calls = 0
        self._safe(lambda: self.registry.modelEnded(self.session_id, tool_calls=calls))

    def on_llm_error(self, error, **kwargs):
        self._safe(lambda: self.registry.modelFailed(self.session_id, error))

    def on_tool_start(self, serialized, input_str, **kwargs):
        name = None
        if isinstance(serialized, dict):
            name = serialized.get("name")
        name = name or kwargs.get("name") or "tool"
        inputs = kwargs.get("inputs")
        if inputs is None:
            try:
                import json

                inputs = json.loads(input_str) if isinstance(input_str, str) else input_str
            except Exception:
                inputs = {"input": input_str}
        with self._lock:
            self._started[str(kwargs.get("run_id"))] = time.perf_counter()
            self._names[str(kwargs.get("run_id"))] = str(name)
        self._safe(lambda: self.registry.toolStarted(self.session_id, name, inputs))

    def on_tool_end(self, output, **kwargs):
        run_id = str(kwargs.get("run_id"))
        with self._lock:
            started = self._started.pop(run_id, None)
            name = self._names.pop(run_id, None)
        duration_ms = int((time.perf_counter() - started) * 1000) if started else 0
        is_error = getattr(output, "status", None) == "error"
        name = (
            getattr(output, "name", None)
            or name
            or kwargs.get("name")
            or "tool"
        )
        self._safe(
            lambda: self.registry.toolEnded(
                self.session_id, name, duration_ms=duration_ms, is_error=is_error
            )
        )

    def on_tool_error(self, error, **kwargs):
        run_id = str(kwargs.get("run_id"))
        with self._lock:
            started = self._started.pop(run_id, None)
            name = self._names.pop(run_id, None) or kwargs.get("name") or "tool"
        duration_ms = int((time.perf_counter() - started) * 1000) if started else 0
        self._safe(
            lambda: self.registry.toolEnded(
                self.session_id, name, duration_ms=duration_ms, is_error=True
            )
        )


# ---------------------------------------------------------------- 中断尾部


def pendingToolCalls(messages: Iterable[AnyMessage]) -> list[dict]:
    """找出没有对应 tool_result 的工具调用。"""
    items = list(messages or [])
    answered = {
        str(getattr(message, "tool_call_id", ""))
        for message in items
        if isinstance(message, ToolMessage) and getattr(message, "tool_call_id", None)
    }
    pending: list[dict] = []
    for message in items:
        for call in getattr(message, "tool_calls", None) or []:
            call_id = str(call.get("id") or "")
            if call_id and call_id not in answered:
                pending.append(
                    {
                        "id": call_id,
                        "name": str(call.get("name") or "tool"),
                    }
                )
    return pending


def repairDanglingToolCalls(
    messages: Iterable[AnyMessage],
    *,
    dispatched_ids: Iterable[str] = (),
) -> tuple[list[AnyMessage], list[dict]]:
    """给未完成的 tool call 补一条合成错误结果，避免下一轮历史不合法。

    `dispatched_ids` 来自 transcript：记录过 tool_result 的调用说明已经分派过，
    结果按"未知"处理；其余按"未开始"处理，提示模型可以安全重试。
    """
    items = list(messages or [])
    dispatched = {str(item) for item in (dispatched_ids or ()) if str(item)}
    pending = pendingToolCalls(items)
    if not pending:
        return items, []
    repairs: list[ToolMessage] = []
    for call in pending:
        template = TOOL_OUTCOME_UNKNOWN if call["id"] in dispatched else TOOL_NOT_STARTED
        repairs.append(
            ToolMessage(
                content=template.format(name=call["name"]),
                tool_call_id=call["id"],
                name=call["name"],
                status="error",
            )
        )
    return [*items, *repairs], pending


def lastMessageNeedsResume(messages: Iterable[AnyMessage]) -> bool:
    """最后一条消息不是"正常收尾的助手回复"时，说明这一轮可能没跑完。"""
    items = list(messages or [])
    if not items:
        return False
    if pendingToolCalls(items):
        return True
    last = items[-1]
    kind = getattr(last, "type", None)
    if kind in ("human", "tool"):
        return True
    return bool(getattr(last, "tool_calls", None))


RUNS = SessionRunRegistry()
