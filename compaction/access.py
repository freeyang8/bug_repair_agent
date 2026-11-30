"""注入的访问器：compaction 不 import agent_loop / server / session_store。"""
import threading
from typing import Any, Callable

_lock = threading.Lock()
_access = {
    "agent": None,               # 编译后的图：需要 get_state / update_state
    "config_for": None,          # session_id -> runnable config
    "llm": None,                 # 摘要用的模型：需要 .invoke(messages, **kwargs)
    "persist": None,             # (session_id, messages) -> None，把投影落盘
    "model": None,               # 请求的模型名
    "counter": None,             # (session_id, messages) -> int，上下文总量；缺省用 estimateTokens 回退
}


def configureCompaction(*, agent=None, config_for=None, llm=None, persist=None, model=None, counter=None) -> None:
    with _lock:
        for key, value in (("agent", agent), ("config_for", config_for), ("llm", llm), ("persist", persist),
                          ("model", model), ("counter", counter)):
            if value is not None:
                _access[key] = value


def get_messages(session_id: str) -> list:
    agent = _require("agent")
    values = agent.get_state(config_for(session_id)).values
    return list(values.get("messages", []) or [])


def config_for(session_id: str) -> dict:
    return _require("config_for")(session_id)


def apply_projection(session_id: str, messages: list, *, remove_first: list | None = None) -> None:
    """两步写回（见计划 0 节实测）：先删，后加，都带 as_node="tools"。失败回滚。"""
    agent, cfg = _require("agent"), config_for(session_id)
    from langchain_core.messages import RemoveMessage

    if remove_first:
        agent.update_state(cfg, {"messages": [RemoveMessage(id=m.id) for m in remove_first]}, as_node="tools")
    try:
        agent.update_state(cfg, {"messages": messages}, as_node="tools")
    except Exception:
        if remove_first:
            agent.update_state(cfg, {"messages": remove_first}, as_node="tools")
        raise
    persist(session_id, messages)


def replace_in_place(session_id: str, messages: list) -> None:
    """同 id 原位替换（微压缩用）。"""
    _require("agent").update_state(config_for(session_id), {"messages": messages}, as_node="tools")
    persist(session_id, messages)


def persist(session_id: str, messages: list) -> None:
    fn = _access.get("persist")
    if fn is not None:
        fn(session_id, messages)


def llm() -> Any:
    return _require("llm")


def model() -> str | None:
    return _access.get("model")


def countContext(session_id: str, messages: list) -> int:
    fn = _access.get("counter")
    if fn is not None:
        return int(fn(session_id, messages))
    try:
        import token_management as tm

        return int(tm.buildContextUsage(tm.collectContextData(session_id, messages))["total_tokens"] or 0)
    except Exception:
        from .config import estimateTokens

        return estimateTokens(messages)


def _require(key: str):
    value = _access.get(key)
    if value is None:
        raise RuntimeError(f"compaction not configured: missing {key!r} (call configureCompaction)")
    return value


def _resetAccessForTests() -> None:
    with _lock:
        for key in _access:
            _access[key] = None
