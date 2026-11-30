"""三个内置文件工具的注册定义。"""
from __future__ import annotations

from ..permissions import PermissionManager
from ..types import ToolDefinition
from .edit import EDIT_TOOL_ID, build_definition as _build_edit
from .read import READ_TOOL_ID, build_definition as _build_read
from .write import WRITE_TOOL_ID, build_definition as _build_write

__all__ = [
    "READ_TOOL_ID",
    "WRITE_TOOL_ID",
    "EDIT_TOOL_ID",
    "build_builtin_definitions",
    "build_read_definition",
    "build_write_definition",
    "build_edit_definition",
]


def build_read_definition(permissions: PermissionManager) -> ToolDefinition:
    return _build_read(permissions)


def build_write_definition(permissions: PermissionManager) -> ToolDefinition:
    return _build_write(permissions)


def build_edit_definition(permissions: PermissionManager) -> ToolDefinition:
    return _build_edit(permissions)


def build_builtin_definitions(permissions: PermissionManager) -> list[ToolDefinition]:
    return [
        build_read_definition(permissions),
        build_write_definition(permissions),
        build_edit_definition(permissions),
    ]
