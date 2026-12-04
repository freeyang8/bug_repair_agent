"""Glob / Grep：细粒度文件名与内容搜索，避免为了找文件反复走 Bash。"""
from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path

from workspace.paths import is_within

from ..permissions import PermissionManager
from ..types import (
    PermissionResult,
    ToolContext,
    ToolDefinition,
    ToolResult,
    ToolUse,
    ValidationResult,
)
from .common import BaseToolInstance, resolve_path

GLOB_TOOL_ID = "builtin.glob"
GREP_TOOL_ID = "builtin.grep"

GLOB_DESCRIPTION = (
    "Find files by glob pattern. 按文件名模式搜索；path 默认当前工作目录，结果按修改时间倒序。"
)
GREP_DESCRIPTION = (
    "Search file contents with a regex. 按正则搜索文件内容；支持 include 过滤、上下文行和结果上限。"
)

GLOB_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "pattern": {"type": "string", "description": "Glob pattern, e.g. '**/*.py'."},
        "path": {"type": "string", "description": "Directory to search; defaults to cwd."},
        "limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": 1000,
            "description": "Maximum files to return (default 100).",
        },
    },
    "required": ["pattern"],
    "additionalProperties": False,
}

GREP_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "pattern": {"type": "string", "description": "Python regular expression."},
        "path": {"type": "string", "description": "File or directory; defaults to cwd."},
        "include": {
            "type": "string",
            "description": "Optional glob filter for file names, e.g. '*.py'.",
        },
        "limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": 1000,
            "description": "Maximum matches to return (default 100).",
        },
        "context": {
            "type": "integer",
            "minimum": 0,
            "maximum": 5,
            "description": "Context lines before/after each match.",
        },
        "case_sensitive": {
            "type": "boolean",
            "description": "Match case-sensitively (default false).",
        },
    },
    "required": ["pattern"],
    "additionalProperties": False,
}

_IGNORED_DIRS = {
    ".git",
    ".venv",
    ".venv-swebench",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "node_modules",
}
_MAX_GREP_FILE_BYTES = 2 * 1024 * 1024


def _within_roots(path: Path, context: ToolContext) -> bool:
    try:
        return is_within(path, context.roots())
    except Exception:  # noqa: BLE001
        return False


def _walk_files(base: Path, context: ToolContext, permissions: PermissionManager):
    if base.is_file():
        candidates = [base]
    else:
        candidates = []
        for root, dirs, files in os.walk(base):
            dirs[:] = [name for name in dirs if name not in _IGNORED_DIRS]
            for name in files:
                candidates.append(Path(root) / name)
    for path in candidates:
        try:
            if not path.is_file() or path.is_symlink():
                continue
            resolved = path.resolve()
        except OSError:
            continue
        if not _within_roots(resolved, context):
            continue
        try:
            if permissions.is_sensitive(resolved):
                continue
        except Exception:  # noqa: BLE001
            continue
        yield path


