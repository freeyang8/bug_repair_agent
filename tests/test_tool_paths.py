"""统一路径层：绝对化、边界判断、拼写、符号链接。"""
import os
from pathlib import Path

import pytest

from tool_runtime.paths import (
    canonical_path,
    display_path,
    escapes_working_directory,
    expand_path,
    is_leaf_symlink,
    is_within,
    path_spellings,
    relative_to_roots,
)


def test_expand_path_relative_and_empty(tmp_path):
    assert expand_path("", tmp_path) == Path(os.path.abspath(tmp_path))
    assert expand_path(None, tmp_path) == Path(os.path.abspath(tmp_path))
    assert expand_path("a/b.txt", tmp_path) == Path(os.path.abspath(tmp_path / "a" / "b.txt"))


def test_expand_path_normalizes_dotdot(tmp_path):
    target = expand_path("inner/../a.txt", tmp_path)
    assert target == Path(os.path.abspath(tmp_path / "a.txt"))


def test_expand_path_absolute_untouched(tmp_path):
    absolute = tmp_path / "x.txt"
    assert expand_path(str(absolute), tmp_path) == Path(os.path.abspath(absolute))


def test_is_within_and_escape(tmp_path):
    inside = tmp_path / "dir" / "a.txt"
    inside.parent.mkdir(parents=True, exist_ok=True)
    inside.write_text("x", encoding="utf-8")
    assert is_within(inside, (tmp_path,)) is True
    assert escapes_working_directory(inside, (tmp_path,)) is False

    outside = tmp_path.parent / f"{tmp_path.name}-sibling.txt"
    assert is_within(outside, (tmp_path,)) is False
    assert escapes_working_directory(outside, (tmp_path,)) is True


def test_prefix_sibling_is_not_within(tmp_path):
    # C:\foo 不能匹配 C:\foobar
    sibling = Path(str(tmp_path) + "-other")
    assert is_within(sibling, (tmp_path,)) is False


def test_multiple_roots(tmp_path):
    first = tmp_path / "a"
    second = tmp_path / "b"
    first.mkdir()
    second.mkdir()
    target = second / "f.txt"
    target.write_text("x", encoding="utf-8")
    assert is_within(target, (first,)) is False
    assert is_within(target, (first, second)) is True


def test_relative_to_roots(tmp_path):
    target = tmp_path / "sub" / "a.txt"
    target.parent.mkdir()
    target.write_text("x", encoding="utf-8")
    relative = relative_to_roots(target, (tmp_path,))
    assert relative is not None
    assert relative.replace("\\", "/") == "sub/a.txt"
    assert relative_to_roots(tmp_path.parent / "x", (tmp_path,)) is None


def test_display_path(tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("x", encoding="utf-8")
    assert display_path(target, (tmp_path,)) == "a.txt"
    assert "\\" not in display_path(target, ())


def test_path_spellings(tmp_path):
    target = tmp_path / "MixedCase.txt"
    target.write_text("x", encoding="utf-8")
    spellings = path_spellings(target)
    assert str(target) in spellings
    assert any("/" in item for item in spellings)
    if os.name == "nt":
        assert any(item == item.lower() for item in spellings)


def test_leaf_symlink(tmp_path):
    target = tmp_path / "real.txt"
    target.write_text("x", encoding="utf-8")
    link = tmp_path / "link.txt"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlink not available")
    assert is_leaf_symlink(link) is True
    assert is_leaf_symlink(target) is False
    # 符号链接指向的目标仍在工作目录内
    assert is_within(link, (tmp_path,)) is True
    assert canonical_path(link) == canonical_path(target)
