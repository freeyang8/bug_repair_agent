"""任务板工具：TaskCreate / TaskList / TaskGet / TaskUpdate。

任务按 session 隔离，保存在进程内；状态变更由 TaskUpdate 统一收口。
`TaskUpdate(status="completed")` 之前会先跑 TaskCompleted hook，hook 不通过时不写状态。
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any

from ..types import (
    PermissionResult,
    ToolContext,
    ToolDefinition,
    ToolResult,
    ToolUse,
    ValidationResult,
)
from .common import BaseToolInstance

TASK_STATUSES = ("pending", "in_progress", "completed")

TASK_CREATE_TOOL_ID = "builtin.task.create"
TASK_LIST_TOOL_ID = "builtin.task.list"
TASK_GET_TOOL_ID = "builtin.task.get"
TASK_UPDATE_TOOL_ID = "builtin.task.update"

TASK_CREATE_DESCRIPTION = (
    "Create a task on the session task board. 创建任务；subject 必填，blockedBy 引用已有任务 ID。"
)
TASK_LIST_DESCRIPTION = "List tasks on the session task board. 列出当前会话的任务。"
TASK_GET_DESCRIPTION = "Get one task by taskId. 读取单个任务详情。"
TASK_UPDATE_DESCRIPTION = (
    "Update a task's status/owner/blockedBy. 标记 in_progress/completed、设置 owner、维护依赖；"
    "completed 前会运行 TaskCompleted hook。"
)

TASK_CREATE_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "subject": {"type": "string", "description": "Short task title."},
        "description": {"type": "string", "description": "Detailed task description."},
        "blockedBy": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Task IDs that must be completed before this task can start.",
        },
        "owner": {"type": "string", "description": "Optional task owner."},
    },
    "required": ["subject"],
    "additionalProperties": False,
}

TASK_LIST_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {
            "type": "string",
            "enum": list(TASK_STATUSES),
            "description": "Optional status filter.",
        }
    },
    "additionalProperties": False,
}

TASK_GET_INPUT_SCHEMA = {
    "type": "object",
    "properties": {"taskId": {"type": "string", "description": "Task ID."}},
    "required": ["taskId"],
    "additionalProperties": False,
}

TASK_UPDATE_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "taskId": {"type": "string", "description": "Task ID."},
        "status": {"type": "string", "enum": list(TASK_STATUSES)},
        "owner": {"type": "string", "description": "Set or clear the owner."},
        "blockedBy": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Replace the dependency list.",
        },
        "subject": {"type": "string"},
        "description": {"type": "string"},
    },
    "required": ["taskId"],
    "additionalProperties": False,
}


class TaskBoardError(Exception):
    code = "task_error"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.message = str(message)
        if code:
            self.code = code


class TaskBoard:
    """进程内任务板；按 session_id 隔离。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._tasks: dict[str, dict[str, dict]] = {}
        self._next_id: dict[str, int] = {}

    @staticmethod
    def _session(session_id: str | None) -> str:
        return str(session_id or "default")

    def _bucket(self, session_id: str | None) -> dict[str, dict]:
        return self._tasks.setdefault(self._session(session_id), {})

    def reset(self) -> None:
        with self._lock:
            self._tasks.clear()
            self._next_id.clear()

    def create(
        self,
        session_id: str | None,
        *,
        subject: str,
        description: str = "",
        blocked_by: list[str] | None = None,
        owner: str | None = None,
    ) -> dict:
        title = str(subject or "").strip()
        if not title:
            raise TaskBoardError("Task subject must not be empty.", code="task_validation_error")
        dependencies = self._normalize_ids(blocked_by)
        with self._lock:
            bucket = self._bucket(session_id)
            for dependency in dependencies:
                if dependency not in bucket:
                    raise TaskBoardError(
                        f"blockedBy task does not exist: {dependency}",
                        code="task_dependency_missing",
                    )
            number = self._next_id.get(self._session(session_id), 0) + 1
            self._next_id[self._session(session_id)] = number
            task_id = f"task-{number}"
            now = _now()
            task = {
                "id": task_id,
                "subject": title,
                "description": str(description or ""),
                "status": "pending",
                "owner": owner or None,
                "blockedBy": dependencies,
                "createdAt": now,
                "updatedAt": now,
            }
            bucket[task_id] = task
            return dict(task)

    def list(self, session_id: str | None, *, status: str | None = None) -> list[dict]:
        if status is not None and status not in TASK_STATUSES:
            raise TaskBoardError(f"Unknown task status: {status}", code="task_validation_error")
        with self._lock:
            tasks = list(self._bucket(session_id).values())
        if status is not None:
            tasks = [task for task in tasks if task["status"] == status]
        return [dict(task) for task in tasks]

    def get(self, session_id: str | None, task_id: str) -> dict | None:
        with self._lock:
            task = self._bucket(session_id).get(str(task_id))
            return dict(task) if task else None

    def update(self, session_id: str | None, task_id: str, **changes: Any) -> dict:
        with self._lock:
            bucket = self._bucket(session_id)
            task = bucket.get(str(task_id))
            if task is None:
                raise TaskBoardError(f"Task not found: {task_id}", code="task_not_found")

            proposed = dict(task)
            if "subject" in changes and changes["subject"] is not None:
                subject = str(changes["subject"]).strip()
                if not subject:
                    raise TaskBoardError(
                        "Task subject must not be empty.", code="task_validation_error"
                    )
                proposed["subject"] = subject
            if "description" in changes and changes["description"] is not None:
                proposed["description"] = str(changes["description"])
            if "owner" in changes:
                proposed["owner"] = changes["owner"] or None
            if "blockedBy" in changes and changes["blockedBy"] is not None:
                proposed["blockedBy"] = self._normalize_ids(changes["blockedBy"])
                for dependency in proposed["blockedBy"]:
                    if dependency not in bucket:
                        raise TaskBoardError(
                            f"blockedBy task does not exist: {dependency}",
                            code="task_dependency_missing",
                        )
                    if dependency == task_id:
                        raise TaskBoardError(
                            "A task cannot depend on itself.", code="task_dependency_cycle"
                        )
            if "status" in changes and changes["status"] is not None:
                status = str(changes["status"])
                if status not in TASK_STATUSES:
                    raise TaskBoardError(
                        f"Unknown task status: {status}", code="task_validation_error"
                    )
                proposed["status"] = status

            if proposed["status"] in ("in_progress", "completed"):
                unfinished = [
                    dependency
                    for dependency in proposed["blockedBy"]
                    if bucket.get(dependency, {}).get("status") != "completed"
                ]
                if unfinished:
                    raise TaskBoardError(
                        "Task is blocked by unfinished tasks: " + ", ".join(unfinished),
                        code="task_dependency_blocked",
                    )

            proposed["updatedAt"] = _now()
            bucket[str(task_id)] = proposed
            return dict(proposed)

    @staticmethod
    def _normalize_ids(values: Any) -> list[str]:
        if values is None:
            return []
        if not isinstance(values, (list, tuple)):
            raise TaskBoardError("blockedBy must be an array of task IDs.", code="task_validation_error")
        result: list[str] = []
        for value in values:
            text = str(value or "").strip()
            if not text:
                raise TaskBoardError("blockedBy contains an empty task ID.", code="task_validation_error")
            if text not in result:
                result.append(text)
        return result


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class _TaskInstance(BaseToolInstance):
    def __init__(self, definition, context, board: TaskBoard, hooks, action: str) -> None:
        super().__init__(definition, context, permissions=None)
        self.board = board
        self.hooks = hooks
        self.action = action

    def check_permissions(
        self, payload: dict, context: ToolContext, tool_use: ToolUse
    ) -> PermissionResult:
        return PermissionResult.allow(reason="task_board")

    def validate_input(self, payload: dict, context: ToolContext) -> ValidationResult:
        if self.action in ("get", "update"):
            if not str(payload.get("taskId") or "").strip():
                return ValidationResult.failure(
                    "validation_error", "taskId is required."
                )
        if self.action == "create":
            if not str(payload.get("subject") or "").strip():
                return ValidationResult.failure(
                    "validation_error", "subject is required."
                )
        if self.action in ("create", "update") and "blockedBy" in payload:
            blocked = payload.get("blockedBy")
            if blocked is not None and not isinstance(blocked, list):
                return ValidationResult.failure(
                    "validation_error", "blockedBy must be an array of task IDs."
                )
        if "status" in payload and payload["status"] is not None:
            if payload["status"] not in TASK_STATUSES:
                return ValidationResult.failure(
                    "validation_error",
                    f"status must be one of {', '.join(TASK_STATUSES)}.",
                )
        return ValidationResult.success()

    def call(self, payload: dict, context: ToolContext, parent_message=None) -> ToolResult:
        session_id = context.session_id
        try:
            if self.action == "create":
                task = self.board.create(
                    session_id,
                    subject=payload.get("subject") or "",
                    description=payload.get("description") or "",
                    blocked_by=payload.get("blockedBy"),
                    owner=payload.get("owner"),
                )
                return ToolResult.ok({"task": task})
            if self.action == "list":
                tasks = self.board.list(session_id, status=payload.get("status"))
                return ToolResult.ok({"tasks": tasks, "count": len(tasks)})
            if self.action == "get":
                task = self.board.get(session_id, str(payload.get("taskId")))
                if task is None:
                    return ToolResult.error(
                        "task_not_found", f"Task not found: {payload.get('taskId')}"
                    )
                return ToolResult.ok({"task": task})
            if self.action == "update":
                task_id = str(payload.get("taskId"))
                current = self.board.get(session_id, task_id)
                if current is None:
                    return ToolResult.error("task_not_found", f"Task not found: {task_id}")
                if payload.get("status") == "completed" and current["status"] != "completed":
                    proposed = dict(current)
                    for key in ("status", "owner", "blockedBy", "subject", "description"):
                        if key in payload and payload[key] is not None:
                            proposed[key] = payload[key]
                    outcome = None
                    if self.hooks is not None:
                        outcome = self.hooks.run_task_completed(
                            proposed, session_id=str(session_id or "default")
                        )
                    if outcome is not None and outcome.blocked:
                        return ToolResult.error(
                            "task_completed_blocked",
                            outcome.message or "TaskCompleted hook blocked completion.",
                            data={"task": current},
                        )
                changes = {
                    key: payload[key]
                    for key in ("status", "owner", "blockedBy", "subject", "description")
                    if key in payload
                }
                task = self.board.update(session_id, task_id, **changes)
                return ToolResult.ok({"task": task})
        except TaskBoardError as exc:
            return ToolResult.error(exc.code, exc.message)
        return ToolResult.error("task_error", f"Unknown task action: {self.action}")


