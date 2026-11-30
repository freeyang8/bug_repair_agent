"""压缩机制的测试替身：不联网、不花钱。"""
import threading
from typing import Any

from fakes import FakeChatModel, build_app
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from compaction import access

SUMMARY_OK = "<analysis>think</analysis>\n<summary>\n1.Primary Request and Intent\n用户叫小明\n</summary>"
SUMMARY_NO_BLOCK = "I am sorry, I cannot summarize."
SUMMARY_EMPTY = "<summary>\n   \n</summary>"


class RecordingLLM:
    """假摘要模型：按顺序返回预设响应或抛预设异常。"""

    def __init__(self, outcomes=None):
        self.outcomes = list(outcomes or [])
        self.calls = []
        self._lock = threading.Lock()

    def invoke(self, messages, **kwargs):
        with self._lock:
            self.calls.append({"messages": list(messages), "kwargs": kwargs})
            outcome = self.outcomes.pop(0) if self.outcomes else SUMMARY_OK
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome if isinstance(outcome, AIMessage) else AIMessage(content=str(outcome))


def big_tool_result(size_chars: int) -> str:
    return "x" * size_chars


def make_conversation() -> list:
    """human, ai(tool_call), tool, ai, human, ai —— 够压缩也够微压缩。"""
    return [
        HumanMessage(content="第一问"),
        AIMessage(content="", tool_calls=[{"id": "call_1", "name": "tool1", "args": {"query": "a"}}]),
        ToolMessage(content="结果一" + "y" * 200, tool_call_id="call_1", name="tool1"),
        AIMessage(content="第一答"),
        HumanMessage(content="第二问"),
        AIMessage(content="第二答"),
    ]


def install(tmp_path, *, summary_llm=None, model_mode="done", counter=None):
    """装一套内存访问器 + 假图，返回 (app, recording_llm, persisted)。"""
    persisted: dict[str, list] = {}
    app = build_app(FakeChatModel(mode=model_mode))

    def config_for(session_id):
        return {"configurable": {"thread_id": session_id}}

    def persist(session_id, messages):
        persisted[session_id] = list(messages)

    llm = summary_llm or RecordingLLM()
    access.configureCompaction(agent=app, config_for=config_for, llm=llm, persist=persist,
                               model="deepseek-chat", counter=counter)
    return app, llm, persisted


def seed(app, session_id: str, messages: list) -> None:
    """直接把一组消息灌进 state（不经模型）。"""
    cfg = {"configurable": {"thread_id": session_id}}
    app.update_state(cfg, {"messages": messages}, as_node="tools")
