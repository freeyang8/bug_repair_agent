"""完整链路验证：模型 → tool_use → Dispatcher → Read/Write/Edit → tool_result → 模型继续。"""
import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

import agent_logging
from fakes import build_app
from tool_runtime import build_default_runtime


class ScriptedModel(BaseChatModel):
    script: list = Field(default_factory=list)
    calls: int = 0
    seen: list = Field(default_factory=list)
    bound: list = Field(default_factory=list)

    def bind_tools(self, tools, **kwargs):
        self.bound = [tool.name for tool in tools]
        return self

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen.append(list(messages))
        index = min(self.calls, len(self.script) - 1)
        self.calls += 1
        return ChatResult(generations=[ChatGeneration(message=self.script[index])])


def _tool_call(call_id, name, args):
    return AIMessage(content="", tool_calls=[{"id": call_id, "name": name, "args": args}])


def run_graph(tmp_path, script, session_id="tool-e2e"):
    runtime = build_default_runtime(cwd=tmp_path)
    model = ScriptedModel(script=script)
    graph = build_app(model, tools=runtime.tools)
    ctx = agent_logging.LogContext(session_id=session_id)
    with agent_logging.turnScope(ctx):
        result = graph.invoke(
            {"messages": [("user", "执行任务")]},
            {"configurable": {"thread_id": session_id}},
        )
    return runtime, model, result


def test_write_then_read_full_chain(tmp_path):
    runtime, model, result = run_graph(
        tmp_path,
        [
            _tool_call("call_w", "Write", {"file_path": "note.txt", "content": "hello\n"}),
            _tool_call("call_r", "Read", {"file_path": "note.txt"}),
            AIMessage(content="done"),
        ],
    )

    assert (tmp_path / "note.txt").read_text(encoding="utf-8") == "hello\n"

    tool_messages = [message for message in result["messages"] if message.type == "tool"]
    assert len(tool_messages) == 2
    assert tool_messages[0].tool_call_id == "call_w"
    assert "File created successfully" in str(tool_messages[0].content)
    assert tool_messages[1].tool_call_id == "call_r"
    assert "hello" in str(tool_messages[1].content)

    assert result["messages"][-1].content == "done"
    assert set(model.bound) == {
        "Read",
        "Write",
        "Edit",
        "Bash",
        "TaskOutput",
        "TaskStop",
        "Task",
        "TaskCreate",
        "TaskList",
        "TaskGet",
        "TaskUpdate",
    }
    assert [record.name for record in runtime.dispatcher.records] == ["Write", "Read"]
    # 第三次调用时模型已经看到两条工具结果
    assert [m.type for m in model.seen[-1]].count("tool") == 2

    entries = agent_logging.readTranscript("tool-e2e")
    tool_ids = {
        entry["message"]["tool_use_id"] for entry in entries if entry["type"] == "tool_result"
    }
    assert tool_ids == {"call_w", "call_r"}


def test_edit_chain_updates_file(tmp_path):
    runtime, _, result = run_graph(
        tmp_path,
        [
            _tool_call("c1", "Write", {"file_path": "a.txt", "content": "hello world\n"}),
            _tool_call("c2", "Read", {"file_path": "a.txt"}),
            _tool_call("c3", "Edit", {"file_path": "a.txt", "old_string": "hello", "new_string": "HELLO"}),
            _tool_call("c4", "Read", {"file_path": "a.txt"}),
            AIMessage(content="finished"),
        ],
    )
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "HELLO world\n"
    assert [record.name for record in runtime.dispatcher.records] == ["Write", "Read", "Edit", "Read"]
    assert result["messages"][-1].content == "finished"


def test_tool_error_is_visible_to_model(tmp_path):
    _, _, result = run_graph(
        tmp_path,
        [
            _tool_call("c1", "Read", {"file_path": "missing.txt"}),
            AIMessage(content="give up"),
        ],
    )
    tool_message = next(message for message in result["messages"] if message.type == "tool")
    assert "does not exist" in str(tool_message.content)
    assert result["messages"][-1].content == "give up"


def test_permission_error_is_visible_to_model(tmp_path):
    outside = tmp_path.parent / "outside-write.txt"
    _, _, result = run_graph(
        tmp_path,
        [
            _tool_call("c1", "Write", {"file_path": str(outside), "content": "x"}),
            AIMessage(content="denied"),
        ],
    )
    tool_message = next(message for message in result["messages"] if message.type == "tool")
    assert "requires approval" in str(tool_message.content)
    assert not outside.exists()


def test_unknown_tool_is_reported(tmp_path):
    _, _, result = run_graph(
        tmp_path,
        [_tool_call("c1", "Frobnicate", {"x": 1}), AIMessage(content="ok")],
    )
    tool_message = next(message for message in result["messages"] if message.type == "tool")
    content = str(tool_message.content)
    # 图里由 LangChain 先拦掉未注册工具；直接调 dispatcher 时返回 tool_not_found
    assert "Frobnicate" in content
    assert "not a valid tool" in content or "No such tool available" in content


def test_agent_loop_uses_runtime_tools():
    import agent_loop

    expected = [
        "Read",
        "Write",
        "Edit",
        "Bash",
        "TaskOutput",
        "TaskStop",
        "Task",
        "TaskCreate",
        "TaskList",
        "TaskGet",
        "TaskUpdate",
    ]
    exposed = [
        "Read",
        "Write",
        "Edit",
        "Bash",
        "TaskOutput",
        "TaskStop",
        "Task",
        "TaskCreate",
        "TaskGet",
        "TaskList",
        "TaskUpdate",
    ]
    assert [tool.name for tool in agent_loop.TOOLS] == expected
    assert agent_loop.TOOL_RUNTIME.registry.names() == expected
    assert agent_loop.TOOL_RUNTIME.describe()["exposed"] == exposed
