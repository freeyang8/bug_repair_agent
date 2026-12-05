"""会话运行态：进度快照、停止信号、中断尾补与图节点取消检查。"""
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

import agent_graph
import session_runtime
from fakes import FakeChatModel, tool_ok


def _tool_start(handler, name, inputs, run_id="r1"):
    handler.on_tool_start({"name": name}, "", run_id=run_id, inputs=inputs)


def test_registry_tracks_progress_and_stop_request():
    registry = session_runtime.SessionRunRegistry()
    registry.begin("s1", "t1")

    registry.modelStarted("s1")
    registry.modelEnded("s1", tool_calls=1)
    registry.toolStarted("s1", "Read", {"file_path": "src/app.py"})
    registry.toolEnded("s1", "Read", duration_ms=12)

    snapshot = registry.snapshot("s1")
    assert snapshot["status"] == "running"
    assert snapshot["running"] is True
    assert snapshot["step"] == 1
    assert snapshot["activity"] == "正在思考"
    kinds = [event["kind"] for event in snapshot["events"]]
    assert kinds == ["start", "thinking", "thought", "tool_start", "tool_end"]
    assert snapshot["events"][3]["detail"] == "src/app.py"

    stopped = registry.requestStop("s1")
    assert stopped == {"found": True, "status": "stopping", "session_id": "s1"}
    assert registry.cancelRequested("s1") is True

    registry.finish("s1", "cancelled")
    snapshot = registry.snapshot("s1")
    assert snapshot["status"] == "cancelled"
    assert snapshot["running"] is False
    assert snapshot["stopping"] is False
    assert snapshot["finished_at"] is not None
    assert registry.requestStop("s1")["found"] is False


def test_progress_callback_handler_folds_model_and_tool_events():
    registry = session_runtime.SessionRunRegistry()
    registry.begin("s2", "t2")
    handler = session_runtime.ProgressCallbackHandler(registry, "s2")

    handler.on_chat_model_start({}, [])
    handler.on_tool_start(
        {"name": "Bash"}, '{"command": "pytest -q"}', run_id="tool-1",
        inputs={"command": "pytest -q"},
    )
    handler.on_tool_end(
        ToolMessage(content="ok", tool_call_id="c1", name="Bash"), run_id="tool-1"
    )

    snapshot = registry.snapshot("s2")
    kinds = [event["kind"] for event in snapshot["events"]]
    assert "thinking" in kinds
    assert "tool_start" in kinds
    assert "tool_end" in kinds
    tool_event = next(event for event in snapshot["events"] if event["kind"] == "tool_start")
    assert tool_event["detail"] == "pytest -q"


def test_repair_dangling_tool_calls_distinguishes_dispatched_and_unstarted():
    messages = [
        HumanMessage(content="修一下"),
        AIMessage(
            content="",
            tool_calls=[
                {"id": "done", "name": "Read", "args": {}},
                {"id": "unknown", "name": "Bash", "args": {}},
                {"id": "unstarted", "name": "Edit", "args": {}},
            ],
        ),
        ToolMessage(content="ok", tool_call_id="done"),
    ]

    repaired, pending = session_runtime.repairDanglingToolCalls(
        messages, dispatched_ids={"unknown"}
    )

    assert [call["id"] for call in pending] == ["unknown", "unstarted"]
    assert len(repaired) == len(messages) + 2
    by_id = {
        item.tool_call_id: str(item.content)
        for item in repaired
        if isinstance(item, ToolMessage)
    }
    assert "outcome is unknown" in by_id["unknown"]
    assert "safe to retry" in by_id["unstarted"]
    assert all(
        item.status == "error"
        for item in repaired[-2:]
        if isinstance(item, ToolMessage)
    )


def test_last_message_needs_resume_only_for_incomplete_tail():
    assert session_runtime.lastMessageNeedsResume([]) is False
    assert session_runtime.lastMessageNeedsResume([AIMessage(content="done")]) is False
    assert session_runtime.lastMessageNeedsResume([HumanMessage(content="hi")]) is True
    assert session_runtime.lastMessageNeedsResume(
        [ToolMessage(content="ok", tool_call_id="c1")]
    ) is True
    assert session_runtime.lastMessageNeedsResume(
        [
            AIMessage(
                content="",
                tool_calls=[{"id": "c1", "name": "Read", "args": {}}],
            )
        ]
    ) is True


def test_graph_stops_before_model_when_cancel_is_requested():
    model = FakeChatModel(mode="done")
    graph = agent_graph.build_agent_graph(
        lambda: model, [], cancel_provider=lambda: True
    )

    result = graph.invoke(
        {"messages": [("user", "hi")]},
        {"configurable": {"thread_id": "cancel-before-model"}},
    )

    assert result["cancelled"] is True
    assert model.calls == 0


def test_graph_closes_pending_tool_calls_when_cancelled_mid_turn():
    checks = {"count": 0}

    def cancel_after_model():
        checks["count"] += 1
        return checks["count"] > 1

    model = FakeChatModel(mode="tools_then_done")
    graph = agent_graph.build_agent_graph(
        lambda: model, [tool_ok], cancel_provider=cancel_after_model
    )

    result = graph.invoke(
        {"messages": [("user", "hi")]},
        {"configurable": {"thread_id": "cancel-mid-turn"}},
    )

    assert result["cancelled"] is True
    assert model.calls == 1  # 模型调用完成后就停，不再进入下一轮思考
    tool_messages = [
        message for message in result["messages"] if isinstance(message, ToolMessage)
    ]
    assert len(tool_messages) == 1
    assert "not started" in str(tool_messages[0].content)
    assert tool_messages[0].status == "error"


def test_graph_can_resume_with_empty_input_after_cancel():
    enabled = {"value": True}
    checks = {"count": 0}

    def cancel_after_model():
        if not enabled["value"]:
            return False
        checks["count"] += 1
        return checks["count"] > 1

    model = FakeChatModel(mode="tools_then_done")
    graph = agent_graph.build_agent_graph(
        lambda: model, [tool_ok], cancel_provider=cancel_after_model
    )
    config = {"configurable": {"thread_id": "cancel-resume"}}

    first = graph.invoke({"messages": [("user", "hi")]}, config)
    assert first["cancelled"] is True

    enabled["value"] = False
    second = graph.invoke({"messages": []}, config)

    assert second["cancelled"] is False
    assert model.calls == 2  # 续跑从历史继续，不重复追加用户消息
    assert str(second["messages"][-1].content) == "done"
    assert sum(1 for item in second["messages"] if item.type == "human") == 1


def test_graph_route_helpers_prioritize_cancelled():
    state = {
        "messages": [AIMessage(content="done")],
        "cancelled": True,
        "stop_hook_blocked": True,
    }
    assert agent_graph.route_after_thought(state) == "stop"
    assert agent_graph.route_after_stop(state) == agent_graph.END
