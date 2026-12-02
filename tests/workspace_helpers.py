"""Workspace 测试辅助：跨平台的目录链接（Windows 用 junction，无需开发者模式）。"""
import os
import subprocess
from pathlib import Path

import pytest


def makeDirLink(link: Path, target: Path) -> Path:
    """建一个指向目录的链接；当前环境不支持则跳过用例。"""
    link = Path(link)
    target = Path(target)
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True
        )
        if result.returncode != 0:
            pytest.skip("cannot create junction: " + result.stdout.decode("mbcs", "ignore")[:80])
        return link
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:  # pragma: no cover - 平台能力差异
        pytest.skip(f"symlink not available: {exc}")
    return link


def makeFileLink(link: Path, target: Path) -> Path:
    """建一个指向文件的符号链接；Windows 普通用户通常建不了，直接跳过。"""
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"file symlink not available: {exc}")
    return link
