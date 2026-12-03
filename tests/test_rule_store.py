"""RuleStore：五层来源、项目层只收紧、坏文件/坏行、会话隔离。"""
import json
from types import SimpleNamespace

import pytest

import workspace
from tool_runtime import PermissionManager, PermissionRule, ToolContext
from tool_runtime.rule_store import RuleFileError, RuleStore


def _ctx(tmp_path, session_id=None, trust="trusted"):
    return SimpleNamespace(cwd=tmp_path, trust_status=trust, session_id=session_id)


def _write_user_rules(tmp_path, payload) -> "object":
    path = tmp_path / "home" / "permissions.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8"
    )
    return path


def _store(tmp_path, *, user=None, project=None, local=None, cli=None, session_id=None):
    manager = PermissionManager()
    store = RuleStore(
        user_path=user or (tmp_path / "home" / "permissions.json"),
        project_reader=lambda cwd: project,
        local_reader=lambda cwd: local,
        cli_rules=cli or [],
        manager=manager,
    )
    store.reload(_ctx(tmp_path, session_id), session_id=session_id)
    return store, manager


def _tool_ctx(tmp_path, session_id=None):
    return ToolContext(cwd=tmp_path, session_id=session_id)


# ---------------------------------------------------------------- 各层


def test_user_layer_loads_all_behaviors(tmp_path):
    user = _write_user_rules(
        tmp_path,
        {"permissions": {"allow": ["Read(//ok.txt)"], "ask": ["Write(//ask.txt)"], "deny": ["Bash(rm:*)"]}},
    )
    store, manager = _store(tmp_path, user=user)
    assert store.describe()["user"] == 3
    assert manager.check_read("Read", (), tmp_path / "ok.txt", _tool_ctx(tmp_path)).reason == "allow_rule"
    assert manager.check_write("Write", (), tmp_path / "ask.txt", _tool_ctx(tmp_path)).reason == "ask_rule"


def test_project_layer_only_tightens(tmp_path):
    settings = {
        "permissions": {
            "allow": ["Read(//secret.txt)"],
            "ask": ["Write(//x.txt)"],
            "deny": ["Read(//secret.txt)"],
        }
    }
    store, manager = _store(tmp_path, project=settings, session_id="s1")
    layers = store.layers
    assert [rule.behavior for rule in layers["project"]] == ["ask", "deny"]
    # allow 被忽略：项目不能给自己扩权
    assert all(rule.behavior != "allow" for rule in layers["project"])
    events = [item["event"] for item in workspace.readWorkspaceAudit("s1", 50)]
    assert "project_rule_ignored" in events


def test_untrusted_project_settings_are_skipped(tmp_path):
    manager = PermissionManager()
    store = RuleStore(
        user_path=tmp_path / "home" / "permissions.json",
        project_reader=lambda cwd: {"permissions": {"deny": ["Read(//x.txt)"]}},
        local_reader=lambda cwd: {"permissions": {"deny": ["Read(//y.txt)"]}},
        manager=manager,
    )
    store.reload(_ctx(tmp_path, trust="untrusted"))
    assert store.layers["project"] == []
    assert store.layers["local"] == []
    assert manager.rules == []


def test_local_layer_is_loaded_when_trusted(tmp_path):
    store, manager = _store(
        tmp_path, local={"permissions": {"ask": ["Read(//l.txt)"]}}
    )
    assert store.describe()["local"] == 1
    assert manager.check_read("Read", (), tmp_path / "l.txt", _tool_ctx(tmp_path)).reason == "ask_rule"


def test_local_layer_missing_is_skipped(tmp_path):
    store, manager = _store(tmp_path, local=None)
    assert store.describe()["local"] == 0
    assert manager.rules == []


def test_cli_layer_from_json(tmp_path):
    store, manager = _store(
        tmp_path, cli=[{"behavior": "deny", "rule": "Bash(rm:*)"}, "Read(//only.txt)"]
    )
    layers = store.layers["cli"]
    assert [(rule.behavior, rule.tool) for rule in layers] == [("deny", "Bash"), ("allow", "Read")]
    assert all(rule.source == "cli" for rule in layers)


# ---------------------------------------------------------------- 坏输入


