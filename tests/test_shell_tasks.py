"""任务：超时转后台、通知、停止、翻页、淘汰。"""
import time

import pytest

from shell_runtime import discoverShell
from shell_runtime.manager import ShellRuntime
from shell_runtime.tasks import ShellTask, TaskRegistry

requires_shell = pytest.mark.skipif(discoverShell() is None, reason="本机没有可用的 bash")


def wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_registry_prune_keeps_recent_finished():
    registry = TaskRegistry(keep=2)
    for index in range(3):
        task = ShellTask(session_id="s1", command=f"c{index}", cwd=".")
        task.status = "completed"
        registry.add(task)
    assert len(registry.list("s1")) == 2


def test_registry_never_prunes_running():
    registry = TaskRegistry(keep=1)
    running = ShellTask(session_id="s1", command="c", cwd=".")
    registry.add(running)
    for index in range(3):
        done = ShellTask(session_id="s1", command=f"d{index}", cwd=".")
        done.status = "completed"
        registry.add(done)
    ids = [task.task_id for task in registry.list("s1")]
    assert running.task_id in ids


@requires_shell
def test_timeout_moves_command_to_background(tmp_path):
    runtime = ShellRuntime()
    started = time.monotonic()
    outcome = runtime.run("sleep 5", tmp_path, "s1", timeout_ms=400)
    elapsed = time.monotonic() - started
    assert outcome.backgrounded is True
    assert elapsed < 3.0
    assert outcome.timed_out_after_ms == 400
    assert "TaskOutput" in outcome.text
    runtime.stop(outcome.task_id)


@requires_shell
def test_background_notification_is_consumed_once(tmp_path):
    runtime = ShellRuntime()
    outcome = runtime.run("echo done", tmp_path, "s1", run_in_background=True)
    assert outcome.backgrounded is True
    assert wait_until(lambda: runtime.registry.get(outcome.task_id).status != "running")

    first = runtime.notifications("s1")
    assert len(first) == 1
    assert first[0]["task_id"] == outcome.task_id
    assert first[0]["exit_code"] == 0
    assert runtime.notifications("s1") == []


@requires_shell
def test_output_paging(tmp_path):
    runtime = ShellRuntime()
    outcome = runtime.run("printf 'a\\nb\\nc\\n'", tmp_path, "s1")
    page = runtime.output(outcome.task_id, offset=2, limit=1)
    assert page["text"] == "b"
    assert page["total_lines"] >= 3
    assert page["next_offset"] == 3


@requires_shell
def test_sweep_kills_running_tasks(tmp_path):
    runtime = ShellRuntime()
    first = runtime.run("sleep 30", tmp_path, "s1", run_in_background=True)
    second = runtime.run("sleep 30", tmp_path, "s1", run_in_background=True)
    result = runtime.sweep("s1")
    assert result["stopped"] == 2
    assert runtime.registry.running("s1") == []
    assert runtime.registry.get(first.task_id).status == "killed"
    assert runtime.registry.get(second.task_id).status == "killed"


def test_disabled_runtime_refuses_to_run(tmp_path):
    from shell_runtime import ShellConfig

    runtime = ShellRuntime(config=ShellConfig(enabled=False))
    with pytest.raises(RuntimeError):
        runtime.run("echo hi", tmp_path, "s1")


@requires_shell
def test_output_file_has_no_sentinel(tmp_path):
    runtime = ShellRuntime()
    outcome = runtime.run("echo hi", tmp_path, "s1")
    page = runtime.output(outcome.task_id)
    assert "__BRA_CWD" not in page["text"]
    assert "hi" in page["text"]
