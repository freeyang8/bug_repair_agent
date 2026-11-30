"""统一路径层：绝对化、真实路径、多种拼写、工作目录边界判断。

边界判断一律走 realpath + 分隔符比较，不用字符串前缀（C:\\foo 不能匹配 C:\\foobar）。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, Sequence


def expand_path(file_path, cwd=None) -> Path:
    """空路径回落到 cwd；相对路径拼 cwd；结果做 abspath（不解析符号链接）。"""
    base = Path(cwd).expanduser() if cwd is not None else Path.cwd()
    raw = "" if file_path is None else str(file_path).strip()
    if not raw:
        return Path(os.path.abspath(base))
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = base / candidate
    return Path(os.path.abspath(candidate))


def canonical_path(path) -> Path:
    """真实路径：解析符号链接与 ..，用于边界与去重判断。"""
    return Path(os.path.realpath(str(path)))


def path_spellings(path) -> list[str]:
    """同一路径的多种拼写：原样、正斜杠、小写（Windows）、真实路径。"""
    absolute = Path(os.path.abspath(str(path)))
    spellings: list[str] = []
    for candidate in (absolute, canonical_path(absolute)):
        for text in (str(candidate), str(candidate).replace("\\", "/")):
            if text not in spellings:
                spellings.append(text)
            lowered = text.lower()
            if os.name == "nt" and lowered not in spellings:
                spellings.append(lowered)
    return spellings


def _normalized(path) -> str:
    text = os.path.normcase(str(canonical_path(path)))
    return text.rstrip("\\/") or text


def is_within(path, roots: Sequence) -> bool:
    target = _normalized(path)
    for root in roots or ():
        base = _normalized(root)
        if target == base:
            return True
        if target.startswith(base + os.sep) or target.startswith(base + "/"):
            return True
    return False


def escapes_working_directory(path, roots: Sequence) -> bool:
    return not is_within(path, roots)


def relative_to_roots(path, roots: Sequence) -> str | None:
    target = Path(canonical_path(path))
    for root in roots or ():
        try:
            return str(target.relative_to(Path(canonical_path(root))))
        except ValueError:
            continue
    return None


def display_path(path, roots: Sequence | None = None) -> str:
    relative = relative_to_roots(path, roots or ())
    if relative is not None:
        return relative.replace("\\", "/")
    return str(path).replace("\\", "/")


def to_posix(path) -> str:
    return os.path.normpath(str(path)).replace("\\", "/")


def normalize_for_match(path) -> str:
    """权限规则匹配用：真实路径 + 正斜杠 + 小写（Windows）。"""
    text = to_posix(canonical_path(path))
    return text.lower() if os.name == "nt" else text


def is_leaf_symlink(path) -> bool:
    """目标本身是符号链接（父目录的符号链接由 realpath 边界检查覆盖）。"""
    try:
        return Path(path).is_symlink()
    except OSError:
        return False


def is_subpath_of_any(path, roots: Iterable) -> bool:
    return is_within(path, tuple(roots))
