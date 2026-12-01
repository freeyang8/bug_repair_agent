"""Read / Write / Edit 与 Workspace 的集成：都用同一套根、边界与权限。"""
from types import SimpleNamespace

import pytest

import agent_logging
import workspace
from tool_runtime import ToolUse, build_default_runtime
from workspace_helpers import makeDirLink


@pytest.fixture
def env(tmp_path):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    extra = tmp_path / "extra"
    extra.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    manager = workspace.WorkspaceManager(cwd=cwd, persist=lambda *args: None)
    runtime = build_default_runtime(cwd=cwd, workspace_manager=manager)
    return SimpleNamespace(
        root=tmp_path, cwd=cwd, extra=extra, outside=outside, manager=manager, runtime=runtime
    )


def run(runtime, session, name, payload, tool_id="call-1"):
    log_ctx = agent_logging.LogContext(session_id=session)
    with agent_logging.turnScope(log_ctx):
        context = runtime.context_for_call()
        return runtime.dispatcher.run(ToolUse(id=tool_id, name=name, input=payload), context)


def write(runtime, session, path, content="x\n"):
    return run(runtime, session, "Write", {"file_path": str(path), "content": content})


def test_write_inside_working_directory(env):
    block = write(env.runtime, "s1", env.cwd / "a.txt")
    assert block.is_error is False
    assert (env.cwd / "a.txt").read_text(encoding="utf-8") == "x\n"


def test_write_to_added_directory(env):
    env.manager.add_directory("s1", env.extra)
    block = write(env.runtime, "s1", env.extra / "b.txt")
    assert block.is_error is False
    assert (env.extra / "b.txt").exists()


def test_write_outside_is_denied_when_restricted(env):
    env.manager.update_permissions("s1", restricted=True)
    block = write(env.runtime, "s1", env.outside / "c.txt")
    assert block.is_error is True
    assert "blocked" in block.text
    assert "/add-dir" in block.text
    assert not (env.outside / "c.txt").exists()


def test_read_outside_is_denied_when_restricted(env):
    target = env.outside / "d.txt"
    target.write_text("secret", encoding="utf-8")
    env.manager.update_permissions("s1", restricted=True)
    block = run(env.runtime, "s1", "Read", {"file_path": str(target)})
    assert block.is_error is True
    assert "blocked" in block.text
    assert "secret" not in block.text


def test_absolute_path_escape_is_denied(env):
    target = env.cwd / ".." / "outside" / "e.txt"
    block = write(env.runtime, "s1", target)
    assert block.is_error is True
    assert not (env.outside / "e.txt").exists()


def test_directory_link_escape_is_denied(env):
    link = makeDirLink(env.cwd / "link", env.outside)
    env.manager.update_permissions("s1", restricted=True)
    block = write(env.runtime, "s1", link / "f.txt")
    assert block.is_error is True
    assert not (env.outside / "f.txt").exists()


def test_sessions_do_not_share_cwd(env, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    env.manager.set_cwd("s2", other)

    first = write(env.runtime, "s1", "note.txt", "one\n")
    second = write(env.runtime, "s2", "note.txt", "two\n")

    assert first.is_error is False and second.is_error is False
    assert (env.cwd / "note.txt").read_text(encoding="utf-8") == "one\n"
    assert (other / "note.txt").read_text(encoding="utf-8") == "two\n"


def test_read_before_write_still_enforced(env):
    target = env.cwd / "existing.txt"
    target.write_text("old", encoding="utf-8")

    blocked = write(env.runtime, "s1", target, "new")
    assert blocked.is_error is True
    assert "has not been read yet" in blocked.text

    run(env.runtime, "s1", "Read", {"file_path": str(target)})
    updated = write(env.runtime, "s1", target, "new")
    assert updated.is_error is False
    assert target.read_text(encoding="utf-8") == "new"


def test_add_directory_then_retry_succeeds(env):
    target = env.outside / "g.txt"
    env.manager.update_permissions("s1", restricted=True)
    assert write(env.runtime, "s1", target).is_error is True

    env.manager.add_directory("s1", env.outside)
    block = write(env.runtime, "s1", target)
    assert block.is_error is False
    assert target.exists()


def test_edit_uses_workspace_boundary(env):
    target = env.cwd / "h.txt"
    target.write_text("hello world\n", encoding="utf-8")
    run(env.runtime, "s1", "Read", {"file_path": str(target)})

    block = run(
        env.runtime,
        "s1",
        "Edit",
        {"file_path": str(target), "old_string": "hello", "new_string": "HELLO"},
    )
    assert block.is_error is False
    assert target.read_text(encoding="utf-8") == "HELLO world\n"

    outside = env.outside / "i.txt"
    outside.write_text("hello\n", encoding="utf-8")
    env.manager.update_permissions("s1", restricted=True)
    denied = run(
        env.runtime,
        "s1",
        "Edit",
        {"file_path": str(outside), "old_string": "hello", "new_string": "bye"},
    )
    assert denied.is_error is True
    assert outside.read_text(encoding="utf-8") == "hello\n"


def test_tool_calls_are_audited(env):
    write(env.runtime, "s1", env.cwd / "audit.txt")
    events = workspace.readWorkspaceAudit("s1")
    decisions = [item for item in events if item.get("event") == "path_access_decided"]
    assert decisions
    assert decisions[-1]["decision"] == "allow"
    assert decisions[-1]["tool"] == "Write"
