"""权限规则文本语法：正反例、匹配边界、别名归一、往返一致。"""
import os
from pathlib import Path

import pytest

from tool_runtime import PermissionManager, PermissionRule, ToolContext
from tool_runtime.rule_store import (
    RuleParseError,
    formatRule,
    parseRule,
    parseRuleList,
    resolveCanonicalTool,
    suggestRule,
)

HOME = Path.home().as_posix()
IS_WINDOWS = os.name == "nt"


def _posix(text: str) -> str:
    return text.replace("\\", "/")


VALID = [
    # 工具名与别名
    ("Bash", "Bash", "*"),
    ("bash", "Bash", "*"),
    ("BASH", "Bash", "*"),
    ("Shell(ls)", "Bash", "ls"),
    ("KillShell(t-1)", "TaskStop", "t-1"),
    ("KillBash(t-1)", "TaskStop", "t-1"),
    ("TaskOutput(t-1)", "TaskOutput", "t-1"),
    # 命令：精确 / 前缀 / 通配符转义
    ("Bash(npm test)", "Bash", "npm test"),
    ("Bash(git log --oneline)", "Bash", "git log --oneline"),
    ("Bash(npm test:*)", "Bash", "npm test*"),
    ("Bash(rm -rf build:*)", "Bash", "rm -rf build*"),
    ("Bash(echo *)", "Bash", "echo [*]"),
    ("Bash(a?b)", "Bash", "a[?]b"),
    ("Bash(x[1])", "Bash", "x[[]1[]]"),
    ("Bash(a]b)", "Bash", "a[]]b"),
    ("Bash()", "Bash", "*"),
    ("Bash(ls -la | grep x)", "Bash", "ls -la | grep x"),
    # 路径：相对工作根 / home / 绝对
    ("Read", "Read", "*"),
    ("Read(//src/**)", "Read", "src/**"),
    ("Read(//**/*.py)", "Read", "**/*.py"),
    ("Write(//a/b)", "Write", "a/b"),
    ("Read(C:/work/app/**)", "Read", "C:/work/app/**"),
    ("Read(C:\\work\\app\\**)", "Read", "C:/work/app/**"),
    ("Write(a.txt)", "Write", "a.txt"),
    # 未知工具保留
    ("Foo(bar)", "Foo", "bar"),
    # 首尾空白
    ("  Bash(ls)  ", "Bash", "ls"),
]


@pytest.mark.parametrize("text,tool,pattern", VALID)
def test_parse_valid(text, tool, pattern):
    rule = parseRule(text)
    assert rule.tool == tool
    assert rule.pattern == pattern
    assert rule.source == "config"


def test_parse_home_rule():
    rule = parseRule("Edit(~/.config/app.json)")
    assert rule.tool == "Edit"
    assert rule.pattern == _posix(str(Path(HOME) / ".config/app.json"))


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "(",
        "Bash(",
        "Bash)",
        "Bash(a)b",
        "Bash(a(b))",
        "(x)",
        "Bash((x)",
        "123(x)",
        "Bash|rm",
        "Bash(a",
        "Read(//a/b",
        "Bash:a",
        "*()",
        "Bash(a)(",
        ")(",
        "Bash(a))",
    ],
)
def test_parse_invalid(text):
    with pytest.raises(RuleParseError):
        parseRule(text)


def test_behavior_and_source_are_recorded():
    rule = parseRule("Bash(rm:*)", behavior="deny", source="cli")
    assert rule.behavior == "deny"
    assert rule.source == "cli"


def test_invalid_behavior_rejected():
    with pytest.raises(ValueError):
        parseRule("Bash", behavior="maybe")


def test_alias_resolution():
    assert resolveCanonicalTool("KillShell") == "TaskStop"
    assert resolveCanonicalTool("shell") == "Bash"
    assert resolveCanonicalTool("read") == "Read"
    assert resolveCanonicalTool("SomeFutureTool") == "SomeFutureTool"


