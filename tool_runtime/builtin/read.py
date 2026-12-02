"""Read：独立的文件读取路径（文本 / 图片 / PDF / Notebook）。"""
from __future__ import annotations

import base64
import json
import re
from pathlib import Path

from ..errors import ValidationError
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
from .common import (
    BINARY_READ_MESSAGE,
    BaseToolInstance,
    describe_kind,
    decode_text,
    format_with_line_numbers,
    image_media_type,
    resolve_path,
)

READ_TOOL_ID = "c9757cb6-4ac2-5dc6-8c62-417b74ac3fae"
SEARCH_HINT = "read files, images, PDFs, notebooks"
MAX_SIZE_BYTES = 8 * 1024 * 1024
MAX_TOKENS = 50_000
MAX_LARGE_PAGE_LINES = 2000

_PAGES_RE = re.compile(r"^\s*\d+\s*(-\s*\d+\s*)?(\s*,\s*\d+\s*(-\s*\d+\s*)?)*$")

READ_DESCRIPTION = (
    "Read a file from the filesystem. Text files are returned with line numbers; images are "
    "returned as image blocks, PDFs as document blocks, and Jupyter notebooks cell by cell. "
    "读取文件内容：文本、图片、PDF、Notebook；支持 offset/limit 分页与 PDF pages。"
)

READ_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "file_path": {
            "type": "string",
            "description": "Path to the file to read. Empty means the working directory.",
        },
        "offset": {
            "type": "integer",
            "minimum": 1,
            "description": "1-based line number to start reading from.",
        },
        "limit": {
            "type": "integer",
            "minimum": 1,
            "description": "Maximum number of lines to read.",
        },
        "pages": {
            "type": "string",
            "description": "PDF only. Page range such as '1-5' or '3,7'.",
        },
        "allow_large": {
            "type": "boolean",
            "description": "Allow reading files above the size guard.",
        },
    },
    "required": ["file_path"],
    "additionalProperties": False,
}

READ_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "type": {"type": "string", "enum": ["text", "image", "pdf", "notebook"]},
        "file": {"type": "object"},
        "warnings": {"type": "array"},
    },
    "required": ["type"],
}


def _sandbox_reject(path) -> ToolResult | None:
    """系统级沙箱兜底：当前平台未接入时适配器是 no-op，拒绝时返回 sandbox_violation。"""
    try:
        from workspace import checkSandbox
    except ImportError:
        return None
    try:
        checkSandbox(path, "read")
    except Exception as exc:  # noqa: BLE001 - 沙箱拒绝要变成结构化错误
        return ToolResult.error(getattr(exc, "code", "execution_error"), str(exc))
    return None


def parse_pages_spec(spec: str, total_pages: int | None = None) -> list[int]:
    if not _PAGES_RE.match(str(spec or "")):
        raise ValueError(f"Invalid pages format: {spec!r}. Use '1-5' or '3,7'.")
    pages: list[int] = []
    for part in str(spec).split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            start_text, end_text = part.split("-", 1)
            start, end = int(start_text), int(end_text)
        else:
            start = end = int(part)
        if start < 1 or end < start:
            raise ValueError(f"Invalid page range: {part!r}")
        if total_pages is not None:
            if start > total_pages:
                raise ValueError(f"Page {start} is out of range (1-{total_pages}).")
            end = min(end, total_pages)
        pages.extend(range(start, end + 1))
    return sorted(set(pages))


