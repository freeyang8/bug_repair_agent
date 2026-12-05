"""内置工具注册定义。"""
from __future__ import annotations

from shell_runtime.manager import ShellRuntime

from ..permissions import PermissionManager
from ..types import ToolDefinition
from ..tool_profile import profile_enabled
from .agent import TASK_TOOL_ID, build_task_tool_definition
from .edit import EDIT_TOOL_ID, build_definition as _build_edit
from .notebook import NOTEBOOK_TOOL_ID, build_notebook_definition
from .read import READ_TOOL_ID, build_definition as _build_read
from .search import GLOB_TOOL_ID, GREP_TOOL_ID, build_search_definitions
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
from .todo import TODO_TOOL_ID, TodoStore, build_todo_definition
from .write import WRITE_TOOL_ID, build_definition as _build_write

__all__ = [
    "BASH_TOOL_ID",
    "TASK_OUTPUT_TOOL_ID",
    "TASK_STOP_TOOL_ID",
    "TASK_TOOL_ID",
    "TASK_CREATE_TOOL_ID",
    "TASK_LIST_TOOL_ID",
    "TASK_GET_TOOL_ID",
    "TASK_UPDATE_TOOL_ID",
    "GLOB_TOOL_ID",
    "GREP_TOOL_ID",
    "NOTEBOOK_TOOL_ID",
    "TODO_TOOL_ID",
    "READ_TOOL_ID",
    "WRITE_TOOL_ID",
    "EDIT_TOOL_ID",
    "TaskBoard",
    "TodoStore",
    "build_builtin_definitions",
    "build_read_definition",
    "build_write_definition",
    "build_edit_definition",
    "build_shell_definitions",
    "build_task_definitions",
    "build_task_tool_definition",
    "build_search_definitions",
    "build_notebook_definition",
    "build_todo_definition",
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
    tool_profile: str | None = None,
    todo_store: TodoStore | None = None,
) -> list[ToolDefinition]:
    definitions = [
        build_read_definition(permissions),
        build_write_definition(permissions),
        build_edit_definition(permissions),
    ]
    if shell is not None:
        definitions.extend(build_shell_definitions(permissions, shell))
    # Task 排在任务板工具之前：派发子代理属于"这一轮怎么干"，任务板是记账
    definitions.append(build_task_tool_definition(permissions))
    definitions.extend(
        build_task_definitions(permissions, task_board or TaskBoard(), hooks)
    )
    if profile_enabled("search", tool_profile):
        definitions.extend(build_search_definitions(permissions))
    if profile_enabled("notebook", tool_profile):
        definitions.append(build_notebook_definition(permissions))
    if profile_enabled("todo", tool_profile):
        definitions.append(build_todo_definition(todo_store or TodoStore()))
    return definitions
