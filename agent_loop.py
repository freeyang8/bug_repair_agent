from pathlib import Path

from langchain.chat_models import init_chat_model
from dotenv import load_dotenv

# .env 可能不存在（CI）、也可能对当前身份不可读（沙箱以 srt-sandbox 身份跑测试时）。
# 读不到不该让 import 崩掉：环境变量本来就允许由进程注入。
try:
    load_dotenv(override=True)
except Exception:  # noqa: BLE001 - 拿不到 .env 时继续用进程环境
    pass

from agent_graph import (  # noqa: F401 - 图节点与状态从这里重导出，保持既有导出面
    DEFAULT_MAX_TURNS,
    END,
    STOP_HOOK_BLOCK_CAP,
    AgentState,
    budget_node as _graph_budget_node,
    route_after_stop,
    route_after_thought as _graph_route_after_thought,
    stop_node as _graph_stop_node,
)
from agent_graph import build_agent_graph
from subagent_runtime import SubagentRunner, setRunnerProvider
from tool_runtime import build_default_runtime

# ========== 1. 常量 ==========
TASK_WRITE_TOOLS = {"TaskCreate", "TaskUpdate"}
TASK_REMINDER_EVERY = 10

# ========== 2. LLM 实例 ==========
# 需要安装：pip install langchain-deepseek
# 需要环境变量：DEEPSEEK_API_KEY
llm = init_chat_model("deepseek:deepseek-flash", temperature=0)

# ========== 3. 工具：统一由 Tool Runtime 注册与调度 ==========
# 模型看到的是 LangChain 适配器，每次调用都会经过 ToolDispatcher
# （解析 → Schema 校验 → 输入校验 → 权限 → Hook → 执行 → 结果映射 → Transcript）。
TOOL_RUNTIME = build_default_runtime(cwd=Path(__file__).resolve().parent)
TOOLS = TOOL_RUNTIME.tools

# 子代理执行器：Task 工具在装配完成后才能拿到 dispatcher，所以用 provider 后置注入。
# 子代理复用同一个模型实例（测试里注入 mock 即可）。
SUBAGENT_RUNNER = SubagentRunner(model=llm, dispatcher=TOOL_RUNTIME.dispatcher)
setRunnerProvider(SUBAGENT_RUNNER)

# ========== 4. 系统提示 ==========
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
_subagent_notification_provider = None
_cancel_provider = None


def setWorkspacePromptProvider(provider) -> None:
    """注册"当前会话的工作空间说明"提供者（由 server 装配）。"""
    global _workspace_prompt_provider
    _workspace_prompt_provider = provider


def setShellNotificationProvider(provider) -> None:
    """注册"自上次取走以来完成的后台任务"提供者；取走即清空。"""
    global _shell_notification_provider
    _shell_notification_provider = provider


def setSubagentNotificationProvider(provider) -> None:
    """注册"自上次取走以来完成的后台子代理"提供者；取走即清空。"""
    global _subagent_notification_provider
    _subagent_notification_provider = provider


def setCancelProvider(provider) -> None:
    """注册"当前轮是否已被要求停止"的提供者（由 server 装配）。"""
    global _cancel_provider
    _cancel_provider = provider


def _cancelRequested() -> bool:
    provider = _cancel_provider
    if provider is None:
        return False
    try:
        return bool(provider())
    except Exception:  # noqa: BLE001 - 取消检查失败不能影响对话
        return False


def _drainNotifications(provider) -> list[dict]:
    if provider is None:
        return []
    try:
        return list(provider() or [])
    except Exception:  # noqa: BLE001 - 通知失败不能影响对话
        return []


def _notificationBlock() -> str:
    shell_notes = _drainNotifications(_shell_notification_provider)
    subagent_notes = _drainNotifications(_subagent_notification_provider)
    if not shell_notes and not subagent_notes:
        return ""
    lines = ["## 后台任务已完成"]
    for note in shell_notes:
        lines.append(
            f"- {note.get('task_id')} `{note.get('command', '')[:80]}` "
            f"exit={note.get('exit_code')} {note.get('duration_ms', 0)}ms"
        )
    for note in subagent_notes:
        lines.append(
            f"- {note.get('task_id')} subagent={note.get('subagent_type')} "
            f"status={note.get('status')} turns={note.get('turns', 0)}"
        )
    lines.append("用 TaskOutput 读取输出或子代理报告。")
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


# ========== 5. 图节点（薄包装：把本模块的运行期状态注入共用实现） ==========


def route_after_thought(state: AgentState):
    return _graph_route_after_thought(state, DEFAULT_MAX_TURNS)


def budget_node(state: AgentState) -> dict:
    return _graph_budget_node(state, DEFAULT_MAX_TURNS)


def _runtime_cwd():
    try:
        return str(TOOL_RUNTIME.context_for_call().cwd)
    except Exception:  # noqa: BLE001 - 取不到 cwd 不能影响 Stop hook
        return None


def stop_node(state: AgentState, config) -> dict:
    return _graph_stop_node(
        state,
        config,
        hooks=TOOL_RUNTIME.hooks,
        cwd_provider=_runtime_cwd,
        block_cap=STOP_HOOK_BLOCK_CAP,
    )


# ========== 6. 组装图 ==========
app = build_agent_graph(
    lambda: llm,
    TOOLS,
    buildSystemPrompt,
    hooks_provider=lambda: TOOL_RUNTIME.hooks,
    cwd_provider=_runtime_cwd,
    default_max_turns=DEFAULT_MAX_TURNS,
    block_cap=STOP_HOOK_BLOCK_CAP,
    cancel_provider=_cancelRequested,
)

# ========== 7. 运行测试 ==========
if __name__ == "__main__":
    print(app.get_graph().draw_mermaid())
    config = {"configurable": {"thread_id": "local-test"}}
    result = app.invoke({"messages": [("user", "用 Read 看一下 实现步骤.log 的内容")]}, config)
    for m in result["messages"]:
        print(f"[{m.type}] {m.content}")