class ReadInstance(BaseToolInstance):
    def validate_input(self, payload: dict, context: ToolContext) -> ValidationResult:
        path = resolve_path(payload, context)
        pages = payload.get("pages")
        if pages is not None:
            try:
                parse_pages_spec(str(pages), None)
            except ValueError as exc:
                return ValidationResult.failure("validation_error", str(exc))

        if path.exists():
            if path.is_dir():
                return ValidationResult.failure(
                    "is_directory", f"Path is a directory, not a file: {path}", path=str(path)
                )
            if not path.is_file():
                return ValidationResult.failure(
                    "validation_error", f"Path is not a regular file: {path}", path=str(path)
                )
            stat = path.stat()
            if stat.st_size > MAX_SIZE_BYTES and not payload.get("allow_large"):
                if payload.get("offset") is None and payload.get("limit") is None:
                    return ValidationResult.failure(
                        "too_large",
                        f"File is too large to read at once ({stat.st_size} bytes, limit "
                        f"{MAX_SIZE_BYTES}). Use offset/limit to read a portion, or set allow_large.",
                        size=stat.st_size,
                    )
        return ValidationResult.success()

    def check_permissions(
        self, payload: dict, context: ToolContext, tool_use: ToolUse
    ) -> PermissionResult:
        path = resolve_path(payload, context)
        result = self.permissions.check_read(
            self.definition.name, self.definition.aliases, path, context
        )
        if result.allowed:
            # 读路径记录到 writePermissionStash，供后续 Write/Edit 判断已读
            read_file_state.stash_write_permission(path)
        return result

    # ---------------------------------------------------------- 读取

    def call(self, payload: dict, context: ToolContext, parent_message=None) -> ToolResult:
        path = resolve_path(payload, context)
        if not path.exists():
            return ToolResult.error("file_not_found", f"File does not exist: {path}")
        if path.is_dir():
            return ToolResult.error("is_directory", f"Path is a directory, not a file: {path}")
        if not path.is_file():
            return ToolResult.error("validation_error", f"Path is not a regular file: {path}")

        rejected = _sandbox_reject(path)
        if rejected is not None:
            return rejected

        kind = describe_kind(path)
        if kind == "image":
            return self._read_image(path)
        if kind == "pdf":
            return self._read_pdf(path, payload)
        if kind == "notebook":
            return self._read_notebook(path, payload)
        return self._read_text(path, payload)

    def _read_text(self, path: Path, payload: dict) -> ToolResult:
        stat = path.stat()
        large = stat.st_size > MAX_SIZE_BYTES
        offset = int(payload.get("offset") or 1)
        limit = payload.get("limit")
        limit = int(limit) if limit is not None else None
        warnings: list[str] = []

        if large:
            lines, start_index, total_lines = self._read_large_lines(path, offset, limit)
            text = "\n".join(lines)
            warnings.append(
                "File is large; total line count is unavailable. Use offset/limit to page through it."
            )
        else:
            raw = path.read_bytes()
            if not raw:
                read_file_state.record(path, "", size=0)
                return ToolResult.ok(
                    {
                        "type": "text",
                        "file": {
                            "filePath": str(path),
                            "content": "",
                            "numLines": 0,
                            "startLine": 1,
                            "totalLines": 0,
                        },
                        "warnings": ["File is empty."],
                    }
                )
            try:
                text = decode_text(raw)
            except Exception as exc:  # noqa: BLE001 - 二进制直接返回可读错误
                return ToolResult.error(getattr(exc, "code", "binary_file"), str(exc))

            all_lines = text.splitlines()
            total_lines = len(all_lines)
            start_index = max(0, offset - 1)
            if start_index >= total_lines and total_lines > 0:
                warnings.append(
                    f"offset {offset} is beyond the end of the file ({total_lines} lines); "
                    "nothing was read."
                )
                start_index = total_lines
            end_index = total_lines if limit is None else min(total_lines, start_index + limit)
            lines = all_lines[start_index:end_index]

        # Token 上限：Read 自己的限制，与结果字符预算无关
        estimated = sum(max(1, len(line) // 3) for line in lines)
        if estimated > MAX_TOKENS and not payload.get("allow_large"):
            keep = max(1, int(len(lines) * MAX_TOKENS / estimated))
            lines = lines[:keep]
            warnings.append(
                f"Output truncated to {keep} lines ({MAX_TOKENS} token limit). "
                "Use offset/limit to read more."
            )

        content = "\n".join(lines)
        numbered = format_with_line_numbers(content, start_line=start_index + 1) if content else ""
        partial = bool(
            large
            or start_index > 0
            or (total_lines is not None and len(lines) < total_lines - start_index)
        )

        read_file_state.record(
            path,
            content if partial else text,
            size=stat.st_size,
            offset=offset if partial else None,
            limit=limit if partial else None,
            is_partial_view=partial,
        )

        return ToolResult.ok(
            {
                "type": "text",
                "file": {
                    "filePath": str(path),
                    "content": numbered,
                    "numLines": len(lines),
                    "startLine": start_index + 1,
                    "totalLines": total_lines,
                    "isPartialView": partial,
                },
                "warnings": warnings,
            }
        )

    def _read_large_lines(self, path: Path, offset: int, limit: int | None):
        count = limit or MAX_LARGE_PAGE_LINES
        start = max(0, offset - 1)
        lines: list[str] = []
        try:
            with open(path, "r", encoding="utf-8-sig", errors="replace", newline="") as handle:
                for index, line in enumerate(handle):
                    if index < start:
                        continue
                    if len(lines) >= count:
                        break
                    lines.append(line.rstrip("\r\n"))
        except OSError as exc:
            raise ValidationError(f"Cannot read {path}: {exc}") from exc
        return lines, start, None

    def _read_image(self, path: Path) -> ToolResult:
        raw = path.read_bytes()
        media_type = image_media_type(raw, path) or "application/octet-stream"
        read_file_state.record(path, "", size=len(raw))
        return ToolResult.ok(
            {
                "type": "image",
                "filePath": str(path),
                "media_type": media_type,
                "size_bytes": len(raw),
                "base64": base64.b64encode(raw).decode("ascii"),
            }
        )

    def _read_pdf(self, path: Path, payload: dict) -> ToolResult:
        raw = path.read_bytes()
        try:
            from pypdf import PdfReader

            reader = PdfReader(str(path))
            total_pages = len(reader.pages)
        except Exception as exc:  # noqa: BLE001 - 解析失败给出明确错误
            return ToolResult.error("execution_error", f"Cannot parse PDF {path}: {exc}")

        spec = payload.get("pages")
        if spec:
            try:
                pages = parse_pages_spec(str(spec), total_pages)
            except ValueError as exc:
                return ToolResult.error("validation_error", str(exc))
        else:
            pages = list(range(1, total_pages + 1))

        extracted = []
        for page_number in pages:
            try:
                text = reader.pages[page_number - 1].extract_text() or ""
            except Exception:
                text = ""
            extracted.append({"page": page_number, "text": text})

        read_file_state.record(path, "", size=len(raw), is_partial_view=bool(spec))
        return ToolResult.ok(
            {
                "type": "pdf",
                "filePath": str(path),
                "total_pages": total_pages,
                "pages": extracted,
                "media_type": "application/pdf",
                "size_bytes": len(raw),
                "base64": base64.b64encode(raw).decode("ascii"),
            }
        )

    def _read_notebook(self, path: Path, payload: dict) -> ToolResult:
        raw = path.read_bytes()
        try:
            payload_json = json.loads(raw.decode("utf-8-sig"))
        except Exception as exc:  # noqa: BLE001
            return ToolResult.error("execution_error", f"Cannot parse notebook {path}: {exc}")

        cells = payload_json.get("cells") or []
        rendered = []
        for index, cell in enumerate(cells):
            source = cell.get("source") or ""
            if isinstance(source, list):
                source = "".join(str(part) for part in source)
            cell_id = cell.get("id") or f"cell-{index}"
            cell_type = cell.get("cell_type") or "unknown"
            rendered.append(f'<cell id="{cell_id}" type="{cell_type}">\n{source}\n</cell>')
        content = "\n\n".join(rendered)
        read_file_state.record(path, content, size=len(raw))
        return ToolResult.ok(
            {
                "type": "notebook",
                "filePath": str(path),
                "cells": len(cells),
                "content": content,
                "warnings": [],
            }
        )

    # ---------------------------------------------------------- 结果映射

    def map_result(
        self, result: ToolResult, payload: dict, tool_use: ToolUse, context: ToolContext
    ) -> list[dict]:
        if result.is_error:
            return [{"type": "text", "text": result.message or "Read failed"}]

        data = result.data or {}
        kind = data.get("type")
        warnings = data.get("warnings") or []
        warning_text = "\n".join(f"[warning] {item}" for item in warnings)

        if kind == "image":
            blocks = [
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": data.get("media_type"),
                        "data": data.get("base64"),
                    },
                },
                {
                    "type": "text",
                    "text": f"Read image: {data.get('filePath')} ({data.get('size_bytes')} bytes)",
                },
            ]
            return blocks

        if kind == "pdf":
            blocks = [
                {
                    "type": "document",
                    "source": {
                        "type": "base64",
                        "media_type": "application/pdf",
                        "data": data.get("base64"),
                    },
                }
            ]
            page_text = "\n\n".join(
                f"[page {item['page']}]\n{item['text']}".rstrip()
                for item in data.get("pages") or []
            )
            text = (
                f"Read PDF: {data.get('filePath')} ({data.get('total_pages')} pages, "
                f"{data.get('size_bytes')} bytes)"
            )
            if page_text:
                text += "\n\n" + page_text
            if warning_text:
                text += "\n\n" + warning_text
            blocks.append({"type": "text", "text": text})
            return blocks

        if kind == "notebook":
            text = f"Read notebook: {data.get('filePath')} ({data.get('cells')} cells)\n\n{data.get('content')}"
            if warning_text:
                text += "\n\n" + warning_text
            return [{"type": "text", "text": text}]

        file_info = data.get("file") or {}
        content = file_info.get("content") or ""
        text = f"Read file: {file_info.get('filePath')} (lines {file_info.get('startLine')}-{file_info.get('startLine', 1) + max(0, file_info.get('numLines', 0) - 1)} of {file_info.get('totalLines')})"
        if content:
            text += "\n\n" + content
        if warning_text:
            text += "\n\n" + warning_text
        return [{"type": "text", "text": text}]


def build_definition(permissions: PermissionManager) -> ToolDefinition:
    definition = ToolDefinition(
        registry_tool_id=READ_TOOL_ID,
        name="Read",
        aliases=(),
        source="builtin",
        namespace="builtin",
        rule_content_field="file_path",
        search_hint=SEARCH_HINT,
        description=lambda: READ_DESCRIPTION,
        prompt=lambda: (
            "Use Read to inspect files before editing them. Reads are concurrency-safe and "
            "never modify the file."
        ),
        input_schema=lambda: READ_INPUT_SCHEMA,
        output_schema=lambda: READ_OUTPUT_SCHEMA,
        is_enabled=lambda context: True,
        is_read_only=lambda payload=None: True,
        is_concurrency_safe=lambda payload=None: True,
        max_result_size_chars=float("inf"),
        backgrounding="never",
        remote_execution=False,
        deciding_input_fields=("file_path", "pages"),
        priority=10,
        create=lambda context: ReadInstance(definition, context, permissions),
    )
    return definition