def _build_task_definition(
    *,
    tool_id: str,
    name: str,
    description: str,
    input_schema: dict,
    board: TaskBoard,
    hooks,
    action: str,
    read_only: bool,
    priority: int = 60,
) -> ToolDefinition:
    definition = ToolDefinition(
        registry_tool_id=tool_id,
        name=name,
        aliases=(),
        source="builtin",
        namespace="builtin",
        rule_content_field="",
        search_hint="session task board",
        description=lambda: description,
        prompt=lambda: "Use the task board for multi-step work; update status as you go.",
        input_schema=lambda: input_schema,
        is_enabled=lambda context: True,
        is_read_only=lambda payload=None: read_only,
        is_concurrency_safe=lambda payload=None: read_only,
        max_result_size_chars=30_000,
        backgrounding="never",
        remote_execution=False,
        priority=priority,
        create=lambda context: _TaskInstance(definition, context, board, hooks, action),
    )
    return definition


def build_task_definitions(
    permissions, board: TaskBoard, hooks=None
) -> list[ToolDefinition]:
    return [
        _build_task_definition(
            tool_id=TASK_CREATE_TOOL_ID,
            name="TaskCreate",
            description=TASK_CREATE_DESCRIPTION,
            input_schema=TASK_CREATE_INPUT_SCHEMA,
            board=board,
            hooks=hooks,
            action="create",
            read_only=False,
        ),
        _build_task_definition(
            tool_id=TASK_LIST_TOOL_ID,
            name="TaskList",
            description=TASK_LIST_DESCRIPTION,
            input_schema=TASK_LIST_INPUT_SCHEMA,
            board=board,
            hooks=hooks,
            action="list",
            read_only=True,
        ),
        _build_task_definition(
            tool_id=TASK_GET_TOOL_ID,
            name="TaskGet",
            description=TASK_GET_DESCRIPTION,
            input_schema=TASK_GET_INPUT_SCHEMA,
            board=board,
            hooks=hooks,
            action="get",
            read_only=True,
        ),
        _build_task_definition(
            tool_id=TASK_UPDATE_TOOL_ID,
            name="TaskUpdate",
            description=TASK_UPDATE_DESCRIPTION,
            input_schema=TASK_UPDATE_INPUT_SCHEMA,
            board=board,
            hooks=hooks,
            action="update",
            read_only=False,
        ),
    ]