ROUND_TRIP = [
    "Bash",
    "Bash(ls)",
    "Bash(npm test)",
    "Bash(npm test:*)",
    "Bash(echo *)",
    "Bash(a?b)",
    "Bash(x[1])",
    "Bash(a]b)",
    "Read",
    "Read(//src/**)",
    "Read(//**/*.py)",
    "Edit(~/.config/app.json)",
    "Read(C:/work/app/**)",
    "TaskOutput(t-1)",
    "TaskStop(t-1)",
    "Foo(bar)",
]


@pytest.mark.parametrize("text", ROUND_TRIP)
def test_format_round_trip(text):
    assert formatRule(parseRule(text)) == text


def test_format_normalizes_alias():
    assert formatRule(parseRule("KillShell(t-1)")) == "TaskStop(t-1)"
    assert formatRule(parseRule("Shell(ls)")) == "Bash(ls)"


def test_parse_rule_list_skips_bad_entries():
    rules, errors = parseRuleList(["Bash(ls)", "Bash(", "Read(//a)"], behavior="deny")
    assert [rule.tool for rule in rules] == ["Bash", "Read"]
    assert errors[0]["text"] == "Bash("
    assert len(errors) == 1


def test_str_is_compact():
    assert str(PermissionRule("deny", "Bash", "npm test*")) == "Bash(npm test*)"
    assert str(PermissionRule("allow", "Read", "*")) == "Read"


# ---------------------------------------------------------------- 匹配边界


def _ctx(tmp_path, **kwargs):
    return ToolContext(cwd=tmp_path, **kwargs)


def test_exact_command_rule_does_not_match_with_args(tmp_path):
    manager = PermissionManager(rules=[parseRule("Bash(npm test)")])
    exact = manager.check_command("Bash", ("Shell",), "npm test", _ctx(tmp_path))
    assert exact.allowed and exact.reason == "allow_rule"
    with_args = manager.check_command("Bash", ("Shell",), "npm test --watch", _ctx(tmp_path))
    assert with_args.reason != "allow_rule"


def test_prefix_command_rule_matches_with_args(tmp_path):
    manager = PermissionManager(rules=[parseRule("Bash(npm test:*)")])
    for command in ("npm test", "npm test --watch"):
        result = manager.check_command("Bash", ("Shell",), command, _ctx(tmp_path))
        assert result.allowed and result.reason == "allow_rule"


def test_path_rule_relative_to_working_root(tmp_path):
    manager = PermissionManager(rules=[parseRule("Read(//secrets/**)", behavior="deny")])
    secret = tmp_path / "secrets" / "a.txt"
    secret.parent.mkdir()
    assert manager.check_read("Read", (), secret, _ctx(tmp_path)).denied
    assert not manager.check_read("Read", (), tmp_path / "public.txt", _ctx(tmp_path)).denied


def test_absolute_path_rule(tmp_path):
    pattern = parseRule(f"Read({tmp_path.as_posix()}/secrets/**)", behavior="deny")
    manager = PermissionManager(rules=[pattern])
    secret = tmp_path / "secrets" / "a.txt"
    secret.parent.mkdir()
    assert manager.check_read("Read", (), secret, _ctx(tmp_path)).denied


def test_unknown_tool_rule_is_kept():
    rule = parseRule("FutureTool(x)")
    assert rule.tool == "FutureTool"
    assert rule.pattern == "x"


# ---------------------------------------------------------------- 建议规则


def test_suggest_bash_prefix_rule(tmp_path):
    context = _ctx(tmp_path)
    suggestion = suggestRule("Bash", {"command": "head -n 5 a.txt"}, context)
    assert suggestion == ("Bash(head -n 5 a.txt:*)",)
    assert parseRule(suggestion[0]).pattern == "head -n 5 a.txt*"


def test_suggest_skips_chained_commands(tmp_path):
    assert suggestRule("Bash", {"command": "ls; rm -rf build"}, _ctx(tmp_path)) == ()


def test_suggest_file_rule_uses_absolute_path(tmp_path):
    outside = tmp_path.parent / "outside.txt"
    suggestion = suggestRule("Write", {"file_path": str(outside)}, _ctx(tmp_path))
    assert len(suggestion) == 1
    parsed = parseRule(suggestion[0])
    assert parsed.tool == "Write"
    assert parsed.pattern == outside.as_posix()
