"""把注册表里的工具暴露成 LangChain 工具；每次调用都经过 ToolDispatcher。"""
from __future__ import annotations

import uuid
from typing import Any, Callable, Sequence

from langchain_core.tools import BaseTool
from pydantic import BaseModel, Field, create_model

from .dispatcher import ToolDispatcher
from .lazy import load_schema
from .types import ToolContext, ToolDefinition, ToolUse

_JSON_TO_PY = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "array": list,
    "object": dict,
}


def args_model_from_schema(name: str, schema: dict) -> type[BaseModel]:
    """把工具 JSON Schema 的顶层属性转成 pydantic 模型（供 bind_tools 使用）。"""
    fields: dict[str, tuple] = {}
    required = set(schema.get("required") or [])
    for key, prop in (schema.get("properties") or {}).items():
        python_type = _JSON_TO_PY.get(prop.get("type"), Any)
        description = str(prop.get("description") or "")
        if key in required:
            fields[key] = (python_type, Field(..., description=description))
        else:
            if python_type is Any:
                fields[key] = (Any, Field(default=None, description=description))
            else:
                fields[key] = (python_type | None, Field(default=None, description=description))
    model = create_model(f"{name}Input", **fields)  # type: ignore[call-overload]
    return model


class DispatcherTool(BaseTool):
    """LangChain 适配器：真正的校验/权限/执行都在 dispatcher 里。"""

    name: str
    description: str = ""
    args_schema: type[BaseModel] | None = None
    tool_name: str = ""
    registry_tool_id: str = ""
    dispatcher: Any = None
    context_factory: Any = None

    def _run(self, **kwargs) -> Any:
        context: ToolContext = self.context_factory()
        tool_use = ToolUse(id=uuid.uuid4().hex, name=self.tool_name or self.name, input=kwargs)
        block = self.dispatcher.run(tool_use, context)
        if any(item.get("type") != "text" for item in block.content if isinstance(item, dict)):
            return block.content
        return block.text

    async def _arun(self, **kwargs) -> Any:
        return self._run(**kwargs)


def build_runtime_tools(
    dispatcher: ToolDispatcher,
    context_factory: Callable[[], ToolContext],
    definitions: Sequence[ToolDefinition] | None = None,
) -> list[BaseTool]:
    tools: list[BaseTool] = []
    for definition in definitions or dispatcher.registry.all():
        schema = load_schema(definition)
        tools.append(
            DispatcherTool(
                name=definition.name,
                description=schema.description,
                args_schema=args_model_from_schema(definition.name, schema.input_schema),
                tool_name=definition.name,
                registry_tool_id=definition.registry_tool_id,
                dispatcher=dispatcher,
                context_factory=context_factory,
            )
        )
    return tools
