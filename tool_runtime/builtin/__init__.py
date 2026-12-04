"""内置工具注册定义。"""
from __future__ import annotations

from shell_runtime.manager import ShellRuntime

from ..permissions import PermissionManager
from ..types import ToolDefinition
from .edit import EDIT_TOOL_ID, build_definition as _build_edit
from .read import READ_TOOL_ID, build_definition as _build_read
from .shell import (
    BASH_TOOL_ID,
    TASK_OUTPUT_TOOL_ID,
    TASK_STOP_TOOL_ID,
    build_shell_definitions,
)
from .tasks import (
    TASK_CREATE_TOOL_ID,
    TASK_GET_TOOL_ID,
    TASK_LIST_TOOL_ID,
    TASK_UPDATE_TOOL_ID,
    TaskBoard,
    build_task_definitions,
)
from .write import WRITE_TOOL_ID, build_definition as _build_write

__all__ = [
    "BASH_TOOL_ID",
    "TASK_OUTPUT_TOOL_ID",
    "TASK_STOP_TOOL_ID",
    "TASK_CREATE_TOOL_ID",
    "TASK_LIST_TOOL_ID",
    "TASK_GET_TOOL_ID",
    "TASK_UPDATE_TOOL_ID",
    "READ_TOOL_ID",
    "WRITE_TOOL_ID",
    "EDIT_TOOL_ID",
    "TaskBoard",
    "build_builtin_definitions",
    "build_read_definition",
    "build_write_definition",
    "build_edit_definition",
    "build_shell_definitions",
    "build_task_definitions",
]


def build_read_definition(permissions: PermissionManager) -> ToolDefinition:
    return _build_read(permissions)


def build_write_definition(permissions: PermissionManager) -> ToolDefinition:
    return _build_write(permissions)


def build_edit_definition(permissions: PermissionManager) -> ToolDefinition:
    return _build_edit(permissions)


def build_builtin_definitions(
    permissions: PermissionManager,
    shell: ShellRuntime | None = None,
    hooks=None,
    task_board: TaskBoard | None = None,
) -> list[ToolDefinition]:
    definitions = [
        build_read_definition(permissions),
        build_write_definition(permissions),
        build_edit_definition(permissions),
    ]
    if shell is not None:
        definitions.extend(build_shell_definitions(permissions, shell))
    definitions.extend(
        build_task_definitions(permissions, task_board or TaskBoard(), hooks)
    )
    return definitions
