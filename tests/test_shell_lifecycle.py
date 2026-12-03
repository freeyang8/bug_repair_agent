"""生命周期：会话重置杀任务、系统提示注入后台完成通知。"""
import time

import pytest
from fastapi.testclient import TestClient

import agent_logging
import agent_loop
import server
import session_store
import shell_runtime

requires_shell = pytest.mark.skipif(shell_runtime.discoverShell() is None, reason="本机没有可用的 bash")


def wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


@requires_shell
def test_session_reset_kills_background_tasks(tmp_path, monkeypatch):
    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path / "sessions")
    with TestClient(server.api) as client:
        runtime = server.TOOL_RUNTIME.shell
        outcome = runtime.run("sleep 30", tmp_path, "life-1", run_in_background=True)
        assert runtime.registry.get(outcome.task_id).running is True

        client.delete("/session/life-1")

        task = runtime.registry.get(outcome.task_id)
        assert task is not None and task.status == "killed"


@requires_shell
def test_prompt_contains_background_notification_once(tmp_path):
    runtime = shell_runtime.getShellRuntime()
    outcome = runtime.run("echo done", tmp_path, "life-2", run_in_background=True)
    assert wait_until(lambda: runtime.registry.get(outcome.task_id).status != "running")

    agent_loop.setShellNotificationProvider(lambda: runtime.notifications("life-2"))
    try:
        with agent_logging.turnScope(agent_logging.LogContext(session_id="life-2")):
            first = agent_loop.buildSystemPrompt()
            second = agent_loop.buildSystemPrompt()
    finally:
        agent_loop.setShellNotificationProvider(None)

    assert "后台任务已完成" in first
    assert outcome.task_id in first
    assert "后台任务已完成" not in second  # 取走即清空


def test_prompt_without_notifications_is_unchanged():
    agent_loop.setShellNotificationProvider(lambda: [])
    try:
        assert agent_loop.buildSystemPrompt() == agent_loop.SYSTEM_PROMPT
    finally:
        agent_loop.setShellNotificationProvider(None)


def test_capabilities_endpoint_includes_shell(tmp_path, monkeypatch):
    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path / "sessions")
    with TestClient(server.api) as client:
        data = client.get("/workspace/capabilities").json()
    assert "shell" in data
    assert data["shell"]["sandbox"]["mode"] == "off"
    assert data["shell"]["enabled"] is True
