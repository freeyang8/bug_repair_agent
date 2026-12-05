"""Task 工具端到端：父图派发子代理，子代理跑自己的工具循环，父级只拿到 report。"""
from __future__ import annotations

from langchain_core.messages import AIMessage

import agent_logging
from agent_graph import build_agent_graph
from fakes import ScriptedChatModel
from subagent_runtime import SubagentRunner, setRunnerProvider
from tool_runtime import build_default_runtime


def _tool_call(call_id, name, args):
    return AIMessage(content="", tool_calls=[{"id": call_id, "name": name, "args": args}])


def _parent_graph(runtime, model):
    return build_agent_graph(
        lambda: model,
        runtime.tools,
        lambda messages=None: "你是主代理",
        cwd_provider=lambda: str(runtime.base_context.cwd),
    )


def _runtime(tmp_path, session_id="parent-task"):
    return build_default_runtime(cwd=tmp_path, session_id=session_id)


def _invoke(graph, session_id, prompt="开始干活"):
    return graph.invoke(
        {"messages": [("user", prompt)]},
        {"configurable": {"thread_id": session_id}, "recursion_limit": 25},
    )


def test_task_dispatches_subagent_and_returns_report(tmp_path):
    (tmp_path / "note.txt").write_text("hello\n", encoding="utf-8")
    runtime = _runtime(tmp_path)

    child = ScriptedChatModel(
        script=[
            _tool_call("sub_read", "Read", {"file_path": "note.txt"}),
            AIMessage(content="REPORT: note.txt 内容是 hello"),
        ]
    )
    setRunnerProvider(SubagentRunner(model=child, dispatcher=runtime.dispatcher))

    parent_model = ScriptedChatModel(
        script=[
            _tool_call(
                "call_task",
                "Task",
                {
                    "subagent_type": "explore",
                    "prompt": "看看 note.txt 写了什么",
                    "description": "read note",
                },
            ),
            AIMessage(content="收到子代理报告，收工"),
        ]
    )
    result = _invoke(_parent_graph(runtime, parent_model), "parent-task")

    tool_messages = [message for message in result["messages"] if message.type == "tool"]
    assert len(tool_messages) == 1
    assert tool_messages[0].tool_call_id == "call_task"
    content = str(tool_messages[0].content)
    assert "REPORT: note.txt 内容是 hello" in content
    assert "explore" in content and "completed" in content

    # 父图继续对话，且下一次调用时模型看到了工具结果
    assert result["messages"][-1].content == "收到子代理报告，收工"
    assert [m.type for m in parent_model.seen[-1]].count("tool") == 1

    # 子代理真的执行了工具；嵌套调用先于父级 Task 记录收尾，所以这里不比顺序
    assert {record.name for record in runtime.dispatcher.records} == {"Task", "Read"}

    # transcript 隔离：父级只有 Task 这一个 tool_result，子代理的 Read 落在子会话文件里
    parent_ids = {
        entry["message"]["tool_use_id"]
        for entry in agent_logging.readTranscript("parent-task")
        if entry["type"] == "tool_result"
    }
    assert parent_ids == {"call_task"}

    sub_sessions = [
        entry["sessionId"]
        for entry in agent_logging.readTranscript("parent-task")
        if entry["type"] == "tool_result"
    ]
    assert sub_sessions == ["parent-task"]


