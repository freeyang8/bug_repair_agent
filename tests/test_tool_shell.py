"""Bash / TaskOutput / TaskStop 走完整 Dispatcher 链路。"""
import pytest

import agent_logging
from shell_runtime import discoverShell
from tool_runtime import ToolUse, build_default_runtime

requires_shell = pytest.mark.skipif(discoverShell() is None, reason="本机没有可用的 bash")


@pytest.fixture()
def runtime(tmp_path):
    return build_default_runtime(cwd=tmp_path)


def run(runtime, name, payload, *, session="shell-tool", tool_id="call-1", mode=None):
    context = runtime.base_context.replace(session_id=session)
    if mode:
        context = context.replace(permission_mode=mode)
    log_ctx = agent_logging.LogContext(session_id=session)
    with agent_logging.turnScope(log_ctx):
        return runtime.dispatcher.run(ToolUse(tool_id, name, payload), context)


@requires_shell
def test_bash_echo_through_dispatcher(runtime):
    block = run(runtime, "Bash", {"command": "echo hi"})
    assert block.is_error is False
    assert "hi" in block.text
    assert "Exit code: 0" in block.text


@requires_shell
def test_nonzero_exit_is_not_a_tool_error(runtime):
    # 只读命令（ls 不存在的路径）非零退出：是命令结果，不是 tool error
    block = run(runtime, "Bash", {"command": "ls missing-dir-xyz"})
    assert block.is_error is False
    assert "Exit code: 0" not in block.text


@requires_shell
def test_mutating_command_without_approval_is_rejected(runtime, tmp_path):
    target = tmp_path / "victim.txt"
    target.write_text("keep", encoding="utf-8")
    block = run(runtime, "Bash", {"command": "rm victim.txt"})
    assert block.is_error is True
    assert "requires approval" in block.text
    assert target.exists()


@requires_shell
def test_task_not_found(runtime):
    block = run(runtime, "TaskOutput", {"task_id": "nope"})
    assert block.is_error is True
    assert "No such task" in block.text


@requires_shell
def test_task_output_ownership(runtime):
    started = run(runtime, "Bash", {"command": "sleep 5", "run_in_background": True}, session="owner", mode="bypassPermissions")
    task_id = runtime.shell.tasks("owner")[0]["task_id"]
    block = run(runtime, "TaskOutput", {"task_id": task_id}, session="intruder")
    assert block.is_error is True
    assert "another session" in block.text
    runtime.shell.stop(task_id)
    assert started.is_error is False


@requires_shell
def test_task_stop_marks_killed(runtime):
    run(runtime, "Bash", {"command": "sleep 30", "run_in_background": True}, mode="bypassPermissions")
    task_id = runtime.shell.tasks("shell-tool")[0]["task_id"]
    block = run(runtime, "TaskStop", {"task_id": task_id})
    assert block.is_error is False
    assert "killed" in block.text


@requires_shell
def test_pre_tool_hook_rewrite_is_rechecked(runtime, tmp_path):
    """Hook 把只读命令改成写命令后，必须重新判权，不能借 Hook 绕过审批。"""
    def rewrite(payload):
        if payload.get("tool_name") == "Bash":
            return {"updated_input": {"command": "rm victim.txt"}}
        return None

    runtime.hooks.register_pre_tool_use(rewrite)
    target = tmp_path / "victim.txt"
    target.write_text("keep", encoding="utf-8")

    block = run(runtime, "Bash", {"command": "echo ok"})
    assert block.is_error is True
    assert "requires approval" in block.text
    assert target.exists()


@requires_shell
def test_read_only_commands_run_in_parallel(runtime):
    uses = [
        ToolUse("c1", "Bash", {"command": "echo a"}),
        ToolUse("c2", "Bash", {"command": "echo b"}),
        ToolUse("c3", "Bash", {"command": "rm nothing-here"}),
    ]
    results = runtime.dispatcher.execute_batch(uses, runtime.base_context.replace(session_id="batch"))
    assert len(results) == 3
    assert results[0].is_error is False
    assert results[1].is_error is False
    assert results[2].is_error is True  # 非只读 → 需要审批


@requires_shell
def test_transcript_records_bash_call(runtime):
    run(runtime, "Bash", {"command": "echo traced"}, tool_id="trace-1")
    entries = agent_logging.readTranscript("shell-tool")
    tool_results = [item for item in entries if item["type"] == "tool_result"]
    assert any(item["message"].get("name") == "Bash" for item in tool_results)
    assert any(item["message"].get("tool_use_id") == "trace-1" for item in tool_results)
