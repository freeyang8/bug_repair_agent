"""运行时装配：注册表 + 发现 + 权限 + 钩子 + 调度器 + LangChain 适配。"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from agent_logging import context as log_context

from .agent_bridge import build_runtime_tools
from .builtin import TaskBoard, TodoStore, build_builtin_definitions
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
    workspace_manager: object | None = None
    shell: object | None = None
    rule_store: object | None = None
    task_board: TaskBoard | None = None
    todo_store: TodoStore | None = None
    _tools: list | None = field(default=None, repr=False)

    # ---------------------------------------------------------- 视图

    @property
    def definitions(self) -> list[ToolDefinition]:
        return self.registry.all()

    def context_for_call(self) -> ToolContext:
        """每次调用刷新 session/turn 与工作空间。

        有 Workspace Manager 时，cwd / 追加目录 / restricted / 权限模式 / block_* 一律以
        会话的工作空间快照为准；没有时退回 base_context（保持既有行为）。
        """
        current = log_context.currentContext()
        base = self.base_context
        session_id = base.session_id or current.session_id
        turn_id = base.turn_id or current.turn_id
        if self.workspace_manager is not None and session_id:
            from_workspace = self._context_from_workspace(str(session_id), turn_id)
            if from_workspace is not None:
                return from_workspace
        if session_id == base.session_id and turn_id == base.turn_id:
            return base
        return base.replace(session_id=session_id, turn_id=turn_id)

    def _context_from_workspace(self, session_id: str, turn_id: str | None) -> ToolContext | None:
        try:
            context = self.workspace_manager.context_for(session_id)
        except Exception:
            return None
        base = self.base_context
        return ToolContext(
            cwd=context.cwd,
            additional_working_directories=tuple(context.roots()[1:]),
            permission_mode=context.permissions.mode,
            restricted=context.restricted,
            session_id=session_id,
            turn_id=turn_id,
            features=base.features,
            saves_text_as_sent=base.saves_text_as_sent,
            original_cwd=context.original_cwd,
            trust_status=context.trust_status,
            block_reads_outside=context.permissions.block_file_tool_reads_outside_working_directories,
            block_writes_outside=context.permissions.block_writes_outside_working_directories,
            workspace=context,
            workspace_id=context.workspace_id,
            sandbox_mode=context.sandbox_mode,
            extra_writable_roots=tuple(context.extra_writable_roots),
        )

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
    rule_store=None,
    registry: ToolRegistry | None = None,
    register_builtins: bool = True,
    workspace_manager=None,
    shell_runtime=None,
    tool_profile: str | None = None,
) -> ToolRuntime:
    from shell_runtime import getShellRuntime

    permissions = PermissionManager(
        rules=rules,
        mode=permission_mode,
        restricted=restricted,
        content_policies=content_policies,
    )
    registry = registry or ToolRegistry()
    shell = shell_runtime if shell_runtime is not None else getShellRuntime()
    shell_enabled = bool(getattr(getattr(shell, "config", None), "enabled", True))
    hooks = HookManager()
    task_board = TaskBoard()
    todo_store = TodoStore()
    if register_builtins:
        for definition in build_builtin_definitions(
            permissions,
            shell if shell_enabled else None,
            hooks,
            task_board,
            tool_profile,
            todo_store,
        ):
            if definition.name not in registry:
                registry.register(definition)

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
    if rule_store is not None:
        rule_store.attach(permissions)
    return ToolRuntime(
        registry=registry,
        discovery=discovery,
        permissions=permissions,
        hooks=hooks,
        dispatcher=dispatcher,
        base_context=context,
        workspace_manager=workspace_manager,
        shell=shell,
        rule_store=rule_store,
        task_board=task_board,
        todo_store=todo_store,
    )
