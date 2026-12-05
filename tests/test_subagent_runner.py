"""子代理执行器：report 提取、工具表过滤、transcript 隔离、失败与预算路径。"""
from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage

import agent_logging
from fakes import ScriptedChatModel
from subagent_runtime import (
    STATUS_COMPLETED,
    STATUS_ERROR,
    STATUS_MAX_TURNS,
    SubagentRunner,
    SubagentType,
    SubagentTypeError,
    SubagentTypeRegistry,
)
from tool_runtime import build_default_runtime


def _tool_call(call_id, name, args):
    return AIMessage(content="", tool_calls=[{"id": call_id, "name": name, "args": args}])


def _runtime(tmp_path, session_id="parent-1"):
    return build_default_runtime(cwd=tmp_path, session_id=session_id)


def test_runner_returns_report_and_isolates_transcript(tmp_path):
    runtime = _runtime(tmp_path)
    child = ScriptedChatModel(script=[AIMessage(content="找到了：note.txt 里写着 hello")])
    runner = SubagentRunner(model=child, dispatcher=runtime.dispatcher)

    run = runner.run("general-purpose", "看看 note.txt 写了什么", runtime.base_context)

    assert run.status == STATUS_COMPLETED
    assert run.turns == 1
    assert run.report == "找到了：note.txt 里写着 hello"
    assert run.subagent_session_id.startswith("parent-1--sub-")
    assert run.task_id.startswith("sub-")
    assert run.max_turns == 50

    # 子会话 transcript：user（派发提示） + assistant（报告）
    entries = agent_logging.readTranscript(run.subagent_session_id)
    assert [entry["type"] for entry in entries] == ["user", "assistant"]
    assert entries[0]["message"]["content"] == "看看 note.txt 写了什么"
    assert entries[1]["message"]["content"] == run.report

    # 父会话没有被子代理的中间过程污染
    assert agent_logging.readTranscript("parent-1") == []


def test_subagent_tool_calls_land_in_sidechain(tmp_path):
    (tmp_path / "note.txt").write_text("hello\n", encoding="utf-8")
    runtime = _runtime(tmp_path)
    child = ScriptedChatModel(
        script=[
            _tool_call("sub_read", "Read", {"file_path": "note.txt"}),
            AIMessage(content="read it"),
        ]
    )
    runner = SubagentRunner(model=child, dispatcher=runtime.dispatcher)

    run = runner.run("general-purpose", "读 note.txt", runtime.base_context)

    assert run.report == "read it"
    entries = agent_logging.readTranscript(run.subagent_session_id)
    tool_ids = {
        entry["message"]["tool_use_id"] for entry in entries if entry["type"] == "tool_result"
    }
    assert tool_ids == {"sub_read"}
    # 父 transcript 里没有这次工具调用
    assert agent_logging.readTranscript("parent-1") == []


def test_explore_tools_are_read_only(tmp_path):
    runtime = _runtime(tmp_path)
    child = ScriptedChatModel(script=[AIMessage(content="done")])
    runner = SubagentRunner(model=child, dispatcher=runtime.dispatcher)

    runner.run("explore", "定位实现", runtime.base_context)

    # core profile 下 Glob/Grep 未注册，实际只剩 Read / TaskOutput
    assert child.bound == ["Read", "TaskOutput"]


def test_general_purpose_gets_full_toolset(tmp_path):
    runtime = _runtime(tmp_path)
    child = ScriptedChatModel(script=[AIMessage(content="done")])
    runner = SubagentRunner(model=child, dispatcher=runtime.dispatcher)

    run = runner.run("general-purpose", "改点东西", runtime.base_context)

    assert {"Read", "Write", "Edit", "Bash"} <= set(child.bound)
    assert "Task" not in run.tool_names or "Task" in child.bound


def test_depth_limit_rejects_dispatch(tmp_path):
    runtime = _runtime(tmp_path)
    child = ScriptedChatModel(script=[AIMessage(content="done")])
    runner = SubagentRunner(model=child, dispatcher=runtime.dispatcher)

    deep = runtime.base_context.replace(subagent_depth=2)
    with pytest.raises(SubagentTypeError) as error:
        runner.run("general-purpose", "再派一个", deep)
    assert error.value.code == "subagent_depth_exceeded"


def test_budget_exhaustion_marks_status(tmp_path):
    runtime = _runtime(tmp_path)
    (tmp_path / "note.txt").write_text("hello\n", encoding="utf-8")
    # 永远在调工具 → 一定会撞 maxTurns。每次用不同的 tool_call_id：
    # 复用同一条消息会被 add_messages 按 id 覆盖，图会以为工具已经收尾。
    child = ScriptedChatModel(
        script=[
            _tool_call("loop-1", "Read", {"file_path": "note.txt"}),
            _tool_call("loop-2", "Read", {"file_path": "note.txt"}),
            _tool_call("loop-3", "Read", {"file_path": "note.txt"}),
        ]
    )
    registry = SubagentTypeRegistry(
        [
            SubagentType(
                name="tiny",
                description="2 turns 的测试类型",
                system_prompt="给报告",
                tool_names=("Read",),
                max_turns=2,
                can_nest=False,
            )
        ]
    )
    runner = SubagentRunner(model=child, dispatcher=runtime.dispatcher, registry=registry)

    run = runner.run("tiny", "读个没完", runtime.base_context)

    assert run.status == STATUS_MAX_TURNS
    assert "maxTurns" in run.report
    assert run.turns == 2


def test_model_failure_becomes_error_status(tmp_path):
    runtime = _runtime(tmp_path)
    child = ScriptedChatModel(script=[RuntimeError("provider down")])
    runner = SubagentRunner(model=child, dispatcher=runtime.dispatcher)

    run = runner.run("explore", "查一下", runtime.base_context)

    assert run.status == STATUS_ERROR
    assert run.ok is False
    assert "provider down" in run.report
    assert run.to_dict()["error"].startswith("RuntimeError")


def test_runner_without_dispatcher_reports_clearly(tmp_path):
    runner = SubagentRunner(model=ScriptedChatModel(script=[AIMessage(content="x")]))
    with pytest.raises(SubagentTypeError) as error:
        runner.run("explore", "x", _runtime(tmp_path).base_context)
    assert error.value.code == "subagent_unavailable"
