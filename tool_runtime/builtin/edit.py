"""Edit：精确字符串替换，复用 Write 的写事务。"""
from __future__ import annotations

import re
from pathlib import Path

from ..errors import AmbiguousMatchError, StringNotFoundError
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
from ..write_txn import decode_bytes, write_transaction
from .common import (
    NOT_READ_MESSAGE,
    STALE_MESSAGE,
    BaseToolInstance,
    require_file,
    require_read,
    resolve_path,
)

EDIT_TOOL_ID = "cac6ae24-961d-53f4-9813-7917953464cb"
SEARCH_HINT = "modify file contents in place"
MAX_RESULT_CHARS = 100_000
MAX_EDIT_BYTES = 1 << 30
ORIGINAL_FILE_LIMIT = 100_000

UNICODE_ESCAPE_RE = re.compile(r"\\u([0-9a-fA-F]{4})")

EDIT_DESCRIPTION = (
    "Edit performs an exact string replacement in a file: old_string must appear exactly once "
    "unless replace_all is true. The file must be read first. 精确替换文件内容；默认要求唯一匹配。"
)

EDIT_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "file_path": {"type": "string", "description": "Path of the file to modify."},
        "old_string": {"type": "string", "description": "Exact text to replace."},
        "new_string": {"type": "string", "description": "Replacement text."},
        "replace_all": {
            "type": "boolean",
            "description": "Replace every occurrence instead of requiring a unique match.",
        },
    },
    "required": ["file_path", "old_string", "new_string"],
    "additionalProperties": False,
}

EDIT_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "filePath": {"type": "string"},
        "oldString": {"type": "string"},
        "newString": {"type": "string"},
        "originalFile": {"type": ["string", "null"]},
        "structuredPatch": {"type": "array"},
        "replaceAll": {"type": "boolean"},
        "staleRecovered": {"type": "boolean"},
        "contentNotInModelContext": {"type": "boolean"},
        "userModified": {"type": "boolean"},
    },
    "required": ["filePath", "replaceAll"],
}


def decode_unicode_escapes(value: str) -> str:
    return UNICODE_ESCAPE_RE.sub(lambda match: chr(int(match.group(1), 16)), value)


def find_match(text: str, old: str):
    r"""返回 (实际使用的 old 文本, 出现次数)；没有匹配返回 None。

    依次尝试：原文、\uXXXX 解码后的文本、以及把它们换成 CRLF 的版本
    （Windows 上文件是 CRLF，而模型读到的是去掉换行的行文本，容易只给 LF）。
    """
    if not old:
        return None
    candidates: list[str] = []
    for base in (old, decode_unicode_escapes(old)):
        for variant in (base, base.replace("\n", "\r\n") if "\r" not in base else base):
            if variant not in candidates:
                candidates.append(variant)
    for candidate in candidates:
        count = text.count(candidate)
        if count:
            return candidate, count
    return None


def _read_text(path: Path) -> str:
    text, _encoding = decode_bytes(path.read_bytes())
    return text


