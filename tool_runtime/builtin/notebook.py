"""NotebookEdit：.ipynb cell 级编辑，避免用 Write 整文件覆盖。"""
from __future__ import annotations

import json
import uuid
from pathlib import Path

from ..permissions import PermissionManager
from ..types import (
    PermissionResult,
    ToolContext,
    ToolDefinition,
    ToolResult,
    ToolUse,
    ValidationResult,
)
from ..write_txn import write_transaction
from .common import (
    BaseToolInstance,
    require_file,
    require_fresh_full_read,
    resolve_path,
)

NOTEBOOK_TOOL_ID = "builtin.notebook.edit"
NOTEBOOK_EDIT_MODES = ("replace", "insert", "delete")
NOTEBOOK_CELL_TYPES = ("code", "markdown")

NOTEBOOK_DESCRIPTION = (
    "Edit a Jupyter notebook cell by cell. 修改 .ipynb 的单个 cell；"
    "replace/insert/delete，需先 Read notebook。"
)

NOTEBOOK_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "notebook_path": {"type": "string", "description": "Path to the .ipynb file."},
        "cell_id": {"type": "string", "description": "Cell id for replace/delete."},
        "cell_number": {
            "type": "integer",
            "minimum": 0,
            "description": "0-based cell index; required if cell_id is absent.",
        },
        "new_source": {"type": "string", "description": "New cell source."},
        "cell_type": {
            "type": "string",
            "enum": list(NOTEBOOK_CELL_TYPES),
            "description": "Cell type for insert/replace.",
        },
        "edit_mode": {
            "type": "string",
            "enum": list(NOTEBOOK_EDIT_MODES),
            "description": "replace / insert / delete; default replace.",
        },
    },
    "required": ["notebook_path"],
    "additionalProperties": False,
}


class NotebookEditInstance(BaseToolInstance):
    def __init__(self, definition, context, permissions: PermissionManager) -> None:
        super().__init__(definition, context, permissions)

    def validate_input(self, payload: dict, context: ToolContext) -> ValidationResult:
        path = resolve_path(payload, context, "notebook_path")
        try:
            require_file(path)
        except Exception as exc:  # noqa: BLE001
            return ValidationResult.failure(
                getattr(exc, "code", "validation_error"), str(exc), path=str(path)
            )
        if path.suffix.lower() != ".ipynb":
            return ValidationResult.failure(
                "validation_error", "NotebookEdit only supports .ipynb files.", path=str(path)
            )
        try:
            require_fresh_full_read(path)
        except Exception as exc:  # noqa: BLE001
            return ValidationResult.failure(
                getattr(exc, "code", "stale_file"), str(exc), path=str(path)
            )
        mode = str(payload.get("edit_mode") or "replace")
        if mode not in NOTEBOOK_EDIT_MODES:
            return ValidationResult.failure(
                "validation_error", f"edit_mode must be one of {', '.join(NOTEBOOK_EDIT_MODES)}."
            )
        if mode in ("replace", "delete"):
            if payload.get("cell_id") is None and payload.get("cell_number") is None:
                return ValidationResult.failure(
                    "validation_error", "cell_id or cell_number is required."
                )
        if mode in ("replace", "insert") and "new_source" not in payload:
            return ValidationResult.failure(
                "validation_error", "new_source is required."
            )
        if "cell_type" in payload and payload["cell_type"] not in NOTEBOOK_CELL_TYPES:
            return ValidationResult.failure(
                "validation_error", f"cell_type must be one of {', '.join(NOTEBOOK_CELL_TYPES)}."
            )
        return ValidationResult.success()

    def check_permissions(
        self, payload: dict, context: ToolContext, tool_use: ToolUse
    ) -> PermissionResult:
        return self.permissions.check_tool_write(
            self.definition,
            payload,
            {"field": "new_source", "replaces": None},
            context,
            tool_use,
        )

    def call(self, payload: dict, context: ToolContext, parent_message=None) -> ToolResult:
        path = resolve_path(payload, context, "notebook_path")
        try:
            notebook = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            return ToolResult.error("invalid_notebook", f"Failed to read notebook: {exc}")
        cells = notebook.get("cells")
        if not isinstance(cells, list):
            return ToolResult.error("invalid_notebook", "Notebook has no cells array.")

        mode = str(payload.get("edit_mode") or "replace")
        cell_id = payload.get("cell_id")
        cell_number = payload.get("cell_number")
        index = None
        if cell_id is not None:
            for position, cell in enumerate(cells):
                if isinstance(cell, dict) and cell.get("id") == cell_id:
                    index = position
                    break
            if index is None:
                return ToolResult.error("cell_not_found", f"Cell not found: {cell_id}")
        elif cell_number is not None:
            index = int(cell_number)
            if index < 0 or index >= len(cells):
                return ToolResult.error(
                    "cell_not_found", f"Cell index out of range: {cell_number}"
                )

        cell_type = str(payload.get("cell_type") or "code")
        if mode == "replace":
            cell = dict(cells[index])
            cell["source"] = str(payload.get("new_source") or "")
            cell["cell_type"] = cell_type
            cells[index] = cell
            target_id = cell.get("id")
        elif mode == "delete":
            removed = cells.pop(index)
            target_id = removed.get("id") if isinstance(removed, dict) else None
        else:
            insert_at = index if index is not None else 0
            cell = {
                "cell_type": cell_type,
                "id": f"cell-{uuid.uuid4().hex[:8]}",
                "metadata": {},
                "source": str(payload.get("new_source") or ""),
            }
            if cell_type == "code":
                cell["execution_count"] = None
                cell["outputs"] = []
            cells.insert(insert_at, cell)
            target_id = cell["id"]

        def check_existing(old_text: str, existed: bool, mtime: float | None) -> None:
            if existed:
                require_fresh_full_read(path)

        try:
            outcome = write_transaction(
                path,
                build_new_text=lambda old_text, existed: (
                    json.dumps(notebook, ensure_ascii=False, indent=1) + "\n"
                ),
                check_existing=check_existing,
                tool_name="NotebookEdit",
            )
        except Exception as exc:  # noqa: BLE001
            return ToolResult.error(getattr(exc, "code", "execution_error"), str(exc))

        return ToolResult.ok(
            {
                "filePath": str(path),
                "cellId": target_id,
                "editMode": mode,
                "structuredPatch": outcome.structured_patch,
                "bytes": outcome.bytes_written,
            }
        )


def build_notebook_definition(permissions: PermissionManager) -> ToolDefinition:
    definition = ToolDefinition(
        registry_tool_id=NOTEBOOK_TOOL_ID,
        name="NotebookEdit",
        aliases=(),
        source="builtin",
        namespace="builtin",
        rule_content_field="notebook_path",
        search_hint="edit Jupyter notebook cells",
        description=lambda: NOTEBOOK_DESCRIPTION,
        prompt=lambda: "Read the notebook first, then edit one cell at a time.",
        input_schema=lambda: NOTEBOOK_INPUT_SCHEMA,
        is_enabled=lambda context: True,
        is_read_only=lambda payload=None: False,
        is_concurrency_safe=lambda payload=None: False,
        max_result_size_chars=50_000,
        backgrounding="never",
        remote_execution=False,
        priority=25,
        create=lambda context: NotebookEditInstance(definition, context, permissions),
    )
    return definition
