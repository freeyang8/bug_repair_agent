"""兼容层：路径实现已上移到 `workspace.paths`。

Workspace 是路径安全的唯一归属，工具层只从这里取函数，避免出现两套路径规则。
保留本模块是为了不改动既有调用方与测试的导入路径。
"""
from __future__ import annotations

from workspace.paths import (
    canonical_for_write,
    canonical_path,
    containing_root,
    display_path,
    drive_of,
    escapes_working_directory,
    expand_path,
    is_leaf_symlink,
    is_subpath_of_any,
    is_unc_path,
    is_within,
    nearest_existing_ancestor,
    normalize_for_match,
    path_spellings,
    relative_to_roots,
    same_drive,
    spellings_contained,
    to_posix,
)

__all__ = [
    "canonical_for_write",
    "canonical_path",
    "containing_root",
    "display_path",
    "drive_of",
    "escapes_working_directory",
    "expand_path",
    "is_leaf_symlink",
    "is_subpath_of_any",
    "is_unc_path",
    "is_within",
    "nearest_existing_ancestor",
    "normalize_for_match",
    "path_spellings",
    "relative_to_roots",
    "same_drive",
    "spellings_contained",
    "to_posix",
]
