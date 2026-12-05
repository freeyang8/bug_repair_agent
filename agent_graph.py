"""Agent 图工厂：主图与子代理子图共用同一套 ReAct 循环。

抽出来的两个理由：
  1. 子代理必须和主图共享完全相同的 maxTurns / budget / Stop hook / 路由语义，
     两份实现迟早会漂移；
  2. 放在独立模块可以切断
     `subagent_runtime -> agent_loop -> tool_runtime.builtin -> subagent_runtime`
     的循环 import。

模型与 hook 通过 provider（零参函数）注入而不是直接传实例：图只在模块导入时编译一次，
但模型与 HookManager 允许在运行期被替换（测试注入、热替换），所以每次调用现取。
"""
from __future__ import annotations

import os
from typing import Annotated, Callable, TypedDict

from langchain_core.messages import AIMessage, AnyMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode

from session_runtime import TOOL_NOT_STARTED


# ========== 1. 状态定义 ==========
class AgentState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    turns: int
    max_turns: int
    stop_hook_active: bool
    stop_hook_blocks: int
    stop_hook_blocked: bool
    # 用户主动停止：只结束当前轮，保留已产生的内容与队列
    cancelled: bool
    # budget 触顶标记：子代理据此把 status 判成 "max_turns"，不靠猜提示词文本
    budget_exhausted: bool


