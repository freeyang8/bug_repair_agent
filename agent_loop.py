from pathlib import Path
from typing import TypedDict, Annotated

from langgraph.graph import StateGraph, END
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode, tools_condition
from langchain_core.messages import AnyMessage, SystemMessage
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
class AgentState(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]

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
SYSTEM_PROMPT = "你是一个智能助手，会思考、调用工具、可观察工具返回结果并对任务进行调整。"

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


def buildSystemPrompt() -> str:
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
    return "\n\n".join(parts)


def thought_node(state: AgentState) -> dict:
    messages = [SystemMessage(content=buildSystemPrompt())] + state["messages"]
    response = llm.bind_tools(TOOLS).invoke(messages)
    return {"messages": [response]}

# ========== 5. 工具节点 ==========
tool_node = ToolNode(TOOLS)

# ========== 6. 组装图 ==========
builder = StateGraph(AgentState)
builder.add_node("thought", thought_node)
builder.add_node("tools", tool_node)
builder.set_entry_point("thought")

builder.add_conditional_edges(
    "thought",
    tools_condition,                 # 有 tool_calls → "tools"；否则 → END
    {"tools": "tools", END: END},
)
builder.add_edge("tools", "thought")  # 工具执行完回到思考，形成循环

app = builder.compile(checkpointer=InMemorySaver())

# ========== 7. 运行测试 ==========
if __name__ == "__main__":
    print(app.get_graph().draw_mermaid())
    config = {"configurable": {"thread_id": "local-test"}}
    result = app.invoke({"messages": [("user", "用 Read 看一下 实现步骤.log 的内容")]}, config)
    for m in result["messages"]:
        print(f"[{m.type}] {m.content}")
