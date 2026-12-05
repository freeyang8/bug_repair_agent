import os
from pathlib import Path
from typing import TypedDict, Annotated

from langgraph.graph import StateGraph, END
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from langchain_core.messages import AIMessage, AnyMessage, SystemMessage, ToolMessage
from langchain.chat_models import init_chat_model
from langgraph.checkpoint.memory import InMemorySaver
from dotenv import load_dotenv

# .env 可能不存在（CI）、也可能对当前身份不可读（沙箱以 srt-sandbox 身份跑测试时）。
# 读不到不该让 import 崩掉：环境变量本来就允许由进程注入。
try:
    load_dotenv(override=True)
except Exception:  # noqa: BLE001 - 拿不到 .env 时继续用进程环境
    pass

from tool_runtime import build_default_runtime

# ========== 1. 状态定义 ==========
class AgentState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    turns: int
    max_turns: int
    stop_hook_active: bool
    stop_hook_blocks: int
    stop_hook_blocked: bool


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
TASK_WRITE_TOOLS = {"TaskCreate", "TaskUpdate"}
TASK_REMINDER_EVERY = 10


def _effective_max_turns(state: dict) -> int:
    raw = state.get("max_turns")
    if raw is None:
        return DEFAULT_MAX_TURNS
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_MAX_TURNS


def _has_tool_calls(state: dict) -> bool:
    messages = state.get("messages") or []
    if not messages:
        return False
    return bool(getattr(messages[-1], "tool_calls", None))

# ========== 2. LLM 实例 ==========
# 需要安装：pip install langchain-deepseek
# 需要环境变量：DEEPSEEK_API_KEY
llm = init_chat_model("deepseek:deepseek-flash", temperature=0)

# ========== 3. 工具：统一由 Tool Runtime 注册与调度 ==========
# 注册表里只有 Read / Write / Edit 三个内置文件工具；
# 模型看到的是 LangChain 适配器，每次调用都会经过 ToolDispatcher
# （解析 → Schema 校验 → 输入校验 → 权限 → Hook → 执行 → 结果映射 → Transcript）。
TOOL_RUNTIME = build_default_runtime(cwd=Path(__file__).resolve().parent)
TOOLS = TOOL_RUNTIME.tools

# ========== 4. 思考节点 ==========
SYSTEM_PROMPT = (
    "你是一个智能助手，会思考、调用工具、可观察工具返回结果并对任务进行调整。\n\n"
    "## 任务板\n"
    "多步骤任务先用 TaskCreate 建任务；开始和完成时用 TaskUpdate 更新状态。"
    "任务支持 subject、description、blockedBy、owner；TaskList/TaskGet 可回读。"
)
TASK_REMINDER = (
    "## 任务板提醒\n"
    "你已经连续 10 个 turn 没有更新任务板。请用 TaskCreate/TaskUpdate "
    "记录当前进度、下一步和阻塞项。"
)

# Workspace 段落每次模型调用现取：不写进消息历史，压缩也压不掉，模型无法自行扩大范围
_workspace_prompt_provider = None
_shell_notification_provider = None


def setWorkspacePromptProvider(provider) -> None:
    """注册"当前会话的工作空间说明"提供者（由 server 装配）。"""
    global _workspace_prompt_provider
    _workspace_prompt_provider = provider


def setShellNotificationProvider(provider) -> None:
    """注册"自上次取走以来完成的后台任务"提供者；取走即清空。"""
    global _shell_notification_provider
    _shell_notification_provider = provider


def _notificationBlock() -> str:
    if _shell_notification_provider is None:
        return ""
    try:
        notes = list(_shell_notification_provider() or [])
    except Exception:  # noqa: BLE001 - 通知失败不能影响对话
        return ""
    if not notes:
        return ""
    lines = ["## 后台任务已完成"]
    for note in notes:
        lines.append(
            f"- {note.get('task_id')} `{note.get('command', '')[:80]}` "
            f"exit={note.get('exit_code')} {note.get('duration_ms', 0)}ms"
        )
    lines.append("用 TaskOutput 读取输出。")
    return "\n".join(lines)


