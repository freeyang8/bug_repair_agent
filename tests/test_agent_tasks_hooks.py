"""任务板、TaskCompleted / Stop Hook、maxTurns 与 diff guard 的离线单测。"""
from __future__ import annotations

import subprocess

from langchain_core.messages import AIMessage, SystemMessage, ToolMessage

import agent_loop
from tool_runtime import build_default_runtime
from tool_runtime.diff_guard import make_diff_guard
from tool_runtime.hooks import HookManager
from tool_runtime.types import ToolContext, ToolResult, ToolUse


def _runtime(tmp_path):
    return build_default_runtime(cwd=tmp_path, session_id="task-test")


def _call(runtime, name, payload):
    definition = runtime.registry.resolve(name)
    context = runtime.context_for_call()
    return definition.create(context).call(payload, context)


def _create_task(runtime, subject="task", **extra):
    payload = {"subject": subject, **extra}
    result = _call(runtime, "TaskCreate", payload)
    assert not result.is_error, result.message
    return result.data["task"]


def test_task_board_crud_and_dependency(tmp_path):
    runtime = _runtime(tmp_path)
    first = _create_task(runtime, "first")
    second = _create_task(runtime, "second", blockedBy=[first["id"]])

    blocked = _call(runtime, "TaskUpdate", {"taskId": second["id"], "status": "in_progress"})
    assert blocked.is_error
    assert blocked.error_code == "task_dependency_blocked"

    done = _call(runtime, "TaskUpdate", {"taskId": first["id"], "status": "completed"})
    assert not done.is_error
    started = _call(runtime, "TaskUpdate", {"taskId": second["id"], "status": "in_progress"})
    assert not started.is_error
    assert started.data["task"]["status"] == "in_progress"

    listed = _call(runtime, "TaskList", {})
    assert listed.data["count"] == 2
    fetched = _call(runtime, "TaskGet", {"taskId": second["id"]})
    assert fetched.data["task"]["blockedBy"] == [first["id"]]


def test_task_completed_hook_blocks_status(tmp_path):
    runtime = _runtime(tmp_path)
    task = _create_task(runtime, "hooked")
    runtime.hooks.register_task_completed(lambda payload: {"blockingError": "not verified"})

    blocked = _call(runtime, "TaskUpdate", {"taskId": task["id"], "status": "completed"})
    assert blocked.is_error
    assert blocked.error_code == "task_completed_blocked"
    assert runtime.task_board.get("task-test", task["id"])["status"] == "pending"

    runtime.hooks.clear()
    done = _call(runtime, "TaskUpdate", {"taskId": task["id"], "status": "completed"})
    assert not done.is_error
    assert runtime.task_board.get("task-test", task["id"])["status"] == "completed"


def test_task_reminder_after_ten_turns():
    quiet = [AIMessage(content="x") for _ in range(9)]
    assert agent_loop.TASK_REMINDER not in agent_loop.buildSystemPrompt(quiet)

    noisy = [AIMessage(content="x") for _ in range(10)]
    assert agent_loop.TASK_REMINDER in agent_loop.buildSystemPrompt(noisy)


def test_max_turns_routes_to_budget():
    state = {
        "messages": [
            AIMessage(
                content="",
                tool_calls=[{"id": "c1", "name": "Read", "args": {"file_path": "x"}}],
            )
        ],
        "turns": 100,
        "max_turns": 100,
    }
    assert agent_loop.route_after_thought(state) == "budget"
    budget = agent_loop.budget_node(state)
    assert any(isinstance(item, ToolMessage) and item.tool_call_id == "c1" for item in budget["messages"])
    assert any(isinstance(item, AIMessage) and "maxTurns" in item.content for item in budget["messages"])

    done = {"messages": [AIMessage(content="done")], "turns": 100, "max_turns": 100}
    assert agent_loop.route_after_thought(done) == "stop"


