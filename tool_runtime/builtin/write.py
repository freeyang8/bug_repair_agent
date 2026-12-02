"""Write：创建或覆盖文件；落盘交给共用写事务。"""
from __future__ import annotations

from pathlib import Path

from ..errors import StaleFileError
from ..filestate import read_file_state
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
    NOT_READ_MESSAGE,
    STALE_MESSAGE,
    SUBAGENT_REPORT_RE,
    BaseToolInstance,
    require_file,
    require_fresh_full_read,
    resolve_path,
)

WRITE_TOOL_ID = "7adc98db-1af5-51fc-b81d-3b9d13e875d6"
SEARCH_HINT = "create or overwrite files"
MAX_RESULT_CHARS = 100_000
ORIGINAL_FILE_LIMIT = 100_000

WRITE_DESCRIPTION = (
    "Write a file to the local filesystem: creates a new file or overwrites an existing one. "
    "Existing files must be read first. 创建或覆盖文件；覆盖前必须先 Read。"
)

WRITE_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "file_path": {
            "type": "string",
            "description": "Path of the file to write. Missing parent directories are created.",
        },
        "content": {"type": "string", "description": "Full content to write."},
    },
    "required": ["file_path", "content"],
    "additionalProperties": False,
}

WRITE_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "type": {"type": "string", "enum": ["create", "update"]},
        "filePath": {"type": "string"},
        "content": {"type": "string"},
        "structuredPatch": {"type": "array"},
        "originalFile": {"type": ["string", "null"]},
        "userModified": {"type": "boolean"},
        "staged": {"type": "boolean"},
    },
    "required": ["type", "filePath"],
}


class WriteInstance(BaseToolInstance):
    def __init__(self, definition, context, permissions: PermissionManager) -> None:
        super().__init__(definition, context, permissions)
        self.user_modified = False

    def validate_input(self, payload: dict, context: ToolContext) -> ValidationResult:
        path = resolve_path(payload, context)
        if "subagent" in context.features and SUBAGENT_REPORT_RE.match(path.name):
            return ValidationResult.failure(
                "permission_denied",
                "Subagents must not write REPORT/SUMMARY/FINDINGS/ANALYSIS markdown files.",
                path=str(path),
            )
        if path.exists():
            try:
                require_file(path)
            except Exception as exc:  # noqa: BLE001
                return ValidationResult.failure(
                    getattr(exc, "code", "validation_error"), str(exc), path=str(path)
                )
            try:
                require_fresh_full_read(path)
            except Exception as exc:  # noqa: BLE001
                return ValidationResult.failure(
                    getattr(exc, "code", "stale_file"), str(exc), path=str(path)
                )
        return ValidationResult.success()

    def check_permissions(
        self, payload: dict, context: ToolContext, tool_use: ToolUse
    ) -> PermissionResult:
        result = self.permissions.check_tool_write(
            self.definition,
            payload,
            {"field": "content", "replaces": None},
            context,
            tool_use,
        )
        if (
            result.updated_input is not None
            and result.updated_input.get("content") != payload.get("content")
        ):
            self.user_modified = True
        return result

    def call(self, payload: dict, context: ToolContext, parent_message=None) -> ToolResult:
        path = resolve_path(payload, context)
        content = payload.get("content") or ""

        def check_existing(old_text: str, existed: bool, mtime: float | None) -> None:
            if not existed:
                return
            record = read_file_state.get(path)
            if record is None:
                raise StaleFileError(NOT_READ_MESSAGE)
            if mtime is not None and record.is_stale(mtime):
                raise StaleFileError(STALE_MESSAGE)
            if record.is_partial_view:
                raise StaleFileError(
                    "Cannot overwrite a file that was only partially read. Read the whole file first."
                )

        # 没有审核界面时，用 feature 开关表达"暂存提案、不落盘"的语义
        staged = "stage_writes" in context.features

        def pre_write(target) -> None:
            """落盘前复查：权限与路径身份在两次检查之间可能已经变化。"""
            if self.permissions is not None:
                self.permissions.verify_write_target(target, context)

        try:
            outcome = write_transaction(
                path,
                build_new_text=lambda old_text, existed: content,
                creates_folders=True,
                check_existing=check_existing,
                staged=staged,
                tool_name="Write",
                user_modified=self.user_modified,
                pre_write_check=pre_write,
            )
        except Exception as exc:  # noqa: BLE001 - 统一转成工具错误码
            return ToolResult.error(getattr(exc, "code", "execution_error"), str(exc))

        original = outcome.original_file
        if original is not None and len(original) > ORIGINAL_FILE_LIMIT:
            original = None

        data = {
            "type": outcome.type,
            "filePath": str(path),
            "content": outcome.content,
            "structuredPatch": outcome.structured_patch,
            "originalFile": original,
            "userModified": outcome.user_modified,
            "staged": outcome.staged,
            "bytes": outcome.bytes_written,
        }
        return ToolResult.ok(data)

    # ---------------------------------------------------------- 结果映射

    def success_text(self, result: ToolResult, payload: dict) -> str:
        data = result.data or {}
        path = data.get("filePath")
        if data.get("staged"):
            text = f"Changes staged (not written to disk yet): {path}"
        elif data.get("type") == "create":
            text = f"File created successfully at: {path}"
        else:
            text = f"The file {path} has been updated."
        if data.get("userModified"):
            text += "\nNote: the user edited the proposed content before it was written."
        return text


def build_definition(permissions: PermissionManager) -> ToolDefinition:
    definition = ToolDefinition(
        registry_tool_id=WRITE_TOOL_ID,
        name="Write",
        aliases=(),
        source="builtin",
        namespace="builtin",
        rule_content_field="file_path",
        search_hint=SEARCH_HINT,
        description=lambda: WRITE_DESCRIPTION,
        prompt=lambda: (
            "Write replaces the whole file. Read an existing file before overwriting it; "
            "prefer Edit for small changes."
        ),
        input_schema=lambda: WRITE_INPUT_SCHEMA,
        output_schema=lambda: WRITE_OUTPUT_SCHEMA,
        is_enabled=lambda context: True,
        is_read_only=lambda payload=None: False,
        is_concurrency_safe=lambda payload=None: False,
        max_result_size_chars=MAX_RESULT_CHARS,
        backgrounding="never",
        remote_execution=False,
        deciding_input_fields=("file_path", "content"),
        priority=20,
        create=lambda context: WriteInstance(definition, context, permissions),
    )
    return definition
