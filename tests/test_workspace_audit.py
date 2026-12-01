"""Workspace 审计：记录决策与原因，绝不写入文件内容或凭据。"""
from pathlib import Path

import workspace


def test_events_are_appended_in_order():
    workspace.recordWorkspaceAudit("s1", "directory_added", requested_path="/tmp/a", decision="allow")
    workspace.recordWorkspaceAudit("s1", "path_access_decided", decision="deny", reason="sensitive_path")

    events = workspace.readWorkspaceAudit("s1")
    assert [item["event"] for item in events] == ["directory_added", "path_access_decided"]
    assert events[1]["reason"] == "sensitive_path"
    assert events[0]["timestamp"]


def test_sessions_are_separated():
    workspace.recordWorkspaceAudit("a", "directory_added", decision="allow")
    workspace.recordWorkspaceAudit("b", "directory_removed", decision="allow")
    assert len(workspace.readWorkspaceAudit("a")) == 1
    assert len(workspace.readWorkspaceAudit("b")) == 1


def test_limit_is_applied():
    for index in range(10):
        workspace.recordWorkspaceAudit("s1", "path_access_decided", decision="allow", detail=str(index))
    events = workspace.readWorkspaceAudit("s1", 3)
    assert len(events) == 3
    assert events[-1]["detail"] == "9"


def test_unknown_fields_are_dropped():
    workspace.recordWorkspaceAudit(
        "s1",
        "path_access_decided",
        decision="allow",
        file_content="SECRET-BODY",
        api_key="sk-should-not-be-here",
    )
    events = workspace.readWorkspaceAudit("s1")
    assert "file_content" not in events[0]
    assert "api_key" not in events[0]


def test_file_content_never_reaches_disk(tmp_path):
    from tool_runtime import PermissionManager, ToolContext

    inside = tmp_path / "cwd"
    inside.mkdir()
    target = inside / "a.txt"
    target.write_text("x", encoding="utf-8")

    marker = "TOP-SECRET-CONTENT-12345"
    manager = PermissionManager()
    manager.check_write(
        "Write", (), target, ToolContext(cwd=inside, session_id="s1"), content=marker
    )

    text = workspace.auditPath("s1").read_text(encoding="utf-8")
    assert marker not in text
    assert "path_access_decided" in text


def test_audit_path_is_sanitized():
    path = workspace.auditPath("../../etc/passwd")
    assert path.parent.name == "audit"
    assert ".." not in path.name
    assert path.name.endswith(".jsonl")


def test_none_session_is_ignored():
    assert workspace.recordWorkspaceAudit("", "directory_added") is None


def test_stats_track_writes():
    workspace.recordWorkspaceAudit("s1", "directory_added", decision="allow")
    stats = workspace.getAuditStats()
    assert stats["written"] >= 1
    assert stats["sessions"] >= 1
