"""运行时装配：注册表 + 发现 + 权限 + 钩子 + 调度器 + LangChain 适配。"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from agent_logging import context as log_context

from .agent_bridge import build_runtime_tools
from .builtin import build_builtin_definitions
from .discovery import ToolDiscovery
from .dispatcher import ToolDispatcher
from .hooks import HookManager
from .permissions import PermissionManager
from .registry import ToolRegistry
from .results import ResultManager
from .types import ExposureResult, ToolContext, ToolDefinition

PROJECT_ROOT = Path(__file__).resolve().parent.parent


@dataclass
class ToolRuntime:
    registry: ToolRegistry
    discovery: ToolDiscovery
    permissions: PermissionManager
    hooks: HookManager
    dispatcher: ToolDispatcher
    base_context: ToolContext
    _tools: list | None = field(default=None, repr=False)

    # ---------------------------------------------------------- 视图

    @property
    def definitions(self) -> list[ToolDefinition]:
        return self.registry.all()

    def context_for_call(self) -> ToolContext:
        """每次调用刷新 session/turn：日志上下文由外层 turnScope 提供。"""
        current = log_context.currentContext()
        base = self.base_context
        session_id = base.session_id or current.session_id
        turn_id = base.turn_id or current.turn_id
        if session_id == base.session_id and turn_id == base.turn_id:
            return base
        return base.replace(session_id=session_id, turn_id=turn_id)

    @property
    def tools(self) -> list:
        if self._tools is None:
            self._tools = build_runtime_tools(self.dispatcher, self.context_for_call)
        return self._tools

    def expose(self, context: ToolContext | None = None, **kwargs) -> ExposureResult:
        return self.discovery.expose(context or self.base_context, **kwargs)

    def search(self, query: str, context: ToolContext | None = None, **kwargs):
        return self.discovery.search(query, context or self.base_context, **kwargs)

    def describe(self) -> dict:
        exposure = self.expose()
        tools = []
        for definition in self.definitions:
            tools.append(
                {
                    "name": definition.name,
                    "registry_tool_id": definition.registry_tool_id,
                    "aliases": list(definition.aliases),
                    "source": definition.source,
                    "namespace": definition.namespace,
                    "read_only": bool(definition.is_read_only({})),
                    "concurrency_safe": bool(definition.is_concurrency_safe({})),
                    "max_result_size_chars": definition.max_result_size_chars,
                    "backgrounding": definition.backgrounding,
                    "remote_execution": definition.remote_execution,
                    "exposed": definition.name in exposure.names,
                }
            )
        return {
            "tools": tools,
            "registered": len(self.definitions),
            "enabled": len(self.registry.enabled(self.base_context)),
            "exposed": exposure.names,
            "exposure_chars": exposure.chars,
            "exposure_budget": exposure.budget_chars,
        }


def build_default_runtime(
    *,
    cwd=None,
    session_id: str | None = None,
    permission_mode: str = "acceptEdits",
    restricted: bool = False,
    features: Sequence[str] = (),
    additional_working_directories: Sequence = (),
    rules: Sequence = (),
    content_policies: Sequence = (),
    approval=None,
    registry: ToolRegistry | None = None,
    register_builtins: bool = True,
) -> ToolRuntime:
    permissions = PermissionManager(
        rules=rules,
        mode=permission_mode,
        restricted=restricted,
        content_policies=content_policies,
    )
    registry = registry or ToolRegistry()
    if register_builtins:
        for definition in build_builtin_definitions(permissions):
            if definition.name not in registry:
                registry.register(definition)

    hooks = HookManager()
    discovery = ToolDiscovery(registry)
    dispatcher = ToolDispatcher(
        registry,
        discovery=discovery,
        permissions=permissions,
        hooks=hooks,
        approval=approval,
        results=ResultManager(),
    )
    context = ToolContext(
        cwd=Path(cwd or PROJECT_ROOT),
        additional_working_directories=tuple(additional_working_directories),
        permission_mode=permission_mode,
        restricted=restricted,
        session_id=session_id,
        features=frozenset(features),
    )
    return ToolRuntime(
        registry=registry,
        discovery=discovery,
        permissions=permissions,
        hooks=hooks,
        dispatcher=dispatcher,
        base_context=context,
    )
