"""惰性 Schema：description/prompt/inputSchema/outputSchema 按需生成并缓存。"""
from __future__ import annotations

import re
from typing import Any

from .errors import SchemaLoadError
from .registry import maybe_await
from .types import LoadedSchema, ToolDefinition

_FIELD_CACHE = "field:"
_LOADED_CACHE = "loaded_schema"

_TYPE_MAP = {
    "object": dict,
    "array": list,
    "string": str,
    "boolean": bool,
    "integer": int,
    "number": (int, float),
    "null": type(None),
}


def resolve_field(definition: ToolDefinition, field_name: str) -> Any:
    """普通值直接用；可调用对象调用一次并缓存；失败抛 SchemaLoadError。"""
    cache_key = f"{_FIELD_CACHE}{field_name}"
    if cache_key in definition._cache:
        return definition._cache[cache_key]

    value = getattr(definition, field_name)
    if callable(value):
        try:
            value = maybe_await(value())
        except Exception as exc:  # noqa: BLE001 - 统一转成 SchemaLoadError
            raise SchemaLoadError(definition.name, f"{field_name} failed: {exc}") from exc
    definition._cache[cache_key] = value
    return value


def load_schema(definition: ToolDefinition, *, use_cache: bool = True) -> LoadedSchema:
    if use_cache and _LOADED_CACHE in definition._cache:
        return definition._cache[_LOADED_CACHE]

    description = resolve_field(definition, "description") or ""
    if not isinstance(description, str):
        raise SchemaLoadError(definition.name, "description must be a string")

    prompt = resolve_field(definition, "prompt") if definition.prompt is not None else None
    if prompt is not None and not isinstance(prompt, str):
        raise SchemaLoadError(definition.name, "prompt must be a string")

    input_schema = resolve_field(definition, "input_schema")
    if not isinstance(input_schema, dict) or not input_schema:
        raise SchemaLoadError(definition.name, "inputSchema is empty or not an object")

    output_schema = (
        resolve_field(definition, "output_schema") if definition.output_schema is not None else None
    )
    if output_schema is not None and not isinstance(output_schema, dict):
        raise SchemaLoadError(definition.name, "outputSchema must be an object")

    loaded = LoadedSchema(
        description=description,
        prompt=prompt,
        input_schema=input_schema,
        output_schema=output_schema,
    )
    if use_cache:
        definition._cache[_LOADED_CACHE] = loaded
    return loaded


def invalidate(definition: ToolDefinition) -> None:
    definition.clear_cache()


# ---------------------------------------------------------------- 最小 JSON Schema 校验


def _type_of(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _matches_type(value, expected: str) -> bool:
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    python_type = _TYPE_MAP.get(expected)
    if python_type is None:
        return True
    return isinstance(value, python_type)


def validate_against_schema(schema: dict, payload: Any, path: str = "$") -> list[str]:
    """够用的 JSON Schema 子集校验：type/required/properties/enum/上下界/pattern/items。"""
    errors: list[str] = []
    if not isinstance(schema, dict):
        return errors

    expected = schema.get("type")
    if isinstance(expected, list):
        if not any(_matches_type(payload, item) for item in expected):
            errors.append(f"{path}: expected one of {expected}, got {_type_of(payload)}")
            return errors
    elif expected and not _matches_type(payload, expected):
        errors.append(f"{path}: expected {expected}, got {_type_of(payload)}")
        return errors

    enum = schema.get("enum")
    if enum is not None and payload not in enum:
        errors.append(f"{path}: must be one of {enum}")

    if isinstance(payload, str):
        if "minLength" in schema and len(payload) < int(schema["minLength"]):
            errors.append(f"{path}: shorter than {schema['minLength']} characters")
        if "maxLength" in schema and len(payload) > int(schema["maxLength"]):
            errors.append(f"{path}: longer than {schema['maxLength']} characters")
        pattern = schema.get("pattern")
        if pattern and re.search(pattern, payload) is None:
            errors.append(f"{path}: does not match pattern {pattern}")

    if isinstance(payload, (int, float)) and not isinstance(payload, bool):
        if "minimum" in schema and payload < schema["minimum"]:
            errors.append(f"{path}: must be >= {schema['minimum']}")
        if "maximum" in schema and payload > schema["maximum"]:
            errors.append(f"{path}: must be <= {schema['maximum']}")

    if isinstance(payload, dict):
        for required in schema.get("required") or []:
            if required not in payload:
                errors.append(f"{path}: missing required field {required!r}")
        properties = schema.get("properties") or {}
        for key, value in payload.items():
            if key in properties:
                errors.extend(validate_against_schema(properties[key], value, f"{path}.{key}"))
            elif schema.get("additionalProperties") is False:
                errors.append(f"{path}: unexpected field {key!r}")

    if isinstance(payload, list) and isinstance(schema.get("items"), dict):
        for index, item in enumerate(payload):
            errors.extend(validate_against_schema(schema["items"], item, f"{path}[{index}]"))

    return errors
