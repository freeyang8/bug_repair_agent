"""Langfuse 聊天追踪：一条 ``/chat`` 请求对应一个可选的 trace。"""
from __future__ import annotations

import contextvars
import os
from contextlib import AbstractContextManager
from typing import Any

from .context import LogContext

try:  # requirements.txt 声明了依赖；保留降级路径，避免部分安装破坏聊天服务。
    from langfuse import get_client, propagate_attributes
    from langfuse.langchain import CallbackHandler
except ImportError:  # pragma: no cover - 由缺少运行依赖的部署触发
    get_client = None
    propagate_attributes = None
    CallbackHandler = None


_CURRENT_SCOPE: contextvars.ContextVar["TraceScope | None"] = contextvars.ContextVar(
    "langfuse_trace_scope", default=None
)
_FALSEY = frozenset({"0", "false", "no", "off"})


def isEnabled() -> bool:
    """仅在完整凭据存在且未关闭时创建 trace；绝不记录密钥值。"""
    configured = (os.environ.get("LANGFUSE_TRACING") or "").strip().lower()
    if configured in _FALSEY:
        return False
    return bool(
        get_client is not None
        and propagate_attributes is not None
        and CallbackHandler is not None
        and (os.environ.get("LANGFUSE_PUBLIC_KEY") or "").strip()
        and (os.environ.get("LANGFUSE_SECRET_KEY") or "").strip()
    )


def currentCallbacks() -> list[Any]:
    """返回当前聊天 trace 的 LangChain 回调；无 trace 时返回空列表。"""
    scope = _CURRENT_SCOPE.get()
    return list(scope.callbacks) if scope is not None else []


class TraceScope(AbstractContextManager["TraceScope"]):
    """持有一轮聊天的 root observation 与回调上下文。"""

    def __init__(self, ctx: LogContext, message: str, *, model: str | None = None):
        self.ctx = ctx
        self.message = message
        self.model = model
        self.callbacks: list[Any] = []
        self.enabled = False
        self._root_cm = None
        self._attributes_cm = None
        self._root = None
        self._token = None

    def __enter__(self) -> "TraceScope":
        if not isEnabled():
            return self
        try:
            client = get_client()
            self._root_cm = client.start_as_current_observation(
                name="chat",
                as_type="chain",
                input={"message": self.message},
                metadata={
                    "turn_id": self.ctx.turn_id,
                    "client_trace_id": self.ctx.trace_id,
                    "model": self.model,
                },
            )
            self._root = self._root_cm.__enter__()
            self._attributes_cm = propagate_attributes(
                session_id=self.ctx.session_id,
                trace_name="chat",
                metadata={"turn_id": self.ctx.turn_id},
                tags=["chat"],
            )
            self._attributes_cm.__enter__()
            self.callbacks = [CallbackHandler()]
            self._token = _CURRENT_SCOPE.set(self)
            self.enabled = True
        except Exception:
            self._close_safely()
        return self

    def complete(self, reply: Any) -> None:
        if self.enabled:
            try:
                self._root.update(output={"reply": reply})
            except Exception:
                pass

    def fail(self, error: Exception) -> None:
        if self.enabled:
            try:
                self._root.update(level="ERROR", status_message=type(error).__name__)
            except Exception:
                pass

    def _close_safely(self) -> None:
        if self._token is not None:
            _CURRENT_SCOPE.reset(self._token)
            self._token = None
        if self._attributes_cm is not None:
            try:
                self._attributes_cm.__exit__(None, None, None)
            except Exception:
                pass
            self._attributes_cm = None
        if self._root_cm is not None:
            try:
                self._root_cm.__exit__(None, None, None)
            except Exception:
                pass
            self._root_cm = None
        self.callbacks = []
        self.enabled = False

    def __exit__(self, exc_type, exc, traceback) -> bool | None:
        if exc is not None:
            self.fail(exc)
        self._close_safely()
        return None


def chatTrace(ctx: LogContext, message: str, *, model: str | None = None) -> TraceScope:
    return TraceScope(ctx, message, model=model)


def shutdown() -> None:
    """服务停止时尽力刷出 SDK exporter 队列；失败不影响关闭流程。"""
    if isEnabled():
        try:
            get_client().shutdown()
        except Exception:
            pass
