"""TodoWrite：旧版会话 checklist（无 ID/依赖/owner），与 Task 任务板并存。"""
from __future__ import annotations

import threading

from ..types import (
    PermissionResult,
    ToolContext,
    ToolDefinition,
    ToolResult,
    ToolUse,
    ValidationResult,
)
from .common import BaseToolInstance

TODO_TOOL_ID = "builtin.todo.write"
TODO_STATUSES = ("pending", "in_progress", "completed")

TODO_DESCRIPTION = (
    "Replace the session todo checklist. 旧版 checklist：传完整 todos 数组，每项 "
    "content/status/activeForm；没有 ID、依赖和 owner。"
)

TODO_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "todos": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "content": {"type": "string"},
                    "status": {"type": "string", "enum": list(TODO_STATUSES)},
                    "activeForm": {"type": "string"},
                },
                "required": ["content", "status"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["todos"],
    "additionalProperties": False,
}


class TodoStore:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._items: dict[str, list[dict]] = {}

    @staticmethod
    def _session(session_id: str | None) -> str:
        return str(session_id or "default")

    def get(self, session_id: str | None) -> list[dict]:
        with self._lock:
            return [dict(item) for item in self._items.get(self._session(session_id), [])]

    def replace(self, session_id: str | None, todos: list[dict]) -> list[dict]:
        cleaned = [
            {
                "content": str(item.get("content") or ""),
                "status": str(item.get("status") or "pending"),
                "activeForm": str(item.get("activeForm") or ""),
            }
            for item in todos
        ]
        with self._lock:
            self._items[self._session(session_id)] = cleaned
            return [dict(item) for item in cleaned]

    def reset(self) -> None:
        with self._lock:
            self._items.clear()


class TodoWriteInstance(BaseToolInstance):
    def __init__(self, definition, context, store: TodoStore) -> None:
        super().__init__(definition, context)
        self.store = store

    def validate_input(self, payload: dict, context: ToolContext) -> ValidationResult:
        todos = payload.get("todos")
        if not isinstance(todos, list):
            return ValidationResult.failure("validation_error", "todos must be an array.")
        for index, item in enumerate(todos):
            if not isinstance(item, dict):
                return ValidationResult.failure(
                    "validation_error", f"todos[{index}] must be an object."
                )
            if not str(item.get("content") or "").strip():
                return ValidationResult.failure(
                    "validation_error", f"todos[{index}].content is required."
                )
            if item.get("status") not in TODO_STATUSES:
                return ValidationResult.failure(
                    "validation_error",
                    f"todos[{index}].status must be one of {', '.join(TODO_STATUSES)}.",
                )
        return ValidationResult.success()

    def check_permissions(
        self, payload: dict, context: ToolContext, tool_use: ToolUse
    ) -> PermissionResult:
        return PermissionResult.allow(reason="todo_write")

    def call(self, payload: dict, context: ToolContext, parent_message=None) -> ToolResult:
        todos = self.store.replace(context.session_id, list(payload.get("todos") or []))
        return ToolResult.ok({"todos": todos, "count": len(todos)})


def build_todo_definition(store: TodoStore) -> ToolDefinition:
    definition = ToolDefinition(
        registry_tool_id=TODO_TOOL_ID,
        name="TodoWrite",
        aliases=(),
        source="builtin",
        namespace="builtin",
        rule_content_field="",
        search_hint="session todo checklist",
        description=lambda: TODO_DESCRIPTION,
        prompt=lambda: "Use for a lightweight session checklist; use Task* for dependencies/owners.",
        input_schema=lambda: TODO_INPUT_SCHEMA,
        is_enabled=lambda context: True,
        is_read_only=lambda payload=None: False,
        is_concurrency_safe=lambda payload=None: False,
        max_result_size_chars=30_000,
        backgrounding="never",
        remote_execution=False,
        priority=12,
        create=lambda context: TodoWriteInstance(definition, context, store),
    )
    return definition
