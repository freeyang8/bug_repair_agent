"""Host 目录选择器：给用户挑选要注册为 Workspace 的目录。

这不是 Agent 的文件工具：
  - 只由本地 HTTP 前端调用，服务端校验请求来自 loopback；
  - 只列目录，不返回文件内容；
  - 浏览范围限定在配置的 browse roots（默认：主目录、项目根、Windows 盘符根）；
  - 敏感目录名直接隐藏，且不允许进入；
  - 真正把目录设为工作区仍由 WorkspaceRegistry / Manager 重新校验。
"""
from __future__ import annotations

import os
from pathlib import Path

from .boundary import DEFAULT_SENSITIVE_PATTERNS, matchesSensitive
from .errors import WorkspaceError
from .paths import canonical_path, expand_path, is_path_under

MAX_DIRECTORIES = 1000
ENV_BROWSE_ROOTS = "BUG_REPAIR_AGENT_BROWSE_ROOTS"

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


def _envRoots() -> list[Path]:
    raw = (os.environ.get(ENV_BROWSE_ROOTS) or "").strip()
    if not raw:
        return []
    roots: list[Path] = []
    for item in raw.split(os.pathsep):
        text = item.strip()
        if not text:
            continue
        try:
            path = expand_path(text)
        except Exception:
            continue
        if path.is_dir():
            roots.append(Path(canonical_path(path)))
    return roots


def _driveRoots() -> list[Path]:
    if os.name != "nt":
        return [Path(os.sep)]
    try:
        candidates = [Path(item) for item in os.listdrives()]  # Python 3.12+
    except (AttributeError, OSError):
        candidates = [Path(f"{letter}:\\") for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"]
    return [Path(canonical_path(item)) for item in candidates if item.exists()]


def browseRoots(*, extra_roots=()) -> list[Path]:
    configured = _envRoots()
    if configured:
        roots = list(configured)
    else:
        roots = _driveRoots()
        home = Path.home()
        if home.is_dir():
            roots.append(Path(canonical_path(home)))
    for item in extra_roots or ():
        try:
            path = Path(canonical_path(item))
        except Exception:
            continue
        if path.is_dir():
            roots.append(path)

    unique: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        key = os.path.normcase(str(root))
        if key in seen:
            continue
        seen.add(key)
        unique.append(root)
    return unique


def _sensitive(path: Path) -> bool:
    if path.name.lower() in _SENSITIVE_NAMES:
        return True
    return matchesSensitive(path, DEFAULT_SENSITIVE_PATTERNS)


def _shortcuts(*, extra_roots=()) -> list[dict]:
    items: list[tuple[str, Path]] = []
    home = Path.home()
    if home.is_dir():
        items.append(("主目录", home))
    try:
        started = Path.cwd()
        if started.is_dir():
            items.append(("启动目录", started))
    except OSError:
        pass
    for index, item in enumerate(extra_roots or ()):
        try:
            path = Path(canonical_path(item))
        except Exception:
            continue
        if path.is_dir():
            items.append((f"工作区 {index + 1}", path))

    result: list[dict] = []
    seen: set[str] = set()
    for name, path in items:
        try:
            if _sensitive(path):
                continue
            absolute = Path(canonical_path(path))
        except Exception:
            continue
        key = os.path.normcase(str(absolute))
        if key in seen:
            continue
        seen.add(key)
        result.append({"name": name, "path": str(absolute)})
    return result


def _ensureAllowed(path: Path, roots: list[Path]) -> None:
    if not is_path_under(path, roots):
        raise WorkspaceError(
            f"Path is outside the allowed browse roots: {path}",
            code="outside_browse_roots",
            detail={"path": str(path)},
        )
    if _sensitive(path):
        raise WorkspaceError(
            f"Path is sensitive and cannot be browsed: {path}",
            code="sensitive_path",
            detail={"path": str(path)},
        )


def directoryListing(path=None, *, extra_roots=()) -> dict:
    roots = browseRoots(extra_roots=extra_roots)
    shortcuts = _shortcuts(extra_roots=extra_roots)
    root_payload = [{"name": str(root), "path": str(root)} for root in roots]

    if path is None or not str(path).strip():
        return {
            "path": None,
            "parent": None,
            "directories": [],
            "roots": root_payload,
            "shortcuts": shortcuts,
            "truncated": False,
            "total": 0,
        }

    absolute = expand_path(path)
    canonical = Path(canonical_path(absolute))
    _ensureAllowed(canonical, roots)
    if not canonical.exists():
        raise WorkspaceError(f"Directory does not exist: {absolute}", code="not_found")
    if not canonical.is_dir():
        raise WorkspaceError(f"Not a directory: {absolute}", code="not_a_directory")

    try:
        children = list(canonical.iterdir())
    except PermissionError as exc:
        raise WorkspaceError(f"Permission denied: {absolute}", code="permission_denied") from exc
    except OSError as exc:
        raise WorkspaceError(f"Cannot read directory: {absolute}", code="not_readable") from exc

    directories: list[dict] = []
    for child in children:
        try:
            if child.is_symlink() or not child.is_dir() or _sensitive(child):
                continue
        except OSError:
            continue
        directories.append(
            {
                "name": child.name,
                "path": str(child),
                "hidden": child.name.startswith("."),
            }
        )
    directories.sort(key=lambda item: item["name"].casefold())
    total = len(directories)
    truncated = total > MAX_DIRECTORIES
    if truncated:
        directories = directories[:MAX_DIRECTORIES]

    parent = canonical.parent
    parent_text = None
    if parent != canonical and is_path_under(parent, roots) and not _sensitive(parent):
        parent_text = str(parent)
    return {
        "path": str(canonical),
        "parent": parent_text,
        "directories": directories,
        "roots": root_payload,
        "shortcuts": shortcuts,
        "truncated": truncated,
        "total": total,
    }