class EditInstance(BaseToolInstance):
    def __init__(self, definition, context, permissions: PermissionManager) -> None:
        super().__init__(definition, context, permissions)
        self.user_modified = False
        self.stale_recovered = False
        self.content_not_in_context = False

    def validate_input(self, payload: dict, context: ToolContext) -> ValidationResult:
        path = resolve_path(payload, context)
        old = payload.get("old_string") or ""
        new = payload.get("new_string") or ""
        replace_all = bool(payload.get("replace_all"))

        if path.exists():
            try:
                require_file(path)
            except Exception as exc:  # noqa: BLE001
                return ValidationResult.failure(getattr(exc, "code", "validation_error"), str(exc))
            size = path.stat().st_size
            if size > MAX_EDIT_BYTES:
                return ValidationResult.failure(
                    "too_large",
                    f"File is too large to edit ({size} bytes, limit {MAX_EDIT_BYTES}).",
                )
            try:
                require_read(path)
            except Exception as exc:  # noqa: BLE001
                return ValidationResult.failure(getattr(exc, "code", "stale_file"), str(exc))
            try:
                text = _read_text(path)
            except Exception as exc:  # noqa: BLE001
                return ValidationResult.failure(getattr(exc, "code", "binary_file"), str(exc))

            match = find_match(text, old)
            if match is None:
                record = read_file_state.get(path)
                current = read_file_state.current_mtime(path)
                if record is not None and current is not None and record.is_stale(current):
                    return ValidationResult.failure("stale_file", STALE_MESSAGE)
                return ValidationResult.failure(
                    "string_not_found", "String to replace not found in file."
                )
            _candidate, count = match
            if count > 1 and not replace_all:
                return ValidationResult.failure(
                    "ambiguous_match",
                    f"Found {count} matches of the string to replace, but replace_all is false. "
                    "To replace all occurrences, set replace_all to true. To replace only one "
                    "occurrence, provide more context to uniquely identify the instance.",
                )
            return ValidationResult.success()

        # 文件不存在：只有 old_string 为空时才允许创建
        if old:
            return ValidationResult.failure(
                "file_not_found", f"File does not exist: {path}", path=str(path)
            )
        if not new:
            return ValidationResult.failure(
                "no_changes", "No changes to make: old_string and new_string are both empty."
            )
        return ValidationResult.success()

    def check_permissions(
        self, payload: dict, context: ToolContext, tool_use: ToolUse
    ) -> PermissionResult:
        old = payload.get("old_string") or ""
        new = payload.get("new_string") or ""
        if old == new:
            return PermissionResult.ask("No changes to make")

        result = self.permissions.check_tool_write(
            self.definition,
            payload,
            {"field": "new_string", "replaces": old},
            context,
            tool_use,
        )
        if (
            result.updated_input is not None
            and result.updated_input.get("new_string") != payload.get("new_string")
        ):
            self.user_modified = True
        return result

    def call(self, payload: dict, context: ToolContext, parent_message=None) -> ToolResult:
        path = resolve_path(payload, context)
        old = payload.get("old_string") or ""
        new = payload.get("new_string") or ""
        replace_all = bool(payload.get("replace_all"))

        def build(old_text: str, existed: bool) -> str:
            if not existed:
                return new
            match = find_match(old_text, old)
            if match is None:
                raise StringNotFoundError("String to replace not found in file.")
            candidate, count = match
            if count > 1 and not replace_all:
                raise AmbiguousMatchError(
                    f"Found {count} matches of the string to replace, but replace_all is false."
                )
            return old_text.replace(candidate, new, -1 if replace_all else 1)

        def check_existing(old_text: str, existed: bool, mtime: float | None) -> None:
            if not existed:
                return
            record = read_file_state.get(path)
            if record is None:
                from ..errors import StaleFileError

                raise StaleFileError(NOT_READ_MESSAGE)
            if mtime is not None and record.is_stale(mtime):
                # 磁盘变了，但下面仍会验证 old_string 是否唯一匹配
                self.stale_recovered = True
            self.content_not_in_context = bool(record.content_not_in_model_context)
            if find_match(old_text, old) is None:
                raise StringNotFoundError("String to replace not found in file.")

        def pre_write(target) -> None:
            """落盘前复查：权限与路径身份在两次检查之间可能已经变化。"""
            if self.permissions is not None:
                self.permissions.verify_write_target(target, context)

        try:
            outcome = write_transaction(
                path,
                build_new_text=build,
                creates_folders=(old == ""),
                check_existing=check_existing,
                tool_name="Edit",
                user_modified=self.user_modified,
                pre_write_check=pre_write,
            )
        except Exception as exc:  # noqa: BLE001
            return ToolResult.error(getattr(exc, "code", "execution_error"), str(exc))

        original = outcome.original_file
        if original is not None and len(original) > ORIGINAL_FILE_LIMIT:
            original = None

        data = {
            "filePath": str(path),
            "oldString": old,
            "newString": new,
            "originalFile": original,
            "structuredPatch": outcome.structured_patch,
            "replaceAll": replace_all,
            "staleRecovered": self.stale_recovered,
            "contentNotInModelContext": self.content_not_in_context,
            "userModified": outcome.user_modified,
            "type": outcome.type,
        }
        return ToolResult.ok(data)

    # ---------------------------------------------------------- 结果映射

    def success_text(self, result: ToolResult, payload: dict) -> str:
        data = result.data or {}
        path = data.get("filePath")
        if data.get("type") == "create":
            text = f"File created successfully at: {path}"
        elif data.get("replaceAll"):
            text = f"All occurrences were successfully replaced in {path}."
        else:
            text = f"The file {path} has been updated successfully."

        if data.get("staleRecovered"):
            text += (
                "\nNote: the file had been modified on disk since you last read it — the edit "
                "applied cleanly, but the file contains other changes not in your context."
            )
        if data.get("contentNotInModelContext"):
            text += (
                "\nNote: the file content was no longer in your context (it was read before a "
                "compaction); the edit was applied against the current on-disk content."
            )
        if data.get("userModified"):
            text += "\nNote: the user edited the replacement text before it was applied."
        return text


def build_definition(permissions: PermissionManager) -> ToolDefinition:
    definition = ToolDefinition(
        registry_tool_id=EDIT_TOOL_ID,
        name="Edit",
        aliases=(),
        source="builtin",
        namespace="builtin",
        rule_content_field="file_path",
        search_hint=SEARCH_HINT,
        description=lambda: EDIT_DESCRIPTION,
        prompt=lambda: (
            "Edit replaces one exact string. Read the file first, provide enough context for a "
            "unique match, and use replace_all only when every occurrence should change."
        ),
        input_schema=lambda: EDIT_INPUT_SCHEMA,
        output_schema=lambda: EDIT_OUTPUT_SCHEMA,
        is_enabled=lambda context: True,
        is_read_only=lambda payload=None: False,
        is_concurrency_safe=lambda payload=None: False,
        max_result_size_chars=MAX_RESULT_CHARS,
        backgrounding="never",
        remote_execution=False,
        deciding_input_fields=("file_path", "old_string", "new_string"),
        priority=30,
        create=lambda context: EditInstance(definition, context, permissions),
    )
    return definition
