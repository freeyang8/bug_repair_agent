"""内置工具公共部分：基类、文件类型识别、文本格式化、读状态门禁。"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..errors import BinaryFileError, StaleFileError, ValidationError
from ..filestate import read_file_state
from ..paths import expand_path
from ..types import PermissionResult, ToolContext, ToolDefinition, ToolResult, ToolUse, ValidationResult

_IMAGE_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"BM", "image/bmp"),
)

BINARY_READ_MESSAGE = (
    "This tool cannot read binary files. The file appears to be binary rather than text. "
    "Use a different approach to inspect it."
)


class BaseToolInstance:
    """三个内置工具的公共壳子：默认放行，具体能力由子类覆盖。"""

    def __init__(self, definition: ToolDefinition, context: ToolContext, permissions=None) -> None:
        self.definition = definition
        self.context = context
        self.permissions = permissions

    # ---------------------------------------------------------- 由子类覆盖

    def validate_input(self, payload: dict, context: ToolContext) -> ValidationResult:
        return ValidationResult.success()

    def check_permissions(
        self, payload: dict, context: ToolContext, tool_use: ToolUse
    ) -> PermissionResult:
        return PermissionResult.allow()

    def call(self, payload: dict, context: ToolContext, parent_message=None) -> ToolResult:
        raise NotImplementedError

    # ---------------------------------------------------------- 结果映射

    def map_result(
        self, result: ToolResult, payload: dict, tool_use: ToolUse, context: ToolContext
    ) -> list[dict]:
        if result.is_error:
            return [{"type": "text", "text": result.message or "Tool execution failed"}]
        return [{"type": "text", "text": self.success_text(result, payload)}]

    def success_text(self, result: ToolResult, payload: dict) -> str:
        return json.dumps(result.data, ensure_ascii=False, indent=2, default=str)


# ---------------------------------------------------------------- 路径与类型


def resolve_path(payload: dict, context: ToolContext, field: str = "file_path") -> Path:
    return expand_path(payload.get(field), context.cwd)


def describe_kind(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return "pdf"
    if suffix == ".ipynb":
        return "notebook"
    if suffix in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"):
        return "image"
    return "text"


def image_media_type(raw: bytes, path: Path | None = None) -> str | None:
    for signature, media_type in _IMAGE_SIGNATURES:
        if raw.startswith(signature):
            return media_type
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if path is not None:
        mapping = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".gif": "image/gif",
            ".webp": "image/webp",
            ".bmp": "image/bmp",
        }
        return mapping.get(path.suffix.lower())
    return None


def looks_binary(raw: bytes) -> bool:
    if raw.startswith(b"\xef\xbb\xbf") or raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return False
    return b"\x00" in raw[:65536]


def decode_text(raw: bytes) -> str:
    if looks_binary(raw):
        raise BinaryFileError(BINARY_READ_MESSAGE)
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    try:
        from charset_normalizer import from_bytes

        best = from_bytes(raw).best()
        if best is not None:
            return str(best)
    except Exception:
        pass
    raise BinaryFileError(BINARY_READ_MESSAGE)


def format_with_line_numbers(text: str, *, start_line: int = 1) -> str:
    lines = text.splitlines()
    width = len(str(start_line + max(0, len(lines) - 1)))
    return "\n".join(
        f"{str(start_line + index).rjust(width)}\t{line}" for index, line in enumerate(lines)
    )


# ---------------------------------------------------------------- 读后写门禁

NOT_READ_MESSAGE = "File has not been read yet. Read it first before writing to it."
STALE_MESSAGE = (
    "File has been modified since read, either by the user or by a linter. "
    "Read it again before attempting to write it."
)
PARTIAL_MESSAGE = (
    "Cannot overwrite a file that was only partially read. Read the whole file first."
)


def require_fresh_full_read(path: Path) -> None:
    record = read_file_state.get(path)
    if record is None:
        raise StaleFileError(NOT_READ_MESSAGE)
    if record.is_partial_view:
        raise StaleFileError(PARTIAL_MESSAGE)
    current = read_file_state.current_mtime(path)
    if current is None:
        raise StaleFileError(NOT_READ_MESSAGE)
    if record.is_stale(current):
        raise StaleFileError(STALE_MESSAGE)


def require_read(path: Path) -> None:
    if read_file_state.get(path) is None:
        raise StaleFileError(NOT_READ_MESSAGE)


def require_file(path: Path) -> None:
    if not path.exists():
        raise ValidationError(f"File does not exist: {path}", code="file_not_found")
    if path.is_dir():
        raise ValidationError(f"Path is a directory, not a file: {path}", code="is_directory")
    if not path.is_file():
        raise ValidationError(f"Path is not a regular file: {path}", code="validation_error")


# ---------------------------------------------------------------- 常用 schema 片段

FILE_PATH_SCHEMA = {
    "type": "string",
    "description": "Absolute or working-directory-relative path to the target file.",
}

PATH_SECURITY_NOTE = "Paths outside the working directory require approval."

SUBAGENT_REPORT_RE = re.compile(r"^(REPORT|SUMMARY|FINDINGS|ANALYSIS)[^/\\]*\.md$", re.IGNORECASE)