def _envInt(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


DEFAULT_MAX_TURNS = _envInt("BUG_REPAIR_AGENT_MAX_TURNS", 100)
STOP_HOOK_BLOCK_CAP = _envInt("BUG_REPAIR_AGENT_STOP_HOOK_BLOCK_CAP", 3)


def _effective_max_turns(state: dict, default: int | None = None) -> int:
    fallback = DEFAULT_MAX_TURNS if default is None else int(default)
    raw = state.get("max_turns")
    if raw is None:
        return fallback
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return fallback


def _has_tool_calls(state: dict) -> bool:
    messages = state.get("messages") or []
    if not messages:
        return False
    return bool(getattr(messages[-1], "tool_calls", None))


# ========== 2. 节点实现（纯函数，主图与子图共用） ==========


def _contentText(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(block.get("text") or "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
    return str(content or "")


def _transcript(messages) -> list[dict]:
    transcript: list[dict] = []
    for message in messages or []:
        item = {
            "type": getattr(message, "type", None),
            "content": _contentText(getattr(message, "content", "")),
        }
        calls = getattr(message, "tool_calls", None) or []
        if calls:
            item["tool_calls"] = [
                {
                    "id": call.get("id"),
                    "name": call.get("name"),
                    "args": dict(call.get("args") or {}),
                }
                for call in calls
            ]
        if getattr(message, "tool_call_id", None):
            item["tool_call_id"] = message.tool_call_id
        transcript.append(item)
    return transcript


def route_after_thought(state: AgentState, default_max_turns: int | None = None):
    if state.get("cancelled"):
        # 已请求停止：还有未收尾的工具调用就先合成结果，再结束
        return "tools" if _has_tool_calls(state) else "stop"
    has_tools = _has_tool_calls(state)
    max_turns = _effective_max_turns(state, default_max_turns)
    turns = int(state.get("turns", 0))
    if has_tools and max_turns > 0 and turns >= max_turns:
        return "budget"
    return "tools" if has_tools else "stop"


def budget_node(state: AgentState, default_max_turns: int | None = None) -> dict:
    max_turns = _effective_max_turns(state, default_max_turns)
    last = state["messages"][-1]
    calls = list(getattr(last, "tool_calls", None) or [])
    results = [
        ToolMessage(
            content=f"Tool call {call.get('name')} was not executed: maxTurns={max_turns} reached.",
            tool_call_id=call.get("id") or "",
        )
        for call in calls
    ]
    notice = AIMessage(
        content=f"已达到 maxTurns={max_turns} 上限，停止继续调用工具。"
    )
    return {"messages": [*results, notice], "budget_exhausted": True}


def _closePendingToolCalls(state: AgentState) -> dict:
    """中断在工具分派前：给每个待执行的调用补一条明确的"未开始"结果。"""
    calls = list(getattr(state["messages"][-1], "tool_calls", None) or [])
    results = [
        ToolMessage(
            content=TOOL_NOT_STARTED.format(name=call.get("name") or "tool"),
            tool_call_id=call.get("id") or "",
            name=call.get("name") or None,
            status="error",
        )
        for call in calls
    ]
    return {"messages": results, "cancelled": True}


def stop_node(
    state: AgentState,
    config,
    *,
    hooks=None,
    cwd_provider: Callable[[], str | None] | None = None,
    block_cap: int | None = None,
) -> dict:
    if state.get("cancelled"):
        # 用户停止时不再执行 Stop hook：hook 的职责是决定"能不能收尾"，
        # 而中断的收尾是用户明确要求的，不能被 hook 再拉回思考。
        return {"stop_hook_active": False, "stop_hook_blocked": False}
    configurable = (config or {}).get("configurable") or {}
    session_id = str(configurable.get("thread_id") or "default")
    cwd = None
    if cwd_provider is not None:
        try:
            cwd = cwd_provider()
        except Exception:  # noqa: BLE001 - 取不到 cwd 不能影响 Stop hook
            cwd = None
    if hooks is None:
        return {"stop_hook_active": False, "stop_hook_blocked": False}
    cap = STOP_HOOK_BLOCK_CAP if block_cap is None else int(block_cap)
    blocks = int(state.get("stop_hook_blocks", 0))
    active = bool(state.get("stop_hook_active", False))
    outcome = hooks.run_stop(
        {
            "session_id": session_id,
            "cwd": cwd,
            "transcript": _transcript(state.get("messages", [])),
            "message_count": len(state.get("messages", [])),
            "stop_hook_active": active,
            "stop_hook_blocks": blocks,
        }
    )
    if outcome.blocked and blocks < cap:
        return {
            "messages": [
                SystemMessage(
                    content=f"Stop hook blocked turn end: {outcome.reason}"
                )
            ],
            "stop_hook_active": True,
            "stop_hook_blocks": blocks + 1,
            "stop_hook_blocked": True,
        }
    return {"stop_hook_active": False, "stop_hook_blocked": False}


def route_after_stop(state: AgentState):
    if state.get("cancelled"):
        return END
    return "thought" if state.get("stop_hook_blocked") else END


# ========== 3. 图组装 ==========


def build_agent_graph(
    model_provider: Callable[[], object],
    tools: list,
    system_prompt_provider: Callable[[list], str] | None = None,
    *,
    hooks_provider: Callable[[], object] | None = None,
    cwd_provider: Callable[[], str | None] | None = None,
    default_max_turns: int | None = None,
    block_cap: int | None = None,
    cancel_provider: Callable[[], bool] | None = None,
    checkpointer=None,
):
    """编译一张 ReAct 图：thought -> tools -> thought，带 maxTurns 与 Stop hook 出口。

    model_provider 每次思考现取模型；tools 在编译期固定（ToolNode 需要稳定列表）。
    cancel_provider 每个节点边界现取：返回 True 时结束当前轮，不删除已产生内容。
    """
    prompt_of = system_prompt_provider or (lambda messages=None: "")
    toolset = list(tools)
    tool_node = ToolNode(toolset)

    def _cancelled() -> bool:
        if cancel_provider is None:
            return False
        try:
            return bool(cancel_provider())
        except Exception:  # noqa: BLE001 - 取消检查失败按"未取消"处理
            return False

    def _hooks():
        if hooks_provider is None:
            return None
        try:
            return hooks_provider()
        except Exception:  # noqa: BLE001 - 取不到 hooks 时按"没有 hook"处理
            return None

    def thought_node(state: AgentState) -> dict:
        if _cancelled():
            return {"cancelled": True, "stop_hook_active": False, "stop_hook_blocked": False}
        messages = [SystemMessage(content=prompt_of(state.get("messages", [])))] + state["messages"]
        response = model_provider().bind_tools(toolset).invoke(messages)
        update = {
            "messages": [response],
            "turns": int(state.get("turns", 0)) + 1,
            # 模型调用期间点过停止：保留这次回复，但不再把工具调用发出去。
            # 同时把上一轮残留的 cancelled 清掉，新的一轮从干净状态开始。
            "cancelled": _cancelled(),
        }
        return update

    def tools_node(state: AgentState, config) -> dict:
        if _cancelled():
            return _closePendingToolCalls(state)
        result = tool_node.invoke(state, config)
        if _cancelled():
            result = {**result, "cancelled": True}
        return result

    def stop_node_bound(state: AgentState, config) -> dict:
        return stop_node(
            state,
            config,
            hooks=_hooks(),
            cwd_provider=cwd_provider,
            block_cap=block_cap,
        )

    def budget_node_bound(state: AgentState) -> dict:
        return budget_node(state, default_max_turns)

    builder = StateGraph(AgentState)
    builder.add_node("thought", thought_node)
    builder.add_node("tools", tools_node)
    builder.add_node("stop", stop_node_bound)
    builder.add_node("budget", budget_node_bound)
    builder.set_entry_point("thought")

    builder.add_conditional_edges(
        "thought",
        lambda state: route_after_thought(state, default_max_turns),
        {"tools": "tools", "stop": "stop", "budget": "budget"},
    )
    builder.add_conditional_edges("stop", route_after_stop, {"thought": "thought", END: END})
    builder.add_edge("budget", END)
    builder.add_edge("tools", "thought")  # 工具执行完回到思考，形成循环

    return builder.compile(checkpointer=checkpointer or InMemorySaver())
