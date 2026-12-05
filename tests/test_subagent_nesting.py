"""子代理嵌套：depth1 仍可派发、depth2 被硬拒、各层 transcript 各自成文件。"""
from __future__ import annotations

from langchain_core.messages import AIMessage

import agent_logging
from agent_graph import build_agent_graph
from fakes import ScriptedChatModel
from subagent_runtime import SubagentRunner, setRunnerProvider
from tool_runtime import build_default_runtime
from tool_runtime.types import ToolUse


def _tool_call(call_id, name, args):
    return AIMessage(content="", tool_calls=[{"id": call_id, "name": name, "args": args}])


def _parent_graph(runtime, model):
    return build_agent_graph(
        lambda: model,
        runtime.tools,
        lambda messages=None: "你是主代理",
        cwd_provider=lambda: str(runtime.base_context.cwd),
    )


def _invoke(graph, session_id, prompt="开始干活"):
    return graph.invoke(
        {"messages": [("user", prompt)]},
        {"configurable": {"thread_id": session_id}, "recursion_limit": 25},
    )


def test_nested_dispatch_runs_to_depth_two(tmp_path):
    (tmp_path / "note.txt").write_text("hello\n", encoding="utf-8")
    runtime = build_default_runtime(cwd=tmp_path, session_id="nest")

    # 同一个模型实例服务所有层级，脚本按"嵌套展开顺序"排列：
    #   父 -> 派 depth1；depth1 -> 派 depth2；depth2 读文件 + 交报告；depth1 汇总；父收尾
    child = ScriptedChatModel(
        script=[
            _tool_call(
                "call_nested",
                "Task",
                {"subagent_type": "general-purpose", "prompt": "再派一个去读 note.txt"},
            ),
            _tool_call("sub_read", "Read", {"file_path": "note.txt"}),
            AIMessage(content="REPORT-depth2: note.txt 是 hello"),
            AIMessage(content="REPORT-depth1: 子代理回报 hello"),
        ]
    )
    setRunnerProvider(SubagentRunner(model=child, dispatcher=runtime.dispatcher))

    parent_model = ScriptedChatModel(
        script=[
            _tool_call(
                "call_task",
                "Task",
                {"subagent_type": "general-purpose", "prompt": "读一下 note.txt"},
            ),
            AIMessage(content="全部完成"),
        ]
    )
    result = _invoke(_parent_graph(runtime, parent_model), "nest")

    tool_messages = [message for message in result["messages"] if message.type == "tool"]
    assert len(tool_messages) == 1
    assert "REPORT-depth1: 子代理回报 hello" in str(tool_messages[0].content)
    assert result["messages"][-1].content == "全部完成"

    # 工具表随深度收敛：父级与 depth1 有 Task，depth2 没有。
    # child 的绑定顺序 = depth1 首轮 → depth2 两轮 → depth1 收尾轮（父图用的是另一个模型实例）
    assert "Task" in parent_model.bound_history[0]
    history = child.bound_history
    assert "Task" in history[0]
    assert all("Task" not in table for table in history[1:3])
    assert "Task" in history[3]

    # 三层 transcript 各自成文件（glob 的 * 会跨过 --sub-，按出现次数区分层级）
    directory = agent_logging.projectsDir()
    depth1 = [
        path
        for path in directory.glob("nest--sub-*.jsonl")
        if path.stem.count("--sub-") == 1
    ]
    assert len(depth1) == 1
    depth1_id = depth1[0].stem
    depth2 = [
        path
        for path in directory.glob(f"{depth1_id}--sub-*.jsonl")
        if path.stem.count("--sub-") == 2
    ]
    assert len(depth2) == 1
    depth2_id = depth2[0].stem

    assert [entry["type"] for entry in agent_logging.readTranscript(depth2_id)] == [
        "user",
        "tool_result",
        "assistant",
    ]
    depth1_types = [entry["type"] for entry in agent_logging.readTranscript(depth1_id)]
    assert depth1_types == ["user", "tool_result", "assistant"]

    # 父级只看到自己的那一次 Task 调用
    parent_ids = {
        entry["message"]["tool_use_id"]
        for entry in agent_logging.readTranscript("nest")
        if entry["type"] == "tool_result"
    }
    assert parent_ids == {"call_task"}


def test_task_call_at_depth_two_is_hard_rejected(tmp_path):
    runtime = build_default_runtime(cwd=tmp_path, session_id="deep")
    child = ScriptedChatModel(script=[AIMessage(content="不该被调用")])
    setRunnerProvider(SubagentRunner(model=child, dispatcher=runtime.dispatcher))

    context = runtime.base_context.replace(subagent_depth=2)
    result = runtime.dispatcher.execute(
        ToolUse(
            id="deep-task",
            name="Task",
            input={"subagent_type": "general-purpose", "prompt": "再派一个"},
        ),
        context,
    )

    assert result.is_error
    assert result.error_code == "subagent_depth_exceeded"
    assert child.calls == 0


def test_task_is_stripped_from_depth_two_toolset(tmp_path):
    runtime = build_default_runtime(cwd=tmp_path, session_id="deep")
    runner = SubagentRunner(
        model=ScriptedChatModel(script=[AIMessage(content="x")]),
        dispatcher=runtime.dispatcher,
    )

    names_at_one = [item.name for item in runner._definitions(
        runner.registry.get("general-purpose"), 1
    )]
    names_at_two = [item.name for item in runner._definitions(
        runner.registry.get("general-purpose"), 2
    )]
    explore_at_one = [item.name for item in runner._definitions(
        runner.registry.get("explore"), 1
    )]

    assert "Task" in names_at_one
    assert "Task" not in names_at_two
    assert "Task" not in explore_at_one  # can_nest=False


def test_long_report_is_truncated_by_result_manager(tmp_path):
    runtime = build_default_runtime(cwd=tmp_path, session_id="trunc")
    huge = "x" * 25_000
    child = ScriptedChatModel(script=[AIMessage(content=huge)])
    setRunnerProvider(SubagentRunner(model=child, dispatcher=runtime.dispatcher))

    parent_model = ScriptedChatModel(
        script=[
            _tool_call("call_task", "Task", {"subagent_type": "explore", "prompt": "长报告"}),
            AIMessage(content="收到"),
        ]
    )
    result = _invoke(_parent_graph(runtime, parent_model), "trunc")

    content = str(next(m for m in result["messages"] if m.type == "tool").content)
    assert "[Result truncated" in content
    assert len(content) < len(huge)
    assert "20000" in content
