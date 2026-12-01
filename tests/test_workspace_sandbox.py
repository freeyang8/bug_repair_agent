"""OS Sandbox 适配层：能力必须诚实，拒绝要转成结构化错误。"""
from types import SimpleNamespace

import pytest

import workspace
from tool_runtime import ToolUse, build_default_runtime


class DenySandbox:
    def capabilities(self):
        return workspace.SandboxCapabilities(
            platform="test", available=True, mechanism="fake",
            restrict_reads=True, restrict_writes=True, notes="test sandbox",
        )

    def check(self, path, access):
        raise workspace.SandboxViolation(
            f"denied by test sandbox ({access})", path=path, access=access
        )


def test_capabilities_are_honest_about_this_platform():
    caps = workspace.sandboxCapabilities()
    assert caps.available is False
    assert caps.mechanism == "none"
    assert caps.restrict_reads is False
    assert caps.restrict_writes is False
    # 不能把应用层路径检查说成系统级沙箱
    assert "进程" in caps.notes or "sandbox" in caps.notes.lower()


def test_sandbox_plan_maps_workspace_roots(tmp_path):
    roots = (tmp_path, tmp_path / "extra")
    plan = workspace.sandboxPlan(roots)
    assert plan["readableRoots"] == [str(tmp_path), str(tmp_path / "extra")]
    assert plan["writableRoots"] == plan["readableRoots"]
    assert plan["capabilities"]["available"] is False


def test_sandbox_violation_on_read(tmp_path):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    target = cwd / "a.txt"
    target.write_text("hello", encoding="utf-8")

    workspace.setSandbox(DenySandbox())
    runtime = build_default_runtime(cwd=cwd)
    block = runtime.dispatcher.run(
        ToolUse("c1", "Read", {"file_path": "a.txt"}), runtime.base_context
    )

    assert block.is_error is True
    assert "sandbox" in block.text
    assert "hello" not in block.text


def test_sandbox_violation_blocks_write(tmp_path):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    workspace.setSandbox(DenySandbox())
    runtime = build_default_runtime(cwd=cwd)

    block = runtime.dispatcher.run(
        ToolUse("c2", "Write", {"file_path": "b.txt", "content": "x"}), runtime.base_context
    )

    assert block.is_error is True
    assert "sandbox" in block.text
    assert not (cwd / "b.txt").exists()


def test_application_permission_and_sandbox_are_independent(tmp_path):
    """权限层放行（工作目录内）不代表沙箱一定放行，两层都要通过。"""
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    target = cwd / "c.txt"
    target.write_text("x", encoding="utf-8")

    runtime = build_default_runtime(cwd=cwd)
    allowed = runtime.permissions.check_write("Write", (), target, runtime.base_context)
    assert allowed.allowed

    # 先完成 Read-before-write，确保后面的失败只能来自沙箱
    runtime.dispatcher.run(ToolUse("c0", "Read", {"file_path": "c.txt"}), runtime.base_context)
    workspace.setSandbox(DenySandbox())
    block = runtime.dispatcher.run(
        ToolUse("c3", "Write", {"file_path": "c.txt", "content": "y"}), runtime.base_context
    )
    assert block.is_error is True
    assert target.read_text(encoding="utf-8") == "x"