def _taskReminder(messages) -> str:
    last_task_index = -1
    for index, message in enumerate(messages or []):
        for call in getattr(message, "tool_calls", None) or []:
            if call.get("name") in TASK_WRITE_TOOLS:
                last_task_index = index
    turns_since = sum(
        1
        for message in list(messages or [])[last_task_index + 1 :]
        if getattr(message, "type", None) == "ai"
    )
    if turns_since > 0 and turns_since % TASK_REMINDER_EVERY == 0:
        return TASK_REMINDER
    return ""


def buildSystemPrompt(messages=None) -> str:
    parts = [SYSTEM_PROMPT]
    if _workspace_prompt_provider is not None:
        try:
            block = str(_workspace_prompt_provider() or "").strip()
        except Exception:  # noqa: BLE001 - 取不到工作空间信息不能影响对话
            block = ""
        if block:
            parts.append(block)
    notes = _notificationBlock()
    if notes:
        parts.append(notes)
    reminder = _taskReminder(messages)
    if reminder:
        parts.append(reminder)
    return "\n\n".join(parts)


def thought_node(state: AgentState) -> dict:
    messages = [SystemMessage(content=buildSystemPrompt(state.get("messages", [])))] + state["messages"]
    response = llm.bind_tools(TOOLS).invoke(messages)
    return {"messages": [response], "turns": int(state.get("turns", 0)) + 1}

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


def route_after_thought(state: AgentState):
    has_tools = _has_tool_calls(state)
    max_turns = _effective_max_turns(state)
    turns = int(state.get("turns", 0))
    if has_tools and max_turns > 0 and turns >= max_turns:
        return "budget"
    return "tools" if has_tools else "stop"


def budget_node(state: AgentState) -> dict:
    max_turns = _effective_max_turns(state)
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
    return {"messages": [*results, notice]}


def stop_node(state: AgentState, config) -> dict:
    configurable = (config or {}).get("configurable") or {}
    session_id = str(configurable.get("thread_id") or "default")
    try:
        cwd = str(TOOL_RUNTIME.context_for_call().cwd)
    except Exception:  # noqa: BLE001 - 取不到 cwd 不能影响 Stop hook
        cwd = None
    blocks = int(state.get("stop_hook_blocks", 0))
    active = bool(state.get("stop_hook_active", False))
    outcome = TOOL_RUNTIME.hooks.run_stop(
        {
            "session_id": session_id,
            "cwd": cwd,
            "transcript": _transcript(state.get("messages", [])),
            "message_count": len(state.get("messages", [])),
            "stop_hook_active": active,
            "stop_hook_blocks": blocks,
        }
    )
    if outcome.blocked and blocks < STOP_HOOK_BLOCK_CAP:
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
    return "thought" if state.get("stop_hook_blocked") else END


# ========== 5. 工具节点 ==========
tool_node = ToolNode(TOOLS)

# ========== 6. 组装图 ==========
builder = StateGraph(AgentState)
builder.add_node("thought", thought_node)
builder.add_node("tools", tool_node)
builder.add_node("stop", stop_node)
builder.add_node("budget", budget_node)
builder.set_entry_point("thought")

builder.add_conditional_edges(
    "thought",
    route_after_thought,
    {"tools": "tools", "stop": "stop", "budget": "budget"},
)
builder.add_conditional_edges("stop", route_after_stop, {"thought": "thought", END: END})
builder.add_edge("budget", END)
builder.add_edge("tools", "thought")  # 工具执行完回到思考，形成循环

app = builder.compile(checkpointer=InMemorySaver())

# ========== 7. 运行测试 ==========
if __name__ == "__main__":
    print(app.get_graph().draw_mermaid())
    config = {"configurable": {"thread_id": "local-test"}}
    result = app.invoke({"messages": [("user", "用 Read 看一下 实现步骤.log 的内容")]}, config)
    for m in result["messages"]:
        print(f"[{m.type}] {m.content}")