def test_subagent_transcript_has_own_sidechain(tmp_path):
    (tmp_path / "note.txt").write_text("hello\n", encoding="utf-8")
    runtime = _runtime(tmp_path)
    child = ScriptedChatModel(
        script=[
            _tool_call("sub_read", "Read", {"file_path": "note.txt"}),
            AIMessage(content="done"),
        ]
    )
    setRunnerProvider(SubagentRunner(model=child, dispatcher=runtime.dispatcher))

    parent_model = ScriptedChatModel(
        script=[
            _tool_call("call_task", "Task", {"subagent_type": "explore", "prompt": "读文件"}),
            AIMessage(content="ok"),
        ]
    )
    _invoke(_parent_graph(runtime, parent_model), "parent-task")

    # 子会话文件名带 --sub- 前缀；用文件名反查，避免依赖内部 task_id 生成规则
    directory = agent_logging.projectsDir()
    sidechains = [path for path in directory.glob("parent-task--sub-*.jsonl")]
    assert len(sidechains) == 1

    sub_session = sidechains[0].stem
    entries = agent_logging.readTranscript(sub_session)
    assert [entry["type"] for entry in entries] == ["user", "tool_result", "assistant"]
    assert entries[0]["message"]["content"] == "读文件"
    assert entries[1]["message"]["tool_use_id"] == "sub_read"
    assert entries[2]["message"]["content"] == "done"


def test_task_tool_reports_missing_runner(tmp_path):
    runtime = _runtime(tmp_path)
    setRunnerProvider(None)
    parent_model = ScriptedChatModel(
        script=[
            _tool_call("call_task", "Task", {"subagent_type": "explore", "prompt": "读文件"}),
            AIMessage(content="放弃了"),
        ]
    )
    result = _invoke(_parent_graph(runtime, parent_model), "parent-task")
    tool_message = next(message for message in result["messages"] if message.type == "tool")
    assert "not configured" in str(tool_message.content)


def test_task_rejects_unknown_type_without_dispatch(tmp_path):
    runtime = _runtime(tmp_path)
    child = ScriptedChatModel(script=[AIMessage(content="不该被调用")])
    setRunnerProvider(SubagentRunner(model=child, dispatcher=runtime.dispatcher))

    parent_model = ScriptedChatModel(
        script=[
            _tool_call("call_task", "Task", {"subagent_type": "teammate", "prompt": "x"}),
            AIMessage(content="ok"),
        ]
    )
    result = _invoke(_parent_graph(runtime, parent_model), "parent-task")
    tool_message = next(message for message in result["messages"] if message.type == "tool")
    # 第一道闸是 schema 里的 enum：模型直接看到允许的取值
    assert "must be one of" in str(tool_message.content)
    assert child.calls == 0
    assert [record.name for record in runtime.dispatcher.records] == ["Task"]


def test_validate_input_rejects_unknown_type_and_bad_prompt(tmp_path):
    """绕过 schema（直接调实例）时，validate_input 是第二道闸。"""
    runtime = _runtime(tmp_path)
    definition = runtime.registry.resolve("Task")
    instance = definition.create(runtime.base_context)

    unknown = instance.validate_input(
        {"subagent_type": "teammate", "prompt": "x"}, runtime.base_context
    )
    assert unknown.ok is False
    assert unknown.error_code == "unknown_subagent_type"

    blank = instance.validate_input(
        {"subagent_type": "explore", "prompt": "   "}, runtime.base_context
    )
    assert blank.ok is False
    assert blank.error_code == "validation_error"

    deep = instance.validate_input(
        {"subagent_type": "explore", "prompt": "x"},
        runtime.base_context.replace(subagent_depth=2),
    )
    assert deep.ok is False
    assert deep.error_code == "subagent_depth_exceeded"


def test_task_tool_metadata(tmp_path):
    runtime = _runtime(tmp_path)
    definition = runtime.registry.resolve("Task")
    assert definition.registry_tool_id == "builtin.subagent.task"
    assert definition.is_read_only({}) is False
    assert definition.is_concurrency_safe({}) is False
    assert definition.backgrounding == "self"
    assert definition.max_result_size_chars == 20_000
    assert definition.rule_content_field == ""
    schema = definition.input_schema()
    assert schema["required"] == ["subagent_type", "prompt"]
    assert "run_in_background" in schema["properties"]
    assert schema["properties"]["subagent_type"]["enum"] == [
        "general-purpose",
        "explore",
        "plan",
    ]
