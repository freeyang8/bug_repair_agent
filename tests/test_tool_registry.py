"""注册表与惰性 Schema：名称解析、冲突、启用门控、缓存与错误。"""
import pytest

from tool_runtime import ToolContext, ToolDefinition, ToolRegistry
from tool_runtime.errors import SchemaLoadError, ToolDisabled, ToolNotFound
from tool_runtime.lazy import load_schema, resolve_field, validate_against_schema


def make_definition(**overrides) -> ToolDefinition:
    data = dict(
        registry_tool_id="11111111-1111-1111-1111-111111111111",
        name="Demo",
        create=lambda context: object(),
        description="demo tool",
        input_schema={"type": "object", "properties": {"x": {"type": "string"}}},
        search_hint="demo",
    )
    data.update(overrides)
    return ToolDefinition(**data)


def test_register_and_resolve_name_alias_namespace(tmp_path):
    registry = ToolRegistry()
    definition = make_definition(aliases=("DemoAlias",), namespace="builtin")
    registry.register(definition)

    assert registry.get("Demo") is definition
    assert registry.get("demo") is definition  # 大小写不敏感
    assert registry.get("DemoAlias") is definition
    assert registry.get("builtin:Demo") is definition
    assert registry.get("other:Demo") is None
    assert registry.get("missing") is None
    assert registry.resolve("demo") is definition


def test_resolve_missing_raises(tmp_path):
    registry = ToolRegistry()
    with pytest.raises(ToolNotFound) as exc_info:
        registry.resolve("Nope")
    assert exc_info.value.code == "tool_not_found"
    assert exc_info.value.message == "No such tool available: Nope."


def test_registration_conflicts():
    registry = ToolRegistry()
    registry.register(make_definition(name="Read", aliases=("ReadFile",)))
    with pytest.raises(ValueError):
        registry.register(make_definition(name="Read", registry_tool_id="22222222-2222-2222-2222-222222222222"))
    with pytest.raises(ValueError):
        registry.register(make_definition(name="Other", aliases=("read",), registry_tool_id="33333333-3333-3333-3333-333333333333"))
    with pytest.raises(ValueError):
        registry.register(make_definition(name="Third", registry_tool_id="11111111-1111-1111-1111-111111111111"))


def test_invalid_name_rejected():
    registry = ToolRegistry()
    with pytest.raises(ValueError):
        registry.register(make_definition(name="1bad name"))
    with pytest.raises(ValueError):
        registry.register(make_definition(name="", registry_tool_id="44444444-4444-4444-4444-444444444444"))


def test_enabled_filtering_and_gate(tmp_path):
    context = ToolContext(cwd=tmp_path)
    registry = ToolRegistry()
    registry.register(make_definition(name="Always"))
    registry.register(
        make_definition(
            name="Gated",
            registry_tool_id="55555555-5555-5555-5555-555555555555",
            is_enabled=lambda ctx: "gated" in ctx.features,
        )
    )

    assert [item.name for item in registry.enabled(context)] == ["Always"]
    assert registry.resolve_enabled("Gated", context.replace(features=frozenset({"gated"}))).name == "Gated"

    with pytest.raises(ToolDisabled) as exc_info:
        registry.resolve_enabled("Gated", context)
    assert exc_info.value.code == "tool_disabled"
    assert "currently disabled" in exc_info.value.message


def test_unregister_removes_aliases():
    registry = ToolRegistry()
    registry.register(make_definition(name="Demo", aliases=("D",)))
    assert registry.unregister("Demo") is True
    assert registry.get("Demo") is None
    assert registry.get("D") is None
    assert registry.unregister("Demo") is False


def test_lazy_schema_cached():
    calls = {"description": 0, "schema": 0}

    def description():
        calls["description"] += 1
        return "lazy description"

    def schema():
        calls["schema"] += 1
        return {"type": "object", "properties": {}}

    definition = make_definition(description=description, input_schema=schema)
    first = load_schema(definition)
    second = load_schema(definition)
    assert first is second
    assert calls == {"description": 1, "schema": 1}
    assert first.description == "lazy description"


def test_lazy_schema_failure_is_explicit_and_not_cached():
    calls = {"n": 0}

    def broken():
        calls["n"] += 1
        raise RuntimeError("boom")

    definition = make_definition(input_schema=broken)
    with pytest.raises(SchemaLoadError) as exc_info:
        load_schema(definition)
    assert exc_info.value.code == "schema_load_error"
    assert "boom" in exc_info.value.message
    with pytest.raises(SchemaLoadError):
        load_schema(definition)
    assert calls["n"] == 2  # 失败不缓存，下次重试


def test_empty_input_schema_rejected():
    definition = make_definition(input_schema={})
    with pytest.raises(SchemaLoadError):
        load_schema(definition)


def test_resolve_field_supports_async_callable():
    import asyncio

    async def description():
        return "async description"

    definition = make_definition(description=description)
    assert resolve_field(definition, "description") == "async description"


def test_schema_validation_subset():
    schema = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "minLength": 1},
            "count": {"type": "integer", "minimum": 1, "maximum": 5},
            "mode": {"type": "string", "enum": ["a", "b"]},
            "flag": {"type": "boolean"},
        },
        "required": ["path"],
        "additionalProperties": False,
    }
    assert validate_against_schema(schema, {"path": "x"}) == []
    assert validate_against_schema(schema, {"path": "x", "count": 3, "mode": "a", "flag": True}) == []

    errors = validate_against_schema(schema, {})
    assert any("missing required field 'path'" in item for item in errors)

    errors = validate_against_schema(schema, {"path": "", "count": 9, "mode": "c", "extra": 1})
    assert any("shorter than 1" in item for item in errors)
    assert any("must be <= 5" in item for item in errors)
    assert any("must be one of" in item for item in errors)
    assert any("unexpected field 'extra'" in item for item in errors)

    errors = validate_against_schema(schema, {"path": "x", "count": True})
    assert any("expected integer" in item for item in errors)


def test_definition_flags_and_paths(tmp_path):
    definition = make_definition(rule_content_field="file_path")
    context = ToolContext(cwd=tmp_path)
    assert definition.path_for({"file_path": "a.txt"}, context).endswith("a.txt")
    assert definition.path_for({}, context) is None
    assert definition.observable_input({"file_path": "a.txt"}, context)["file_path"].startswith(str(tmp_path))
