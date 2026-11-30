"""工具注册表：统一注册、名称/别名解析、启用过滤、注册冲突检查。"""
from __future__ import annotations

import inspect
import re
import threading
from typing import Any, Iterable

from .errors import ToolDisabled, ToolNotFound
from .types import ToolContext, ToolDefinition

_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")


def maybe_await(value):
    """同步优先；拿到 awaitable 时用 asyncio 跑掉（兼容异步 isEnabled/Schema）。"""
    if inspect.isawaitable(value):
        import asyncio

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(value)
        raise RuntimeError("async tool field cannot be resolved inside a running event loop")
    return value


class ToolRegistry:
    """Registered ≠ Enabled ≠ Exposed：这里只管注册与解析。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._by_id: dict[str, ToolDefinition] = {}
        self._by_name: dict[str, ToolDefinition] = {}
        self._definitions: list[ToolDefinition] = []
        self._version = 0

    # ---------------------------------------------------------- 注册

    def register(self, definition: ToolDefinition) -> ToolDefinition:
        if not isinstance(definition, ToolDefinition):
            raise TypeError("register() expects a ToolDefinition")
        name = definition.name.strip()
        if not _NAME_RE.match(name):
            raise ValueError(f"invalid tool name: {definition.name!r}")
        if definition.registry_tool_id in self._by_id:
            raise ValueError(f"duplicate registryToolId: {definition.registry_tool_id}")

        with self._lock:
            for incoming in (name, *definition.aliases):
                key = incoming.strip().lower()
                if not key:
                    raise ValueError(f"empty alias on tool {name}")
                if key in self._by_name:
                    raise ValueError(
                        f"tool name/alias conflict: {incoming!r} already registered by "
                        f"{self._by_name[key].name!r}"
                    )
            definition.name = name
            self._by_id[definition.registry_tool_id] = definition
            self._definitions.append(definition)
            for key in (name, *definition.aliases):
                self._by_name[key.strip().lower()] = definition
            self._version += 1
        return definition

    def unregister(self, name: str) -> bool:
        with self._lock:
            definition = self.get(name)
            if definition is None:
                return False
            self._definitions.remove(definition)
            self._by_id.pop(definition.registry_tool_id, None)
            for key in [
                key
                for key, value in self._by_name.items()
                if value is definition
            ]:
                self._by_name.pop(key, None)
            self._version += 1
        return True

    def clear(self) -> None:
        with self._lock:
            self._by_id.clear()
            self._by_name.clear()
            self._definitions.clear()
            self._version += 1

    # ---------------------------------------------------------- 解析

    def get(self, name: str | None) -> ToolDefinition | None:
        """规范名 → 别名 → namespace:name，大小写不敏感。"""
        if not name:
            return None
        key = str(name).strip()
        if not key:
            return None
        with self._lock:
            direct = self._by_name.get(key.lower())
            if direct is not None:
                return direct
            if ":" in key:
                namespace, _, rest = key.partition(":")
                candidate = self._by_name.get(rest.strip().lower())
                if candidate is not None and candidate.namespace == namespace.strip().lower():
                    return candidate
        return None

    def resolve(self, name: str | None) -> ToolDefinition:
        definition = self.get(name)
        if definition is None:
            raise ToolNotFound(str(name))
        return definition

    def by_id(self, registry_tool_id: str) -> ToolDefinition | None:
        with self._lock:
            return self._by_id.get(str(registry_tool_id))

    def all(self) -> list[ToolDefinition]:
        with self._lock:
            return list(self._definitions)

    def names(self) -> list[str]:
        return [definition.name for definition in self.all()]

    # ---------------------------------------------------------- 启用状态

    def is_enabled(self, definition: ToolDefinition, context: ToolContext) -> bool:
        try:
            return bool(maybe_await(definition.is_enabled(context)))
        except Exception:
            return False

    def enabled(self, context: ToolContext) -> list[ToolDefinition]:
        return [definition for definition in self.all() if self.is_enabled(definition, context)]

    def resolve_enabled(self, name: str, context: ToolContext) -> ToolDefinition:
        definition = self.resolve(name)
        if not self.is_enabled(definition, context):
            raise ToolDisabled(definition.name)
        return definition

    # ---------------------------------------------------------- 其它

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    def __len__(self) -> int:
        return len(self._definitions)

    def __contains__(self, name: object) -> bool:
        return self.get(str(name)) is not None

    def __iter__(self) -> Iterable[ToolDefinition]:
        return iter(self.all())
