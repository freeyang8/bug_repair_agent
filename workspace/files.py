"""Workspace 文件服务：只读的目录列表、树、预览、搜索与下载定位。

与文件工具的区别：
  - 这是给用户看的工作区视图，永远以会话的**有效工作目录**为根；
  - 所有路径先 canonical + containment，拒绝 `..`、符号链接逃逸与敏感路径；
  - 只读，不提供任何 mutation；
  - 大文件分页，单页/单文件都有字节上限，绝不整文件读进内存。
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Iterable

from .boundary import DEFAULT_SENSITIVE_PATTERNS, dynamicSensitivePatterns, matchesSensitive
from .errors import WorkspaceError
from .paths import canonical_for_write, canonical_path, expand_path, is_path_under

MAX_LIST_ENTRIES = 2000
MAX_PREVIEW_BYTES = 2 * 1024 * 1024
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_SEARCH_RESULTS = 200
MAX_SEARCH_FILE_BYTES = 2 * 1024 * 1024
MAX_TREE_NODES = 2000

_IGNORED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    ".venv-swebench",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "node_modules",
}

_SENSITIVE_NAMES = {
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    ".netrc",
    "id_rsa",
    "id_ed25519",
    "credentials.json",
}


def _sensitive(target: Path) -> bool:
    if target.name.lower() in _SENSITIVE_NAMES:
        return True
    return matchesSensitive(target, DEFAULT_SENSITIVE_PATTERNS + dynamicSensitivePatterns())


def workspaceRoot(manager, session_id: str) -> Path:
    """有效工作目录；失效时回退原始项目，二者都不在就明确报错。"""
    ctx = manager.context_for(session_id)
    for candidate in (ctx.cwd, ctx.original_cwd):
        try:
            if Path(candidate).is_dir():
                return Path(candidate)
        except OSError:
            continue
    raise WorkspaceError(
        f"Workspace root is unavailable: {ctx.cwd}",
        code="working_directory_unavailable",
        detail={"cwd": str(ctx.cwd), "original_cwd": str(ctx.original_cwd)},
    )


def _relative(root: Path, target: Path) -> str:
    try:
        value = target.relative_to(root)
    except ValueError:
        return ""
    text = value.as_posix()
    return "" if text == "." else text


def _resolve(manager, session_id: str, path) -> tuple[Path, Path, str]:
    root = workspaceRoot(manager, session_id)
    raw = "" if path is None else str(path).strip()
    target = root if not raw else expand_path(raw, root)
    canonical = canonical_for_write(target)
    if not is_path_under(canonical, (root,)):
        raise WorkspaceError(
            f"Path is outside the workspace: {path}",
            code="workspace_file_outside",
            detail={"path": str(path), "workspace_root": str(root)},
        )
    if _sensitive(canonical):
        raise WorkspaceError(
            f"Path is sensitive and cannot be viewed: {path}",
            code="sensitive_path",
            detail={"path": str(path)},
        )
    return root, canonical, _relative(root, canonical)


def _entry(target: Path) -> dict | None:
    try:
        if target.is_symlink():
            return None
        info = target.stat()
    except OSError:
        return None
    kind = "directory" if target.is_dir() else "file" if target.is_file() else "other"
    if kind == "other":
        return None
    return {
        "name": target.name,
        "path": "",
        "type": kind,
        "size": int(info.st_size) if kind == "file" else None,
        "modified_at": int(info.st_mtime),
    }


def listDirectory(manager, session_id: str, path=None, *, limit: int = MAX_LIST_ENTRIES) -> dict:
    root, target, relative = _resolve(manager, session_id, path)
    if not target.exists():
        raise WorkspaceError(f"Path does not exist: {path}", code="not_found")
    if not target.is_dir():
        raise WorkspaceError(f"Not a directory: {path}", code="not_a_directory")

    try:
        children = list(target.iterdir())
    except PermissionError as exc:
        raise WorkspaceError(f"Permission denied: {path}", code="permission_denied") from exc
    except OSError as exc:
        raise WorkspaceError(f"Cannot read directory: {path}", code="not_readable") from exc

    entries: list[dict] = []
    for child in children:
        if _sensitive(child):
            continue
        item = _entry(child)
        if item is None:
            continue
        item["path"] = _relative(root, child)
        entries.append(item)
    entries.sort(key=lambda item: (item["type"] != "directory", item["name"].casefold()))
    total = len(entries)
    capped = entries[: max(0, int(limit))]
    return {
        "workspace_root": str(root),
        "path": relative,
        "absolute_path": str(target),
        "entries": capped,
        "total": total,
        "truncated": total > len(capped),
    }


def tree(manager, session_id: str, *, depth: int = 2, limit: int = MAX_TREE_NODES) -> dict:
    root, target, relative = _resolve(manager, session_id, "")
    if depth < 0:
        raise WorkspaceError("depth must be >= 0", code="validation_error")
    budget = {"left": max(1, int(limit))}

    def walk(directory: Path, level: int) -> list[dict]:
        if budget["left"] <= 0 or level > depth:
            return []
        try:
            children = sorted(directory.iterdir(), key=lambda item: (not item.is_dir(), item.name.casefold()))
        except OSError:
            return []
        nodes: list[dict] = []
        for child in children:
            if budget["left"] <= 0:
                break
            if _sensitive(child):
                continue
            item = _entry(child)
            if item is None:
                continue
            budget["left"] -= 1
            item["path"] = _relative(root, child)
            if item["type"] == "directory" and child.name not in _IGNORED_DIRS:
                item["children"] = walk(child, level + 1)
            nodes.append(item)
        return nodes

    return {
        "workspace_root": str(root),
        "path": relative,
        "entries": walk(target, 1),
        "truncated": budget["left"] <= 0,
    }


def _ensureRegularFile(target: Path, path) -> None:
    if not target.exists():
        raise WorkspaceError(f"Path does not exist: {path}", code="not_found")
    if target.is_dir():
        raise WorkspaceError(f"Path is a directory: {path}", code="is_directory")
    if target.is_symlink() or not target.is_file():
        raise WorkspaceError(f"Path is not a regular file: {path}", code="not_a_regular_file")


def readText(
    manager,
    session_id: str,
    path,
    *,
    offset: int = 1,
    limit: int = 2000,
    max_bytes: int = MAX_PREVIEW_BYTES,
) -> dict:
    _root, target, relative = _resolve(manager, session_id, path)
    _ensureRegularFile(target, path)
    size = target.stat().st_size
    if size > MAX_FILE_BYTES:
        raise WorkspaceError(
            f"File is too large to preview ({size} bytes, limit {MAX_FILE_BYTES}): {path}",
            code="too_large",
            detail={"size": size, "limit": MAX_FILE_BYTES},
        )
    if offset < 1:
        raise WorkspaceError("offset must be >= 1", code="validation_error")
    if limit < 1:
        raise WorkspaceError("limit must be >= 1", code="validation_error")

    with open(target, "rb") as handle:
        raw = handle.read(max_bytes + 1)
    truncated = len(raw) > max_bytes
    raw = raw[:max_bytes]
    if b"\x00" in raw[:65536]:
        raise WorkspaceError(f"File is not UTF-8 text: {path}", code="not_text")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise WorkspaceError(f"File is not valid UTF-8 text: {path}", code="not_text") from exc

    lines = text.splitlines()
    start = offset - 1
    selected = lines[start : start + limit]
    return {
        "workspace_root": str(_root),
        "path": relative,
        "absolute_path": str(target),
        "size": size,
        "encoding": "utf-8",
        "offset": offset,
        "limit": limit,
        "lines": selected,
        "total_lines": len(lines) if not truncated else None,
        "truncated": truncated or start > 0 or start + len(selected) < len(lines),
        "preview_bytes": len(raw),
    }


def statFile(manager, session_id: str, path) -> dict:
    _root, target, relative = _resolve(manager, session_id, path)
    if not target.exists():
        raise WorkspaceError(f"Path does not exist: {path}", code="not_found")
    info = target.stat()
    return {
        "path": relative,
        "absolute_path": str(target),
        "type": "directory" if target.is_dir() else "file",
        "size": int(info.st_size),
        "modified_at": int(info.st_mtime),
        "is_symlink": target.is_symlink(),
    }


def search(
    manager,
    session_id: str,
    query: str,
    *,
    include: str | None = None,
    limit: int = MAX_SEARCH_RESULTS,
    case_sensitive: bool = False,
) -> dict:
    text = str(query or "")
    if not text.strip():
        raise WorkspaceError("query must not be blank", code="validation_error")
    root, target, _relative_path = _resolve(manager, session_id, "")
    if not target.is_dir():
        raise WorkspaceError("Workspace root is not a directory", code="not_a_directory")

    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        regex = re.compile(text, flags)
    except re.error as exc:
        raise WorkspaceError(f"Invalid search pattern: {exc}", code="search_failed") from exc

    pattern = None
    if include:
        import fnmatch

        pattern = include

    results: list[dict] = []
    scanned = 0
    seen: set[str] = set()
    for current, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [
            name
            for name in dirs
            if name not in _IGNORED_DIRS and not _sensitive(Path(current) / name)
        ]
        for name in files:
            candidate = Path(current) / name
            if candidate.is_symlink() or _sensitive(candidate):
                continue
            if pattern is not None:
                import fnmatch

                if not fnmatch.fnmatch(name, pattern):
                    continue
            try:
                if candidate.stat().st_size > MAX_SEARCH_FILE_BYTES:
                    continue
                raw = candidate.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:8192]:
                continue
            scanned += 1
            decoded = raw.decode("utf-8", errors="replace")
            for index, line in enumerate(decoded.splitlines()):
                if not regex.search(line):
                    continue
                key = f"{candidate}:{index}"
                if key in seen:
                    continue
                seen.add(key)
                results.append(
                    {
                        "path": _relative(root, candidate),
                        "absolute_path": str(candidate),
                        "line": index + 1,
                        "text": line[:500],
                    }
                )
                if len(results) >= max(1, int(limit)):
                    return {
                        "query": text,
                        "results": results,
                        "count": len(results),
                        "scanned_files": scanned,
                        "truncated": True,
                    }
    return {
        "query": text,
        "results": results,
        "count": len(results),
        "scanned_files": scanned,
        "truncated": False,
    }


def downloadTarget(manager, session_id: str, path) -> Path:
    """校验并返回可下载的真实文件路径；由 HTTP 层负责 FileResponse。"""
    _root, target, _relative_path = _resolve(manager, session_id, path)
    _ensureRegularFile(target, path)
    return target


def isIgnoredName(name: str) -> bool:
    return name in _IGNORED_DIRS


def sensitivePatterns() -> Iterable[str]:
    return DEFAULT_SENSITIVE_PATTERNS + dynamicSensitivePatterns()
