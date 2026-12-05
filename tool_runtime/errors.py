"""工具运行时错误：统一错误码，不允许把所有失败都压成普通字符串。"""
from __future__ import annotations

ERROR_CODES = (
    "validation_error",
    "permission_denied",
    "permission_required",
    "approval_denied",
    "approval_timeout",
    "sandbox_violation",
    "execution_error",
    "tool_not_found",
    "tool_disabled",
    "schema_load_error",
    "file_not_found",
    "is_directory",
    "binary_file",
    "too_large",
    "disk_full",
    "no_changes",
    "stale_file",
    "string_not_found",
    "ambiguous_match",
    "media_too_large",
    "shell_unavailable",
    "shell_disabled",
    "task_not_found",
    "task_not_running",
    "task_not_owner",
    "sandbox_unavailable",
    "sandbox_start_failed",
    "sandbox_required",
)

ERROR_MESSAGES = {
    "tool_not_found": "No such tool available: {name}.",
    "tool_disabled": "Tool {name} is currently disabled and cannot be used.",
    "schema_load_error": "Failed to load schema for tool {name}: {detail}",
    "sandbox_violation": "Operation blocked by sandbox: {detail}",
}


class ToolError(Exception):
    """所有工具层错误的基类。"""

    code = "execution_error"

    def __init__(self, message: str, *, code: str | None = None, details: dict | None = None):
        super().__init__(message)
        self.message = str(message)
        self.code = code or self.code
        self.details = dict(details or {})

    def to_dict(self) -> dict:
        return {"error_code": self.code, "message": self.message, "details": self.details}


class ValidationError(ToolError):
    code = "validation_error"


class PermissionDenied(ToolError):
    code = "permission_denied"


class PermissionRequired(ToolError):
    code = "permission_required"


class SandboxViolation(ToolError):
    code = "sandbox_violation"


class ExecutionError(ToolError):
    code = "execution_error"


class ToolNotFound(ToolError):
    code = "tool_not_found"

    def __init__(self, name: str):
        super().__init__(ERROR_MESSAGES["tool_not_found"].format(name=name), details={"name": name})
        self.name = name


class ToolDisabled(ToolError):
    code = "tool_disabled"

    def __init__(self, name: str):
        super().__init__(ERROR_MESSAGES["tool_disabled"].format(name=name), details={"name": name})
        self.name = name


class SchemaLoadError(ToolError):
    code = "schema_load_error"

    def __init__(self, name: str, detail: str):
        super().__init__(
            ERROR_MESSAGES["schema_load_error"].format(name=name, detail=detail),
            details={"name": name, "detail": detail},
        )


class FileNotFoundToolError(ToolError):
    code = "file_not_found"


class IsDirectoryError(ToolError):
    code = "is_directory"


class BinaryFileError(ToolError):
    code = "binary_file"


class TooLargeError(ToolError):
    code = "too_large"


class StaleFileError(ToolError):
    code = "stale_file"


class StringNotFoundError(ToolError):
    code = "string_not_found"


class AmbiguousMatchError(ToolError):
    code = "ambiguous_match"
