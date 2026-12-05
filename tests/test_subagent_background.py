"""后台子代理：run_in_background 立即返回 task_id，TaskOutput 读报告，TaskStop 终止。"""
from __future__ import annotations

import threading
import time
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from agent_graph import build_agent_graph
from fakes import ScriptedChatModel
from subagent_runtime import (
    SubagentRunner,
    getSubagentTaskRegistry,
    setRunnerProvider,
)
from tool_runtime import build_default_runtime
from tool_runtime.types import ToolUse


def _tool_call(call_id, name, args):
    return AIMessage(content="", tool_calls=[{"id": call_id, "name": name, "args": args}])


class GatedChatModel(BaseChatModel):
    """第一次生成时卡住，release 后才返回；用来验证后台不阻塞父级与协作式取消。"""

    entered: Any = None
    release: Any = None
    tool_call: bool = False

    def bind_tools(self, tools, **kwargs):
        return self

    @property
    def _llm_type(self) -> str:
        return "gated"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.entered.set()
        self.release.wait(timeout=10)
        if self.tool_call:
            message = _tool_call("gated_read", "Read", {"file_path": "note.txt"})
        else:
            message = AIMessage(content="GATED REPORT")
        return ChatResult(generations=[ChatGeneration(message=message)])


def _gated(*, tool_call: bool = False) -> GatedChatModel:
    return GatedChatModel(
        entered=threading.Event(),
        release=threading.Event(),
        tool_call=tool_call,
    )


def _runtime(tmp_path, session_id="bg"):
    return build_default_runtime(cwd=tmp_path, session_id=session_id)


def _dispatch(runtime, name, payload, context=None):
    return runtime.dispatcher.execute(
        ToolUse(id=f"call_{name.lower()}", name=name, input=payload),
        context or runtime.base_context,
    )


def _wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_background_task_returns_task_id_and_completes(tmp_path):
    runtime = _runtime(tmp_path, "bg-return")
    child = ScriptedChatModel(script=[AIMessage(content="BACKGROUND REPORT")])
    setRunnerProvider(SubagentRunner(model=child, dispatcher=runtime.dispatcher))

    result = _dispatch(
        runtime,
        "Task",
        {
            "subagent_type": "explore",
            "prompt": "后台读一下代码",
            "run_in_background": True,
        },
    )

    assert not result.is_error
    assert result.data["backgrounded"] is True
    assert result.data["status"] == "running"
    task_id = result.data["task_id"]
    assert task_id.startswith("sub-")

    registry = getSubagentTaskRegistry()
    task = registry.get(task_id)
    assert task is not None and task.session_id == "bg-return"
    assert _wait_until(lambda: task.status != "running")
    assert task.status == "completed"
    assert task.report == "BACKGROUND REPORT"
    assert task.subagent_session_id.startswith("bg-return--sub-")


def test_background_dispatch_does_not_block_parent(tmp_path):
    (tmp_path / "note.txt").write_text("hello\n", encoding="utf-8")
    runtime = _runtime(tmp_path, "bg-parent")
    child = _gated()
    setRunnerProvider(SubagentRunner(model=child, dispatcher=runtime.dispatcher))

    parent_model = ScriptedChatModel(
        script=[
            _tool_call(
                "call_task",
                "Task",
                {
                    "subagent_type": "general-purpose",
                    "prompt": "后台做点事",
                    "run_in_background": True,
                },
            ),
            AIMessage(content="父级没有等待"),
        ]
    )
    graph = build_agent_graph(
        lambda: parent_model,
        runtime.tools,
        lambda messages=None: "你是主代理",
        cwd_provider=lambda: str(runtime.base_context.cwd),
    )
    result = graph.invoke(
        {"messages": [("user", "开始")]},
        {"configurable": {"thread_id": "bg-parent"}, "recursion_limit": 25},
    )

    try:
        assert result["messages"][-1].content == "父级没有等待"
        task = getSubagentTaskRegistry().running("bg-parent")[0]
        assert task.status == "running"
    finally:
        child.release.set()

    assert _wait_until(lambda: task.status == "completed")
    assert task.report == "GATED REPORT"
