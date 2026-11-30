from typing import TypedDict, Annotated

from langgraph.graph import StateGraph, END
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode, tools_condition
from langchain_core.messages import AnyMessage, SystemMessage
from langchain_core.tools import tool
from langchain.chat_models import init_chat_model
from langgraph.checkpoint.memory import InMemorySaver
from dotenv import load_dotenv
load_dotenv(override= True)

# ========== 1. 状态定义 ==========
class AgentState(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]

# ========== 2. LLM 实例 ==========
# 需要安装：pip install langchain-deepseek
# 需要环境变量：DEEPSEEK_API_KEY
llm = init_chat_model("deepseek:deepseek-chat", temperature=0)

# ========== 3. 工具定义 ==========
@tool
def tool1(query: str) -> str:
    """示例工具1：根据输入返回处理结果。"""
    return f"tool1 处理结果：{query}"

@tool
def tool2(query: str) -> str:
    """示例工具2：根据输入返回处理结果。"""
    return f"tool2 处理结果：{query}"

TOOLS = [tool1, tool2]

# ========== 4. 思考节点 ==========
SYSTEM_PROMPT = "你是一个智能助手，会思考、调用工具、可观察工具返回结果并对任务进行调整。"

def thought_node(state: AgentState) -> dict:
    messages = [SystemMessage(content=SYSTEM_PROMPT)] + state["messages"]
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
    result = app.invoke({"messages": [("user", "你好，帮我看看 tool1 能做什么")]}, config)
    for m in result["messages"]:
        print(f"[{m.type}] {m.content}")