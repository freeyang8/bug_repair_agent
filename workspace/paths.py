"""统一路径层：绝对化、真实路径、多种拼写、工作目录边界、不存在的目标。

所有路径安全判断只有这一份实现；`tool_runtime.paths` 只做兼容再导出，
工具层与权限层不会各写一套路径规则。

边界判断一律走 realpath + 分隔符比较，不用字符串前缀（C:\\foo 不能匹配 C:\\foobar）。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, Sequence


def fully_qualified_path(path) -> bool:
    """是否是不依赖进程 cwd 的绝对路径。

    Windows 上 `C:work` 这种 drive-relative 拼写不是 fully qualified；
    UNC（`\\\\server\\share`）与普通盘符绝对路径是。
    """
    text = "" if path is None else str(path).strip()
    if not text or "\x00" in text:
        return False
    candidate = Path(text)
    if not candidate.is_absolute():
        return False
    if os.name == "nt":
        drive, _tail = os.path.splitdrive(text)
        return bool(drive)
    return True


def realpath_normalize(path) -> Path:
    """Workspace 身份的唯一 canon：绝对路径 → realpath。

    相对路径、drive-relative 拼写直接拒绝；路径不存在时由调用方 stat 后拒绝。
    """
    if not fully_qualified_path(path):
        raise ValueError(f"Workspace path is not fully qualified: {path!r}")
    return Path(os.path.realpath(str(path)))


def default_workspace_title(path, *, canonical: bool = True) -> str:
    """默认标题取路径最后一段；根路径取根拼写。"""
    target = Path(os.path.realpath(str(path))) if canonical else Path(str(path))
    text = str(target).rstrip("\\/")
    if not text:
        return str(target)
    name = os.path.basename(text)
    if name:
        return name
    drive, tail = os.path.splitdrive(str(target))
    return drive + (tail or os.sep)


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
    """真实路径：解析符号链接与 ..，用于边界与去重判断。

    `os.path.realpath` 对不存在的尾部路径会把"最近存在的祖先"解析掉再拼回剩余部分，
    因此 Write 的目标文件即使还不存在也能得到可比较的真实路径。
    """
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


def _file_identity(path: Path) -> tuple[int, int] | None:
    try:
        info = os.stat(str(path))
    except OSError:
        return None
    return (int(info.st_dev), int(info.st_ino))


def is_path_under(path, roots: Sequence) -> bool:
    """写围栏用的 containment：realpath 为准，文件身份只做同对象确认。

    关键规则：**lexical 在根内但 realpath 在根外 ⇒ 拒绝**。
    不能沿 lexical 父目录向上找文件身份，否则 `root/link -> outside` 会
    在走到 `root` 时误判为命中。根本身是符号链接时，先把根也解析成
    真实路径再比较。
    """
    if not roots:
        return False
    absolute = Path(os.path.abspath(str(path)))
    canonical_roots: list[Path] = []
    for root in roots:
        try:
            canonical_roots.append(Path(os.path.realpath(str(root))))
        except OSError:
            canonical_roots.append(Path(os.path.abspath(str(root))))
    try:
        canonical = canonical_for_write(absolute)
    except Exception:  # noqa: BLE001
        canonical = Path(os.path.realpath(str(absolute)))
    if is_within(canonical, canonical_roots):
        return True
    # lexical 在根内但真实路径在根外：符号链接/Junction 逃逸
    if is_within(absolute, roots):
        return False
    # 目标本身与根本身是同一个文件系统对象（路径拼写差异）
    identity = _file_identity(canonical)
    if identity is not None:
        for root in canonical_roots:
            if _file_identity(root) == identity:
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


# ---------------------------------------------------------------- Workspace 追加能力


def nearest_existing_ancestor(path) -> Path:
    """向上找到第一个真实存在的祖先（用于目标文件尚不存在的情况）。"""
    current = Path(os.path.abspath(str(path)))
    while True:
        try:
            if current.exists():
                return current
        except OSError:
            pass
        parent = current.parent
        if parent == current:
            return current
        current = parent


def canonical_for_write(path) -> Path:
    """写入目标的真实路径：解析"最近存在的祖先"，再把不存在的尾部安全拼回。

    这样 Create 一个还不存在的文件时，父目录中的符号链接/Junction 仍然会被解析，
    不会出现"父目录是链接、检查却按链接表面路径通过"的漏洞。
    """
    absolute = Path(os.path.abspath(str(path)))
    ancestor = nearest_existing_ancestor(absolute)
    resolved = Path(os.path.realpath(str(ancestor)))
    try:
        tail = absolute.relative_to(ancestor)
    except ValueError:
        tail = Path()
    if not str(tail) or str(tail) == ".":
        return resolved
    return resolved / tail


def containing_root(path, roots: Sequence) -> Path | None:
    """返回包含该路径的工作根（真实路径），不在任何根内返回 None。"""
    for root in roots or ():
        if is_within(path, (root,)):
            return Path(canonical_path(root))
    return None


def spellings_contained(path, roots: Sequence) -> bool:
    """每个拼写都必须落在某个工作根内。

    只看其中一种安全拼写是不够的：符号链接的"表面路径"可能在根内，
    而"真实路径"落在根外，取全集才能发现逃逸。
    """
    if not roots:
        return False
    return all(is_within(item, roots) for item in path_spellings(path))


def drive_of(path) -> str:
    """Windows 盘符（小写，含冒号）；POSIX 返回空串。"""
    return os.path.splitdrive(os.path.abspath(str(path)))[0].lower()


def same_drive(first, second) -> bool:
    """跨盘符不存在相对路径；POSIX 恒为 True。"""
    if os.name != "nt":
        return True
    return drive_of(first) == drive_of(second)


def is_unc_path(path) -> bool:
    """Windows UNC 路径（\\\\server\\share）。POSIX 恒为 False。"""
    if os.name != "nt":
        return False
    text = str(path)
    return text.startswith("\\\\") or text.startswith("//")
