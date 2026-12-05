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

import agent_logging
import agent_loop
import server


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


def test_task_output_reads_background_report(tmp_path):
    runtime = _runtime(tmp_path, "bg-output")
    child = ScriptedChatModel(script=[AIMessage(content="REPORT: 后台任务完成")])
    setRunnerProvider(SubagentRunner(model=child, dispatcher=runtime.dispatcher))

    started = _dispatch(
        runtime,
        "Task",
        {"subagent_type": "explore", "prompt": "后台跑", "run_in_background": True},
    )
    task_id = started.data["task_id"]
    registry = getSubagentTaskRegistry()
    assert _wait_until(lambda: not registry.get(task_id).running)

    output = _dispatch(runtime, "TaskOutput", {"task_id": task_id})
    assert not output.is_error
    assert output.data["kind"] == "subagent"
    assert output.data["status"] == "completed"
    assert output.data["subagent_type"] == "explore"
    assert "REPORT: 后台任务完成" in output.data["text"]


def test_task_output_shows_running_state(tmp_path):
    runtime = _runtime(tmp_path, "bg-running")
    child = _gated()
    setRunnerProvider(SubagentRunner(model=child, dispatcher=runtime.dispatcher))

    started = _dispatch(
        runtime,
        "Task",
        {"subagent_type": "explore", "prompt": "慢任务", "run_in_background": True},
    )
    task_id = started.data["task_id"]
    try:
        assert child.entered.wait(5)
        output = _dispatch(runtime, "TaskOutput", {"task_id": task_id})
        assert not output.is_error
        assert output.data["status"] == "running"
        assert "still running" in output.data["text"]
    finally:
        child.release.set()
    assert _wait_until(lambda: getSubagentTaskRegistry().get(task_id).status == "completed")


def test_task_stop_cancels_background_subagent(tmp_path):
    (tmp_path / "note.txt").write_text("hello\n", encoding="utf-8")
    runtime = _runtime(tmp_path, "bg-stop")
    child = _gated(tool_call=True)
    setRunnerProvider(SubagentRunner(model=child, dispatcher=runtime.dispatcher))

    started = _dispatch(
        runtime,
        "Task",
        {"subagent_type": "general-purpose", "prompt": "停不下来的任务", "run_in_background": True},
    )
    task_id = started.data["task_id"]
    assert child.entered.wait(5)

    stopped = _dispatch(runtime, "TaskStop", {"task_id": task_id})
    assert not stopped.is_error
    assert stopped.data["kind"] == "subagent"
    assert stopped.data["status"] == "stopping"

    child.release.set()
    registry = getSubagentTaskRegistry()
    assert _wait_until(lambda: registry.get(task_id).status == "killed")

    output = _dispatch(runtime, "TaskOutput", {"task_id": task_id})
    assert not output.is_error
    assert output.data["status"] == "killed"
    assert "cancelled" in output.data["text"]

    again = _dispatch(runtime, "TaskStop", {"task_id": task_id})
    assert not again.is_error
    assert again.data["already_finished"] is True
    assert again.data["status"] == "killed"


def test_task_output_and_stop_enforce_session_ownership(tmp_path):
    runtime = _runtime(tmp_path, "bg-owner")
    child = ScriptedChatModel(script=[AIMessage(content="owner report")])
    setRunnerProvider(SubagentRunner(model=child, dispatcher=runtime.dispatcher))

    started = _dispatch(
        runtime,
        "Task",
        {"subagent_type": "explore", "prompt": "归属校验", "run_in_background": True},
    )
    task_id = started.data["task_id"]
    registry = getSubagentTaskRegistry()
    assert _wait_until(lambda: not registry.get(task_id).running)

    intruder = runtime.base_context.replace(session_id="someone-else")
    output = _dispatch(runtime, "TaskOutput", {"task_id": task_id}, context=intruder)
    assert output.is_error
    assert output.error_code == "task_not_owner"

    stopped = _dispatch(runtime, "TaskStop", {"task_id": task_id}, context=intruder)
    assert stopped.is_error
    assert stopped.error_code == "task_not_owner"

    missing = _dispatch(runtime, "TaskOutput", {"task_id": "sub-nope"})
    assert missing.is_error
    assert missing.error_code == "task_not_found"


def test_background_completion_notification_appears_in_prompt(tmp_path):
    runtime = _runtime(tmp_path, "bg-notify")
    child = ScriptedChatModel(script=[AIMessage(content="通知报告")])
    setRunnerProvider(SubagentRunner(model=child, dispatcher=runtime.dispatcher))

    started = _dispatch(
        runtime,
        "Task",
        {
            "subagent_type": "explore",
            "prompt": "完成后通知",
            "description": "notify me",
            "run_in_background": True,
        },
    )
    task_id = started.data["task_id"]
    registry = getSubagentTaskRegistry()
    assert _wait_until(lambda: not registry.get(task_id).running)

    agent_loop.setShellNotificationProvider(None)
    agent_loop.setSubagentNotificationProvider(lambda: registry.notifications("bg-notify"))
    try:
        first = agent_loop.buildSystemPrompt()
        second = agent_loop.buildSystemPrompt()
    finally:
        agent_loop.setSubagentNotificationProvider(None)

    assert "后台任务已完成" in first
    assert task_id in first
    assert "subagent=explore" in first
    assert "后台任务已完成" not in second  # 取走即清空


def test_server_drains_subagent_notifications(tmp_path):
    runtime = _runtime(tmp_path, "bg-server")
    child = ScriptedChatModel(script=[AIMessage(content="server 通知")])
    setRunnerProvider(SubagentRunner(model=child, dispatcher=runtime.dispatcher))

    started = _dispatch(
        runtime,
        "Task",
        {"subagent_type": "explore", "prompt": "server 通知", "run_in_background": True},
    )
    task_id = started.data["task_id"]
    registry = getSubagentTaskRegistry()
    assert _wait_until(lambda: not registry.get(task_id).running)

    with agent_logging.turnScope(agent_logging.LogContext(session_id="bg-server")):
        notes = server._subagent_notifications()
        again = server._subagent_notifications()

    assert [note["task_id"] for note in notes] == [task_id]
    assert notes[0]["status"] == "completed"
    assert again == []
