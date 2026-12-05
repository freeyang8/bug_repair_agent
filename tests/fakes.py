"""测试替身：不联网、不读 .env、不调用真实模型的假 ChatModel 与同构测试图。"""
from typing import Annotated, TypedDict

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, StateGraph, add_messages
from langgraph.prebuilt import ToolNode, tools_condition
from pydantic import Field


class FakeChatModel(BaseChatModel):
    """mode:
    done             每次直接回复 done（不调工具）
    tools_then_done  第 1 次调 tool_ok，之后回复 done（正常路径）
    tools_with_bad   第 1 次同时调 tool_ok 和 tool_bad（工具失败路径）
    tools_forever    每次只调 tool_ok（触发 GraphRecursionError）
    raise_on_1st / raise_on_2nd  第 1 / 第 2 次调用抛 RuntimeError
    """

    mode: str = "tools_then_done"
    calls: int = 0
    seen: list = Field(default_factory=list)  # 每次调用实际收到的消息（含 system）

    def bind_tools(self, tools, **kwargs):
        return self

    @property
    def _llm_type(self) -> str:
        return "fake"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.calls += 1
        self.seen.append(list(messages))
        if self.mode == "raise_on_1st" or (self.mode == "raise_on_2nd" and self.calls >= 2):
            raise RuntimeError("simulated provider failure")
        if self.mode == "done" or (
            self.mode in ("tools_then_done", "tools_with_bad") and self.calls >= 2
        ):
            msg = AIMessage(
                content="done",
                response_metadata={"model_name": "fake", "finish_reason": "stop"},
                usage_metadata={"input_tokens": 15, "output_tokens": 3, "total_tokens": 18},
            )
        else:
            n = self.calls
            calls = [{"id": f"call_ok_{n}", "name": "tool_ok", "args": {"query": "a"}}]
            if self.mode == "tools_with_bad":
                calls.append({"id": f"call_bad_{n}", "name": "tool_bad", "args": {"query": "b"}})
            msg = AIMessage(
                content="",
                tool_calls=calls,
                response_metadata={"model_name": "fake", "finish_reason": "tool_calls"},
                usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            )
        return ChatResult(generations=[ChatGeneration(message=msg)])


@tool
def tool_ok(query: str) -> str:
    """正常返回的工具"""
    return f"ok:{query}"

@tool
def tool_bad(query: str) -> str:
    """总是抛异常的工具"""
    raise ValueError(f"boom on {query}")


TOOLS = [tool_ok, tool_bad]


class ScriptedChatModel(BaseChatModel):
    """按 script 顺序逐次输出；脚本用完后重复最后一条。

    script 里放 Exception 实例表示"这次调用抛异常"，用来验证失败路径。
    bound 记录 bind_tools 收到的工具名，用来断言子代理的工具 allowlist。
    """

    script: list = Field(default_factory=list)
    calls: int = 0
    seen: list = Field(default_factory=list)
    bound: list = Field(default_factory=list)
    # 每次 bind_tools 的工具名快照：嵌套子代理共用同一个模型实例时，用它分辨各层工具表
    bound_history: list = Field(default_factory=list)

    def bind_tools(self, tools, **kwargs):
        self.bound = [tool.name for tool in tools]
        self.bound_history.append(list(self.bound))
        return self

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen.append(list(messages))
        if not self.script:
            raise RuntimeError("ScriptedChatModel has an empty script")
        index = min(self.calls, len(self.script) - 1)
        self.calls += 1
        message = self.script[index]
        if isinstance(message, Exception):
            raise message
        return ChatResult(generations=[ChatGeneration(message=message)])


def build_app(model: FakeChatModel, tools=None):
    """与 agent_loop.py 同构的最小 ReAct 图（thought -> tools -> thought）。"""
    toolset = list(tools) if tools is not None else TOOLS

    def thought_node(state, config):
        resp = model.bind_tools(toolset).invoke(
            [SystemMessage(content="sys")] + state["messages"], config
        )
        return {"messages": [resp]}

    class AgentState(TypedDict):
        messages: Annotated[list[AnyMessage], add_messages]

    b = StateGraph(AgentState)
    b.add_node("thought", thought_node)
    b.add_node("tools", ToolNode(toolset))
    b.set_entry_point("thought")
    b.add_conditional_edges("thought", tools_condition, {"tools": "tools", END: END})
    b.add_edge("tools", "thought")
    return b.compile(checkpointer=InMemorySaver())
