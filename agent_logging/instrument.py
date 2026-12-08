"""执行边界打点：用户输入 / 模型请求 / 模型响应 / 工具调用 / 工具结果 /
权限决策 / 上下文压缩 / Session 生命周期 / 错误。

打点靠 langchain 的 BaseCallbackHandler 挂在 config["callbacks"] 上，
不需要改 agent_loop.py 的图（已实测：节点内部不转发 config 也会触发模型回调）。
"""
import json
import os
import platform
import threading
import time

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import ToolMessage

from . import config, context, langfuse, redact
from .context import LogContext
from .debug_log import logForDebugging
from .error_log import logError
from .telemetry import emit, flushTelemetry
from .transcript import recordTranscript

_KEEP_META = ("model_name", "model", "finish_reason", "request_id", "id")

_lock = threading.RLock()
_TURN_ERRORS: dict[str, dict] = {}
_metadata_written: set[str] = set()
_STATS = {"callback_errors": 0, "turns": 0}


def _bump(key: str, count: int = 1) -> None:
    with _lock:
        _STATS[key] = _STATS.get(key, 0) + count


def _jsonable(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    return str(value)


def _first_message(response):
    try:
        generations = getattr(response, "generations", None) or []
        if generations and generations[0]:
            return getattr(generations[0][0], "message", None)
    except Exception:
        pass
    return None


def _assistant_message(message) -> dict:
    metadata = getattr(message, "response_metadata", None) or {}
    tool_calls = []
    for call in getattr(message, "tool_calls", None) or []:
        if isinstance(call, dict):
            tool_calls.append(
                {
                    "id": call.get("id"),
                    "name": call.get("name"),
                    "args": _jsonable(call.get("args")),
                }
            )
    return {
        "role": "assistant",
        "id": getattr(message, "id", None),
        "content": _jsonable(getattr(message, "content", "")),
        "tool_calls": tool_calls,
        "usage": getattr(message, "usage_metadata", None),
        "response_metadata": {
            key: metadata[key] for key in _KEEP_META if key in metadata and metadata[key] is not None
        },
    }


class BoundaryCallbackHandler(BaseCallbackHandler):
    """一次 turn 一个实例：携带关联字段，把每个执行边界落到三层日志。"""

    def __init__(self, ctx: LogContext, session_id: str):
        super().__init__()
        self.ctx = ctx
        self.session_id = str(session_id)
        self._models: dict[str, dict] = {}
        self._tools: dict[str, dict] = {}
        self._nodes: dict[str, dict] = {}
        self._state_lock = threading.RLock()

    # -- 内部工具 -----------------------------------------------------
    def _safe(self, name: str, fn) -> None:
        try:
            fn()
        except Exception as exc:  # 回调里的异常绝不能把一次对话搞挂
            _bump("callback_errors")
            try:
                logError(exc, source="instrument")
            except Exception:
                pass
            if config.isHardFail():
                raise

    def _pop(self, store: dict, run_id) -> dict | None:
        key = str(run_id)
        with self._state_lock:
            return store.pop(key, None)

    def _note_turn_error(self, code: str, source: str) -> None:
        turn_id = self.ctx.turn_id or ""
        with _lock:
            _TURN_ERRORS[turn_id] = {"error_code": code, "source": source}

    @staticmethod
    def _duration(info: dict | None) -> int:
        if not info:
            return 0
        return int((time.perf_counter() - info["started"]) * 1000)

    # -- 模型边界 -----------------------------------------------------
    def on_chat_model_start(self, serialized, messages, **kwargs):
        self._safe("on_chat_model_start", lambda: self._on_model_start(serialized, kwargs))

    def _on_model_start(self, serialized, kwargs) -> None:
        metadata = kwargs.get("metadata") or {}
        request_id = context.newRequestId()
        with self._state_lock:
            self._models[str(kwargs.get("run_id"))] = {
                "request_id": request_id,
                "started": time.perf_counter(),
                "node": metadata.get("langgraph_node"),
                "step": metadata.get("langgraph_step"),
                "model": serialized.get("name") if isinstance(serialized, dict) else None,
            }
        logForDebugging(
            f"model request started node={metadata.get('langgraph_node')}",
            {"level": "info", "category": "api"},
            request_id=request_id,
            outcome="started",
        )

    def on_llm_end(self, response, **kwargs):
        self._safe("on_llm_end", lambda: self._on_llm_end(response, kwargs))

    def _on_llm_end(self, response, kwargs) -> None:
        info = self._pop(self._models, kwargs.get("run_id"))
        duration = self._duration(info)
        request_id = info["request_id"] if info else context.newRequestId()
        message = _first_message(response)
        usage = (getattr(message, "usage_metadata", None) or {}) if message is not None else {}
        metadata = (getattr(message, "response_metadata", None) or {}) if message is not None else {}
        model_name = metadata.get("model_name") or metadata.get("model") or (info or {}).get("model")
        if message is not None:
            recordTranscript(
                self.session_id,
                {
                    "type": "assistant",
                    "uuid": getattr(message, "id", None) or None,
                    "message": _assistant_message(message),
                },
            )
        logForDebugging(
            "model response received",
            {"level": "info", "category": "api"},
            request_id=request_id,
            duration_ms=duration,
            outcome="success",
        )
        emit(
            "model_query_succeeded",
            {
                "request_id": request_id,
                "duration_ms": duration,
                "model": model_name,
                "input_tokens": usage.get("input_tokens"),
                "output_tokens": usage.get("output_tokens"),
                "total_tokens": usage.get("total_tokens"),
                "tool_calls": len(getattr(message, "tool_calls", None) or []) if message is not None else 0,
                "step": (info or {}).get("step"),
            },
        )

    def on_llm_error(self, error, **kwargs):
        self._safe("on_llm_error", lambda: self._on_llm_error(error, kwargs))

    def _on_llm_error(self, error, kwargs) -> None:
        info = self._pop(self._models, kwargs.get("run_id"))
        duration = self._duration(info)
        request_id = info["request_id"] if info else None
        code = redact.classifyError(error, "model")
        self._note_turn_error(code, "model")
        logForDebugging(
            "model request failed",
            {"level": "error", "category": "api"},
            request_id=request_id,
            duration_ms=duration,
            outcome="failure",
            error_code=code,
        )
        emit(
            "model_query_failed",
            {"request_id": request_id, "duration_ms": duration, "error_code": code, "success": False},
        )
        logError(error, source="model", error_code=code)

    # -- 工具边界 -----------------------------------------------------
    def on_tool_start(self, serialized, input_str, **kwargs):
        self._safe("on_tool_start", lambda: self._on_tool_start(serialized, input_str, kwargs))

    def _on_tool_start(self, serialized, input_str, kwargs) -> None:
        name = None
        if isinstance(serialized, dict):
            name = serialized.get("name")
        name = name or kwargs.get("name")
        tool_use_id = kwargs.get("tool_call_id")
        arguments = kwargs.get("inputs", input_str)
        with self._state_lock:
            self._tools[str(kwargs.get("run_id"))] = {
                "tool_use_id": tool_use_id,
                "tool_name": name,
                "started": time.perf_counter(),
            }
        try:
            args_text = json.dumps(arguments, ensure_ascii=False, default=str)
        except Exception:
            args_text = str(arguments)
        args_text = redact.redact(args_text)[:2000]
        logForDebugging(
            f"tool call started name={name} args={args_text}",
            {"level": "info", "category": "tool"},
            tool_use_id=tool_use_id,
            outcome="started",
        )
        # 本计划没有权限审批系统：工具能执行就是一次 allow 决策（见决策 D7）
        emit(
            "permission_decided",
            {
                "decision": "allow",
                "reason": "no_permission_system",
                "tool_name": name,
                "tool_use_id": tool_use_id,
                "outcome": "allow",
            },
        )

    def on_tool_end(self, output, **kwargs):
        self._safe("on_tool_end", lambda: self._on_tool_end(output, kwargs))

    def _on_tool_end(self, output, kwargs) -> None:
        info = self._pop(self._tools, kwargs.get("run_id"))
        duration = self._duration(info)
        if isinstance(output, ToolMessage):
            tool_use_id = output.tool_call_id or (info or {}).get("tool_use_id")
            name = output.name or (info or {}).get("tool_name")
            content = output.content
            is_error = getattr(output, "status", None) == "error"
        else:
            tool_use_id = (info or {}).get("tool_use_id")
            name = (info or {}).get("tool_name")
            content = output
            is_error = False
        recordTranscript(
            self.session_id,
            {
                "type": "tool_result",
                "uuid": f"tool_result:{tool_use_id}" if tool_use_id else None,
                "message": {
                    "role": "tool",
                    "tool_call_id": tool_use_id,
                    "name": name,
                    "content": _jsonable(content),
                    "is_error": is_error,
                    "delivered_to_model": True,
                },
            },
        )
        logForDebugging(
            f"tool call finished name={name}",
            {"level": "error" if is_error else "info", "category": "tool"},
            tool_use_id=tool_use_id,
            duration_ms=duration,
            outcome="failure" if is_error else "success",
            error_code="TOOL_ERROR" if is_error else None,
        )
        emit(
            "tool_exec_failed" if is_error else "tool_exec_succeeded",
            {
                "tool_name": name,
                "tool_use_id": tool_use_id,
                "duration_ms": duration,
                "success": not is_error,
                "error_code": "TOOL_ERROR" if is_error else None,
            },
        )
        if is_error:
            logError(
                f"tool {name} returned error: {content}",
                source="tool",
                error_code="TOOL_ERROR",
                tool_use_id=tool_use_id,
            )

    def on_tool_error(self, error, **kwargs):
        self._safe("on_tool_error", lambda: self._on_tool_error(error, kwargs))

    def _on_tool_error(self, error, kwargs) -> None:
        info = self._pop(self._tools, kwargs.get("run_id"))
        duration = self._duration(info)
        tool_use_id = kwargs.get("tool_call_id") or (info or {}).get("tool_use_id")
        name = (info or {}).get("tool_name")
        code = redact.classifyError(error, "tool")
        self._note_turn_error(code, "tool")
        recordTranscript(
            self.session_id,
            {
                "type": "tool_result",
                "uuid": f"tool_result:{tool_use_id}" if tool_use_id else None,
                "message": {
                    "role": "tool",
                    "tool_call_id": tool_use_id,
                    "name": name,
                    "content": f"Error: {error}",
                    "is_error": True,
                    "delivered_to_model": False,
                },
            },
        )
        logForDebugging(
            f"tool call failed name={name}",
            {"level": "error", "category": "tool"},
            tool_use_id=tool_use_id,
            duration_ms=duration,
            outcome="failure",
            error_code=code,
        )
        emit(
            "tool_exec_failed",
            {
                "tool_name": name,
                "tool_use_id": tool_use_id,
                "duration_ms": duration,
                "success": False,
                "error_code": code,
            },
        )
        logError(error, source="tool", error_code=code, tool_use_id=tool_use_id)

    # -- 节点边界（只处理节点级 run，嵌套 runnable 的 chain 事件忽略） ----
    def on_chain_start(self, serialized, inputs, **kwargs):
        tags = kwargs.get("tags") or ()
        if not any(str(tag).startswith("graph:step:") for tag in tags):
            return
        self._safe("on_chain_start", lambda: self._on_node_start(kwargs))

    def _on_node_start(self, kwargs) -> None:
        metadata = kwargs.get("metadata") or {}
        node = metadata.get("langgraph_node")
        step = metadata.get("langgraph_step")
        with self._state_lock:
            self._nodes[str(kwargs.get("run_id"))] = {
                "started": time.perf_counter(),
                "node": node,
                "step": step,
            }
        logForDebugging(
            f"node started name={node} step={step}",
            {"level": "debug", "category": "graph"},
        )

    def on_chain_end(self, outputs, **kwargs):
        info = self._pop(self._nodes, kwargs.get("run_id"))
        if info is None:
            return
        self._safe("on_chain_end", lambda: self._on_node_end(info))

    def _on_node_end(self, info: dict) -> None:
        duration = self._duration(info)
        logForDebugging(
            f"node finished name={info.get('node')} step={info.get('step')}",
            {"level": "debug", "category": "graph"},
            duration_ms=duration,
            outcome="success",
        )

    def on_chain_error(self, error, **kwargs):
        info = self._pop(self._nodes, kwargs.get("run_id"))
        if info is None:
            return
        self._safe("on_chain_error", lambda: self._on_node_error(error, info))

    def _on_node_error(self, error, info: dict) -> None:
        code = redact.classifyError(error)
        logForDebugging(
            f"node failed name={info.get('node')} step={info.get('step')}",
            {"level": "error", "category": "graph"},
            duration_ms=self._duration(info),
            outcome="failure",
            error_code=code,
        )


# ---------------------------------------------------------------- 边界入口

def buildRunConfig(ctx: LogContext) -> dict:
    handler = BoundaryCallbackHandler(ctx, ctx.session_id or "")
    return {
        "callbacks": [handler, *langfuse.currentCallbacks()],
        "tags": [f"session:{ctx.session_id}", f"turn:{ctx.turn_id}"],
        "metadata": {
            "session_id": ctx.session_id,
            "turn_id": ctx.turn_id,
            "trace_id": ctx.trace_id,
        },
    }


def startTurn(session_id: str, trace_id: str | None = None) -> LogContext:
    ctx = context.newTurnContext(session_id, trace_id)
    _bump("turns")
    recordTranscript(
        str(session_id),
        {
            "type": "turn",
            "message": {
                "event": "start",
                "turn_id": ctx.turn_id,
                "trace_id": ctx.trace_id,
                "outcome": "started",
            },
        },
    )
    logForDebugging(
        "turn started",
        {"level": "info", "category": "turn"},
        session_id=ctx.session_id,
        turn_id=ctx.turn_id,
        trace_id=ctx.trace_id,
    )
    return ctx


def recordUserInput(session_id: str, text: str, message_id: str | None = None) -> None:
    session = str(session_id)
    recordTranscript(
        session,
        {
            "type": "user",
            "uuid": message_id or None,
            "message": {"role": "user", "content": text, "id": message_id},
        },
    )
    logForDebugging(
        f"user input received length={len(text or '')}",
        {"level": "info", "category": "session"},
        session_id=session,
    )
    emit("user_input_accepted", {"session_id": session, "message_count": 1})


def recordCheckpoint(session_id: str, kind: str, path: str, message_count: int) -> None:
    session = str(session_id)
    recordTranscript(
        session,
        {
            "type": "checkpoint",
            "message": {"kind": kind, "path": path, "message_count": message_count},
        },
    )
    logForDebugging(
        f"checkpoint written kind={kind}",
        {"level": "debug", "category": "session"},
        session_id=session,
        message_count=message_count,
    )


def recordTurnEnd(
    ctx: LogContext,
    *,
    duration_ms: int,
    message_count: int,
    outcome: str = "success",
    error_code: str | None = None,
) -> None:
    """写 turn 结尾。默认 success；中断时用 outcome='aborted' 保留同一套平衡日志。"""
    success = outcome == "success"
    recordTranscript(
        ctx.session_id or "",
        {
            "type": "turn",
            "message": {
                "event": "end",
                "turn_id": ctx.turn_id,
                "trace_id": ctx.trace_id,
                "outcome": outcome,
                "error_code": error_code,
                "duration_ms": duration_ms,
                "message_count": message_count,
            },
        },
    )
    logForDebugging(
        "turn finished" if success else f"turn ended outcome={outcome}",
        {"level": "info" if success else "warn", "category": "turn"},
        session_id=ctx.session_id,
        turn_id=ctx.turn_id,
        trace_id=ctx.trace_id,
        duration_ms=duration_ms,
        outcome=outcome,
        error_code=error_code,
    )
    emit(
        "turn_succeeded" if success else "turn_failed",
        {
            "duration_ms": duration_ms,
            "message_count": message_count,
            "success": success,
            "error_code": error_code,
        },
    )
    _flush()


def recordTurnAborted(ctx: LogContext, error, *, duration_ms: int | None = None) -> None:
    code = None
    with _lock:
        info = _TURN_ERRORS.pop(ctx.turn_id or "", None)
    if info:
        code = info.get("error_code")
    if not code:
        code = redact.classifyError(error)
    recordTranscript(
        ctx.session_id or "",
        {
            "type": "turn",
            "message": {
                "event": "aborted",
                "turn_id": ctx.turn_id,
                "trace_id": ctx.trace_id,
                "outcome": "failure",
                "error_code": code,
                "duration_ms": duration_ms,
            },
        },
    )
    logError(error, source="agent", error_code=code)
    logForDebugging(
        "turn aborted",
        {"level": "error", "category": "turn"},
        session_id=ctx.session_id,
        turn_id=ctx.turn_id,
        trace_id=ctx.trace_id,
        duration_ms=duration_ms,
        outcome="failure",
        error_code=code,
    )
    emit(
        "turn_failed",
        {"error_code": code, "duration_ms": duration_ms or 0, "success": False},
    )
    _flush()


def recordSessionEvent(session_id: str, event: str, **fields) -> None:
    session = str(session_id)
    message = {"event": event}
    message.update(fields)
    recordTranscript(session, {"type": "session_event", "message": message})
    logForDebugging(
        f"session event {event}",
        {"level": "info", "category": "session"},
        session_id=session,
    )
    mapped = {
        "started": "session_started",
        "restored": "session_restored",
        "reset": "session_reset",
        "restore_failed": "session_restore_failed",
    }.get(event)
    if mapped:
        emit(mapped, {"success": event != "restore_failed", **{k: v for k, v in fields.items() if k == "message_count"}})


def recordSessionMetadata(session_id: str, extra: dict | None = None) -> None:
    session = str(session_id)
    with _lock:
        if session in _metadata_written:
            return
        _metadata_written.add(session)
    message = {
        "session_id": session,
        "started_at": config.nowIso(),
        "cwd": os.getcwd(),
        "process_run_id": config.getProcessRunId(),
        "python": platform.python_version(),
        "log_schema_version": config.TRANSCRIPT_SCHEMA_VERSION,
    }
    message.update(extra or {})
    recordTranscript(session, {"type": "session_metadata", "message": message})
    logForDebugging(
        f"session metadata written model={message.get('model')}",
        {"level": "info", "category": "session"},
        session_id=session,
    )


def recordCompactBoundary(
    session_id: str,
    *,
    trigger: str,
    pre_tokens: int,
    post_tokens: int,
    error=None,
) -> None:
    session = str(session_id)
    code = redact.classifyError(error) if error is not None else None
    recordTranscript(
        session,
        {
            "type": "compact_boundary",
            "message": {
                "trigger": trigger,
                "pre_tokens": pre_tokens,
                "post_tokens": post_tokens,
                "error_code": code,
            },
        },
    )
    logForDebugging(
        f"compact boundary trigger={trigger}",
        {"level": "info", "category": "session"},
        session_id=session,
        error_code=code,
    )
    if error is not None:
        emit("compact_failed", {"error_code": code, "success": False})
        logError(error, source="agent", error_code=code)
    else:
        emit("compact_succeeded", {"success": True})


def getInstrumentStats() -> dict:
    with _lock:
        return dict(_STATS)


def _flush() -> None:
    try:
        flushTelemetry()
    except Exception:
        pass


def _resetInstrumentForTests() -> None:
    with _lock:
        _TURN_ERRORS.clear()
        _metadata_written.clear()
        for key in _STATS:
            _STATS[key] = 0