def test_stop_hook_blocks_and_caps():
    local = HookManager()
    seen = []

    def block(payload):
        seen.append(payload)
        return {"decision": "block", "reason": "need summary"}

    local.register_stop(block)
    old = agent_loop.TOOL_RUNTIME.hooks
    agent_loop.TOOL_RUNTIME.hooks = local
    try:
        state = {"messages": [AIMessage(content="done")], "stop_hook_blocks": 0}
        first = agent_loop.stop_node(state, {"configurable": {"thread_id": "s1"}})
        assert first["stop_hook_blocked"] is True
        assert first["stop_hook_blocks"] == 1
        assert isinstance(first["messages"][0], SystemMessage)
        assert seen[0]["session_id"] == "s1"
        assert seen[0]["stop_hook_active"] is False

        capped = {
            "messages": [AIMessage(content="done")],
            "stop_hook_blocks": agent_loop.STOP_HOOK_BLOCK_CAP,
            "stop_hook_active": True,
        }
        final = agent_loop.stop_node(capped, {"configurable": {"thread_id": "s1"}})
        assert final["stop_hook_blocked"] is False
        assert agent_loop.route_after_stop(final) == agent_loop.END
    finally:
        agent_loop.TOOL_RUNTIME.hooks = old


def _git_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    target = repo / "app.py"
    target.write_text("a = 1\nb = 2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-q",
            "-m",
            "init",
        ],
        check=True,
    )
    target.write_text("a = 2\nb = 3\nc = 4\n", encoding="utf-8")
    return repo


def test_diff_guard_blocks_large_diff(tmp_path):
    repo = _git_repo(tmp_path)
    guard = make_diff_guard(max_lines=1)
    post = guard({"hook": "PostToolUse", "tool_name": "Write", "cwd": str(repo)})
    assert post and "Diff too large" in post["blockingError"]
    stop = guard({"hook": "Stop", "cwd": str(repo)})
    assert stop and stop["decision"] == "block"


def test_stop_hook_graph_loops_and_caps():
    from fakes import FakeChatModel

    old_llm = agent_loop.llm
    old_hooks = agent_loop.TOOL_RUNTIME.hooks
    local = HookManager()
    local.register_stop(lambda payload: {"decision": "block", "reason": "again"})
    agent_loop.llm = FakeChatModel(mode="done")
    agent_loop.TOOL_RUNTIME.hooks = local
    try:
        result = agent_loop.app.invoke(
            {"messages": [("user", "hi")]},
            {"configurable": {"thread_id": "graph-stop-test"}},
        )
        blocked = [
            message
            for message in result["messages"]
            if getattr(message, "type", None) == "system"
            and "Stop hook blocked" in str(message.content)
        ]
        assert len(blocked) == agent_loop.STOP_HOOK_BLOCK_CAP
    finally:
        agent_loop.llm = old_llm
        agent_loop.TOOL_RUNTIME.hooks = old_hooks


def test_max_turns_graph_stops_without_recursion_error():
    from fakes import FakeChatModel

    old_llm = agent_loop.llm
    agent_loop.llm = FakeChatModel(mode="tools_forever")
    try:
        result = agent_loop.app.invoke(
            {"messages": [("user", "hi")], "max_turns": 1},
            {"configurable": {"thread_id": "graph-maxturn-test"}},
        )
        assert any(
            getattr(message, "type", None) == "ai" and "maxTurns" in str(message.content)
            for message in result["messages"]
        )
    finally:
        agent_loop.llm = old_llm


def test_post_tool_use_blocking_error_is_parsed(tmp_path):
    hooks = HookManager()
    hooks.register_post_tool_use(lambda payload: {"blockingError": "blocked by diff guard"})
    outcome = hooks.run_post_tool_use(
        ToolUse(id="t1", name="Write", input={"file_path": "x"}),
        ToolContext(cwd=tmp_path, session_id="s1"),
        ToolResult.ok({"filePath": "x"}),
    )
    assert outcome.blocking_error == "blocked by diff guard"
