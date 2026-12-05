"""停止 / 进度 / 续跑接口：不联网，用假的 agent.invoke 驱动边界。"""
import json
import threading
import time

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

import server
import session_runtime
import session_store


@pytest.fixture
def client():
    with TestClient(server.api) as test_client:
        yield test_client


def _patch_invoke(monkeypatch, responses):
    calls = []

    def invoke(payload, config):
        calls.append(payload)
        return responses.pop(0)

    monkeypatch.setattr(server.agent, "invoke", invoke)
    monkeypatch.setattr(
        server.tm,
        "collectContextData",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("skip ledger")),
    )
    return calls


def test_idle_progress_and_stop_are_idempotent(client):
    progress = client.get("/chat/no-such-session/progress").json()
    assert progress["status"] == "idle"
    assert progress["running"] is False
    assert progress["can_resume"] is False
    assert progress["events"] == []

    stopped = client.post("/chat/no-such-session/stop").json()
    assert stopped == {
        "session_id": "no-such-session",
        "stopped": False,
        "status": "idle",
    }

    resumed = client.post("/chat/no-such-session/resume")
    assert resumed.status_code == 409
    assert resumed.json()["detail"]["error_code"] == "not_resumable"


def test_cancelled_turn_can_resume_without_new_user_message(client, monkeypatch):
    calls = _patch_invoke(
        monkeypatch,
        [
            {
                "messages": [
                    HumanMessage(content="修这个问题"),
                    ToolMessage(content="aborted", tool_call_id="call-1", status="error"),
                ],
                "cancelled": True,
            },
            {"messages": [AIMessage(content="继续完成")]},
        ],
    )

    response = client.post(
        "/chat", json={"session_id": "resume-1", "message": "修这个问题"}
    )
    assert response.status_code == 200
    assert response.headers["X-Turn-Status"] == "cancelled"
    assert (session_store.SESSIONS_DIR / "resume-1.json").exists()

    progress = client.get("/chat/resume-1/progress").json()
    assert progress["status"] == "cancelled"
    assert progress["running"] is False
    assert progress["can_resume"] is True

    resumed = client.post("/chat/resume-1/resume")
    assert resumed.status_code == 200
    payload = resumed.json()
    assert payload["resumed"] is True
    assert payload["cancelled"] is False
    assert payload["reply"] == "继续完成"
    assert calls[1] == {"messages": []}  # 续跑不追加新的用户消息

    progress = client.get("/chat/resume-1/progress").json()
    assert progress["status"] == "completed"
    assert progress["can_resume"] is False


def test_cancelled_after_final_answer_is_not_resumable(client, monkeypatch):
    """停止来得太晚、回答已完整时不应再提供续跑。"""
    _patch_invoke(
        monkeypatch,
        [
            {
                "messages": [
                    HumanMessage(content="hi"),
                    AIMessage(content="已经完整回答"),
                ],
                "cancelled": True,
            }
        ],
    )

    response = client.post("/chat", json={"session_id": "late-stop-1", "message": "hi"})
    assert response.status_code == 200
    assert response.headers["X-Turn-Status"] == "cancelled"

    progress = client.get("/chat/late-stop-1/progress").json()
    assert progress["status"] == "cancelled"
    assert progress["can_resume"] is False

    resumed = client.post("/chat/late-stop-1/resume")
    assert resumed.status_code == 409
    assert resumed.json()["detail"]["error_code"] == "not_resumable"


def test_completed_turn_is_not_resumable(client, monkeypatch):
    _patch_invoke(
        monkeypatch,
        [{"messages": [HumanMessage(content="hi"), AIMessage(content="done")]}],
    )

    assert client.post("/chat", json={"session_id": "done-1", "message": "hi"}).status_code == 200
    resumed = client.post("/chat/done-1/resume")
    assert resumed.status_code == 409
    assert resumed.json()["detail"]["error_code"] == "not_resumable"


def test_stop_endpoint_interrupts_a_live_turn(client, monkeypatch):
    entered = threading.Event()

    def invoke(payload, config):
        entered.set()
        deadline = time.time() + 5
        while time.time() < deadline:
            if session_runtime.RUNS.cancelRequested("live-1"):
                break
            time.sleep(0.01)
        return {"messages": [HumanMessage(content="hi")], "cancelled": True}

    monkeypatch.setattr(server.agent, "invoke", invoke)
    monkeypatch.setattr(
        server.tm,
        "collectContextData",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("skip ledger")),
    )
    outcome = {}

    def run_chat():
        outcome["response"] = client.post(
            "/chat", json={"session_id": "live-1", "message": "hi"}
        )

    worker = threading.Thread(target=run_chat, daemon=True)
    worker.start()
    assert entered.wait(5), "chat did not enter invoke"
    assert session_runtime.RUNS.isActive("live-1") is True

    stopped = client.post("/chat/live-1/stop")
    assert stopped.status_code == 200
    assert stopped.json()["stopped"] is True
    assert stopped.json()["status"] == "stopping"

    worker.join(5)
    assert not worker.is_alive()
    assert outcome["response"].status_code == 200
    assert outcome["response"].headers["X-Turn-Status"] == "cancelled"
    assert session_runtime.RUNS.snapshot("live-1")["status"] == "cancelled"


def test_restore_repairs_dangling_tool_calls(tmp_path, monkeypatch):
    session_id = "repair-1"
    session_store.SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    (session_store.SESSIONS_DIR / f"{session_id}.json").write_text(
        json.dumps(
            [
                {"type": "human", "content": "修一下"},
                {
                    "type": "ai",
                    "content": "",
                    "tool_calls": [{"id": "call-x", "name": "Read", "args": {"file_path": "a.py"}}],
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    server._ensure_restored(session_id)

    state = server.agent.get_state(server._config(session_id))
    messages = state.values["messages"]
    assert messages[-1].type == "tool"
    assert messages[-1].tool_call_id == "call-x"
    assert "safe to retry" in str(messages[-1].content)
    # 只读恢复不写盘：修复在下一次真正保存时落盘
    raw = json.loads(
        (session_store.SESSIONS_DIR / f"{session_id}.json").read_text(encoding="utf-8")
    )
    assert len(raw) == 2