def test_bad_user_json_fails_hard(tmp_path):
    user = _write_user_rules(tmp_path, "{not json")
    store = RuleStore(user_path=user, project_reader=lambda cwd: None, manager=PermissionManager())
    with pytest.raises(RuleFileError):
        store.reload(_ctx(tmp_path))


def test_top_level_must_be_object(tmp_path):
    user = _write_user_rules(tmp_path, "[]")
    store = RuleStore(user_path=user, project_reader=lambda cwd: None, manager=PermissionManager())
    with pytest.raises(RuleFileError):
        store.reload(_ctx(tmp_path, session_id="s2"))


def test_bad_single_rule_is_skipped(tmp_path):
    user = _write_user_rules(tmp_path, {"permissions": {"allow": ["Bash(", "Bash(ls)"]}})
    store, manager = _store(tmp_path, user=user, session_id="s3")
    assert store.describe()["user"] == 1
    events = [item["event"] for item in workspace.readWorkspaceAudit("s3", 50)]
    assert "rule_parse_error" in events


def test_bad_behavior_shape_raises(tmp_path):
    user = _write_user_rules(tmp_path, {"permissions": {"deny": "not-a-list"}})
    # 单个字符串是可接受的写法
    store, _ = _store(tmp_path, user=user)
    assert store.describe()["user"] == 1

    bad = _write_user_rules(tmp_path, {"permissions": {"deny": {"x": 1}}})
    store = RuleStore(user_path=bad, project_reader=lambda cwd: None, manager=PermissionManager())
    with pytest.raises(RuleFileError):
        store.reload(_ctx(tmp_path))


# ---------------------------------------------------------------- 合并与会话


def test_same_layer_later_rule_overrides(tmp_path):
    user = _write_user_rules(
        tmp_path, {"permissions": {"allow": ["Read(//x.txt)"], "deny": ["Read(//x.txt)"]}}
    )
    store, manager = _store(tmp_path, user=user)
    assert [(rule.behavior) for rule in store.layers["user"]] == ["deny"]
    assert manager.check_read("Read", (), tmp_path / "x.txt", _tool_ctx(tmp_path)).denied


def test_session_rule_is_scoped_to_session(tmp_path):
    store, manager = _store(tmp_path)
    store.addSessionRule("a", PermissionRule("deny", "Read", "*"))
    a = manager.check_read("Read", (), tmp_path / "x.txt", _tool_ctx(tmp_path, "a"))
    b = manager.check_read("Read", (), tmp_path / "x.txt", _tool_ctx(tmp_path, "b"))
    assert a.denied
    assert b.allowed
    assert store.describe("a")["session"] == 1
    assert store.describe("b")["session"] == 0


def test_clear_session_removes_rules(tmp_path):
    store, manager = _store(tmp_path)
    store.addSessionRule("a", PermissionRule("deny", "Read", "*"))
    store.clearSession("a")
    assert manager.check_read("Read", (), tmp_path / "x.txt", _tool_ctx(tmp_path, "a")).allowed
    assert store.describe("a")["session"] == 0


def test_reload_keeps_session_rules(tmp_path):
    store, manager = _store(tmp_path)
    store.addSessionRule("a", PermissionRule("deny", "Read", "*"))
    store.reload(_ctx(tmp_path), session_id="a")
    assert store.describe("a")["session"] == 1
    assert manager.check_read("Read", (), tmp_path / "x.txt", _tool_ctx(tmp_path, "a")).denied


def test_base_rules_are_preserved(tmp_path):
    manager = PermissionManager(rules=[PermissionRule("deny", "Read", "secret/**")])
    store = RuleStore(
        user_path=tmp_path / "home" / "permissions.json",
        project_reader=lambda cwd: None,
        manager=manager,
    )
    store.reload(_ctx(tmp_path))
    assert any(rule.pattern == "secret/**" for rule in manager.rules)


def test_describe_counts(tmp_path):
    user = _write_user_rules(tmp_path, {"permissions": {"allow": ["Bash(ls)"]}})
    store, _ = _store(
        tmp_path,
        user=user,
        project={"permissions": {"deny": ["Read(//a)"]}},
        local={"permissions": {"ask": ["Write(//b)"]}},
        cli=["Read(//c)"],
    )
    assert store.describe() == {"user": 1, "project": 1, "local": 1, "cli": 1, "session": 0}
