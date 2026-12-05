"""子代理类型注册表：内置三类型的字段与未知类型的报错口径。"""
from __future__ import annotations

import pytest

from subagent_runtime import (
    BUILTIN_TYPES,
    MAX_SUBAGENT_DEPTH,
    SubagentType,
    SubagentTypeError,
    SubagentTypeRegistry,
    getSubagentType,
)


def test_builtin_types_have_expected_contract():
    registry = SubagentTypeRegistry()
    assert registry.names() == ("general-purpose", "explore", "plan")

    general = registry.get("general-purpose")
    assert general.tool_names is None  # 全部工具，含 Task
    assert general.max_turns == 50
    assert general.can_nest is True

    explore = registry.get("explore")
    assert explore.tool_names == ("Read", "Glob", "Grep", "TaskOutput")
    assert explore.max_turns == 30
    assert explore.can_nest is False

    plan = registry.get("plan")
    assert plan.tool_names == explore.tool_names
    assert plan.max_turns == 20
    assert plan.can_nest is False

    for item in BUILTIN_TYPES:
        assert item.system_prompt.strip()
        assert "报告" in item.system_prompt


def test_type_lookup_is_case_insensitive():
    assert getSubagentType("Explore").name == "explore"
    assert "PLAN" in SubagentTypeRegistry()


def test_unknown_type_raises_with_available_names():
    with pytest.raises(SubagentTypeError) as error:
        getSubagentType("teammate")
    assert error.value.code == "unknown_subagent_type"
    assert "general-purpose" in error.value.message


def test_duplicate_and_invalid_types_rejected():
    registry = SubagentTypeRegistry()
    with pytest.raises(SubagentTypeError):
        registry.register(BUILTIN_TYPES[0])

    with pytest.raises(SubagentTypeError):
        SubagentType(
            name="",
            description="",
            system_prompt="x",
            tool_names=None,
            max_turns=1,
            can_nest=False,
        )
    with pytest.raises(SubagentTypeError):
        SubagentType(
            name="zero",
            description="",
            system_prompt="x",
            tool_names=None,
            max_turns=0,
            can_nest=False,
        )


def test_max_depth_is_two():
    assert MAX_SUBAGENT_DEPTH == 2