class _SearchInstance(BaseToolInstance):
    action = ""

    def __init__(self, definition, context, permissions: PermissionManager) -> None:
        super().__init__(definition, context, permissions)

    def _base_path(self, payload: dict) -> Path:
        return resolve_path(payload, self.context, "path")

    def validate_input(self, payload: dict, context: ToolContext) -> ValidationResult:
        pattern = str(payload.get("pattern") or "").strip()
        if not pattern:
            return ValidationResult.failure("validation_error", "pattern is required.")
        base = self._base_path(payload)
        if not base.exists():
            return ValidationResult.failure(
                "file_not_found", f"Path does not exist: {base}"
            )
        limit = payload.get("limit", 100)
        try:
            if not 1 <= int(limit) <= 1000:
                raise ValueError
        except (TypeError, ValueError):
            return ValidationResult.failure(
                "validation_error", "limit must be between 1 and 1000."
            )
        return ValidationResult.success()

    def check_permissions(
        self, payload: dict, context: ToolContext, tool_use: ToolUse
    ) -> PermissionResult:
        return self.permissions.check_read(
            self.definition.name,
            self.definition.aliases,
            self._base_path(payload),
            context,
        )

    def call(self, payload: dict, context: ToolContext, parent_message=None) -> ToolResult:
        if self.action == "glob":
            return self._glob(payload, context)
        return self._grep(payload, context)

    def _glob(self, payload: dict, context: ToolContext) -> ToolResult:
        base = self._base_path(payload)
        if base.is_file():
            return ToolResult.error("not_a_directory", f"Path is a file, not a directory: {base}")
        pattern = str(payload.get("pattern"))
        limit = int(payload.get("limit") or 100)
        try:
            candidates = list(base.glob(pattern))
        except (ValueError, NotImplementedError) as exc:
            return ToolResult.error("invalid_pattern", f"Invalid glob pattern: {exc}")
        files = []
        for path in candidates:
            try:
                if not path.is_file() or path.is_symlink():
                    continue
                resolved = path.resolve()
            except OSError:
                continue
            if not _within_roots(resolved, context):
                continue
            try:
                if self.permissions.is_sensitive(resolved):
                    continue
            except Exception:  # noqa: BLE001
                continue
            try:
                mtime = resolved.stat().st_mtime
            except OSError:
                mtime = 0.0
            files.append((mtime, resolved))
        files.sort(key=lambda item: (-item[0], str(item[1])))
        selected = files[:limit]
        return ToolResult.ok(
            {
                "files": [str(path) for _, path in selected],
                "count": len(selected),
                "truncated": len(files) > len(selected),
            }
        )

    def _grep(self, payload: dict, context: ToolContext) -> ToolResult:
        base = self._base_path(payload)
        pattern = str(payload.get("pattern"))
        include = str(payload.get("include") or "").strip()
        limit = int(payload.get("limit") or 100)
        context_lines = int(payload.get("context") or 0)
        flags = 0 if payload.get("case_sensitive") else re.IGNORECASE
        try:
            regex = re.compile(pattern, flags)
        except re.error as exc:
            return ToolResult.error("invalid_regex", f"Invalid regex: {exc}")

        matches = []
        truncated = False
        for path in _walk_files(base, context, self.permissions):
            if include:
                try:
                    relative = str(path.relative_to(context.cwd))
                except ValueError:
                    relative = path.name
                if not (fnmatch.fnmatch(path.name, include) or fnmatch.fnmatch(relative, include)):
                    continue
            try:
                if path.stat().st_size > _MAX_GREP_FILE_BYTES:
                    continue
                raw = path.read_bytes()
                if b"\x00" in raw[:8192]:
                    continue
                text = raw.decode("utf-8", errors="replace")
            except OSError:
                continue
            lines = text.splitlines()
            for index, line in enumerate(lines):
                if not regex.search(line):
                    continue
                item = {
                    "file": str(path),
                    "line": index + 1,
                    "text": line[:500],
                }
                if context_lines:
                    start = max(0, index - context_lines)
                    end = min(len(lines), index + context_lines + 1)
                    item["context"] = [part[:500] for part in lines[start:end]]
                matches.append(item)
                if len(matches) >= limit:
                    truncated = True
                    break
            if truncated:
                break
        return ToolResult.ok(
            {"matches": matches, "count": len(matches), "truncated": truncated}
        )


class _GlobInstance(_SearchInstance):
    action = "glob"


class _GrepInstance(_SearchInstance):
    action = "grep"


def _definition(
    *,
    tool_id: str,
    name: str,
    description: str,
    schema: dict,
    permissions: PermissionManager,
    instance_cls,
    search_hint: str,
) -> ToolDefinition:
    definition = ToolDefinition(
        registry_tool_id=tool_id,
        name=name,
        aliases=(),
        source="builtin",
        namespace="builtin",
        rule_content_field="path",
        search_hint=search_hint,
        description=lambda: description,
        prompt=lambda: "Prefer this over shell find/grep for file discovery and content search.",
        input_schema=lambda: schema,
        is_enabled=lambda context: True,
        is_read_only=lambda payload=None: True,
        is_concurrency_safe=lambda payload=None: True,
        max_result_size_chars=80_000,
        backgrounding="never",
        remote_execution=False,
        priority=15,
        create=lambda context: instance_cls(definition, context, permissions),
    )
    return definition


def build_search_definitions(permissions: PermissionManager) -> list[ToolDefinition]:
    return [
        _definition(
            tool_id=GLOB_TOOL_ID,
            name="Glob",
            description=GLOB_DESCRIPTION,
            schema=GLOB_INPUT_SCHEMA,
            permissions=permissions,
            instance_cls=_GlobInstance,
            search_hint="find files by glob pattern",
        ),
        _definition(
            tool_id=GREP_TOOL_ID,
            name="Grep",
            description=GREP_DESCRIPTION,
            schema=GREP_INPUT_SCHEMA,
            permissions=permissions,
            instance_cls=_GrepInstance,
            search_hint="search file contents with regex",
        ),
    ]
