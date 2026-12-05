"""工具发现：检索、精确选择、引用门控、预算、曝光。"""
import pytest

from tool_runtime import (
    PermissionManager,
    ToolContext,
    ToolDefinition,
    ToolDiscovery,
    ToolRegistry,
    build_builtin_definitions,
    build_default_runtime,
)
from tool_runtime.errors import ToolDisabled, ToolNotFound


def _runtime(tmp_path, **kwargs):
    return build_default_runtime(cwd=tmp_path, **kwargs)


def test_search_keywords_rank_read_first(tmp_path):
    runtime = _runtime(tmp_path)
    result = runtime.search("read files images pdfs")
    assert result.references
    assert result.references[0].name == "Read"
    assert result.total >= 1
    assert result.chars > 0


def test_search_chinese_description(tmp_path):
    runtime = _runtime(tmp_path)
    names = [ref.name for ref in runtime.search("读取文件").references]
    assert "Read" in names


def test_search_select_exact(tmp_path):
    runtime = _runtime(tmp_path)
    assert runtime.search("select:Read").references[0].name == "Read"
    assert runtime.search("select:edit").references[0].name == "Edit"
    # 模糊匹配不能当作精确选择
    assert runtime.search("select:rea").references == []


def test_search_unknown_returns_empty(tmp_path):
    runtime = _runtime(tmp_path)
    result = runtime.search("database migration")
    assert result.references == []
    assert result.total == 0


def test_reference_roundtrip(tmp_path):
    runtime = _runtime(tmp_path)
    reference = runtime.search("select:Write").references[0]
    definition = runtime.discovery.resolve_reference(reference.to_dict(), runtime.base_context)
    assert definition.name == "Write"
    assert definition.registry_tool_id == reference.registry_tool_id


def test_disabled_tool_not_searchable_and_reference_blocked(tmp_path):
    registry = ToolRegistry()
    permissions = PermissionManager()
    for definition in build_builtin_definitions(permissions):
        registry.register(definition)
    gated = registry.register(
        ToolDefinition(
            registry_tool_id="99999999-9999-9999-9999-999999999999",
            name="GatedTool",
            create=lambda context: None,
            description="gated demo tool",
            input_schema={"type": "object", "properties": {}},
            search_hint="gated demo",
            is_enabled=lambda context: False,
        )
    )
    discovery = ToolDiscovery(registry)
    context = ToolContext(cwd=tmp_path)

    result = discovery.search("gated", context)
    assert result.references == []
    assert result.disabled_matches >= 1

    with pytest.raises(ToolDisabled):
        discovery.resolve_reference(
            {"name": "GatedTool", "registry_tool_id": gated.registry_tool_id}, context
        )
    with pytest.raises(ToolDisabled):
        discovery.select("GatedTool", context)


def test_select_missing_raises(tmp_path):
    runtime = _runtime(tmp_path)
    with pytest.raises(ToolNotFound):
        runtime.discovery.select("Nope", runtime.base_context)


def test_search_budget_is_enforced(tmp_path):
    runtime = _runtime(tmp_path)
    result = runtime.search("files", budget_chars=1)
    assert result.references == []
    assert result.truncated is True


def test_search_limit(tmp_path):
    runtime = _runtime(tmp_path)
    result = runtime.search("file", limit=1)
    assert len(result.references) == 1
    assert result.total >= 2


def test_expose_all_tools_within_budget(tmp_path):
    runtime = _runtime(tmp_path)
    exposure = runtime.expose()
    assert exposure.names == [
        "Read",
        "Write",
        "Edit",
        "Bash",
        "TaskOutput",
        "TaskStop",
        "Task",
        "TaskCreate",
        "TaskGet",
        "TaskList",
        "TaskUpdate",
    ]
    assert exposure.skipped == []
    assert exposure.chars <= exposure.budget_chars


def test_expose_respects_budget(tmp_path):
    runtime = _runtime(tmp_path)
    exposure = runtime.expose(budget_chars=10)
    assert len(exposure.definitions) == 1  # 至少暴露一个，其余进 skipped
    assert len(exposure.skipped) == 10


def test_expose_skips_disabled(tmp_path):
    runtime = _runtime(tmp_path)
    registry = runtime.registry
    registry.register(
        ToolDefinition(
            registry_tool_id="88888888-8888-8888-8888-888888888888",
            name="OffTool",
            create=lambda context: None,
            description="off",
            input_schema={"type": "object", "properties": {}},
            is_enabled=lambda context: False,
        )
    )
    exposure = runtime.discovery.expose(runtime.base_context)
    assert "OffTool" not in exposure.names


def test_search_hint_matching(tmp_path):
    runtime = _runtime(tmp_path)
    names = [ref.name for ref in runtime.search("notebooks").references]
    assert names[0] == "Read"
