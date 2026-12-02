"""Path Resolver：不存在的目标、真实路径、拼写全集、平台差异。"""
import os
from types import SimpleNamespace

import pytest

from workspace import paths as ws_paths
from workspace_helpers import makeDirLink


@pytest.fixture
def paths(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    return SimpleNamespace(root=root, outside=outside, tmp=tmp_path)


def test_nonexistent_target_resolves_through_existing_ancestor(paths):
    target = paths.root / "a" / "b" / "new.txt"
    assert not target.exists()
    canonical = ws_paths.canonical_for_write(target)
    assert canonical == ws_paths.canonical_path(paths.root) / "a" / "b" / "new.txt"


def test_nonexistent_target_stays_inside_root(paths):
    target = paths.root / "deep" / "new.txt"
    assert ws_paths.spellings_contained(target, (paths.root,)) is True


def test_dotdot_escape_is_detected(paths):
    escaped = ws_paths.expand_path("../outside/x.txt", paths.root)
    assert ws_paths.is_within(escaped, (paths.root,)) is False
    assert ws_paths.spellings_contained(escaped, (paths.root,)) is False


def test_prefix_sibling_is_not_within(paths):
    sibling = paths.tmp / "root-other"
    sibling.mkdir()
    target = sibling / "a.txt"
    assert ws_paths.is_within(target, (paths.root,)) is False
    assert ws_paths.spellings_contained(target, (paths.root,)) is False


def test_same_prefix_string_is_not_containment(paths):
    """D:/proj/root 与 D:/proj/root-outside 只在字符串上前缀相同。"""
    decoy = paths.tmp / (paths.root.name + "-outside")
    decoy.mkdir()
    target = decoy / "a.txt"
    # 字符串前缀确实一样，但真实路径不在根内
    assert str(target).startswith(str(paths.root)) is True
    assert ws_paths.is_within(target, (paths.root,)) is False
    assert ws_paths.spellings_contained(target, (paths.root,)) is False


def test_directory_link_escape_is_detected(paths):
    """目录链接（Windows junction）指向根外：真实路径必须被判成根外。"""
    link = makeDirLink(paths.root / "link", paths.outside)
    target = link / "a.txt"
    assert ws_paths.is_within(target, (paths.root,)) is False
    assert ws_paths.spellings_contained(target, (paths.root,)) is False
    assert ws_paths.containing_root(target, (paths.root,)) is None
    # 写入目标同样解析到真实落点
    assert ws_paths.canonical_for_write(target) == (
        ws_paths.canonical_path(paths.outside) / "a.txt"
    )


def test_containing_root(paths):
    inside = paths.root / "sub" / "f.txt"
    inside.parent.mkdir()
    inside.write_text("x", encoding="utf-8")
    assert ws_paths.containing_root(inside, (paths.root, paths.outside)) == ws_paths.canonical_path(
        paths.root
    )
    assert ws_paths.containing_root(paths.outside / "f.txt", (paths.root,)) is None


def test_expand_path_defaults_to_cwd(paths):
    assert ws_paths.expand_path("", paths.root) == ws_paths.expand_path(paths.root)
    assert ws_paths.expand_path(None, paths.root) == ws_paths.expand_path(paths.root)


def test_drive_helpers(paths):
    if os.name != "nt":
        assert ws_paths.same_drive("a", "b") is True
        assert ws_paths.drive_of("/tmp") == ""
        assert ws_paths.is_unc_path("//server/share") is False
        return
    assert ws_paths.drive_of("C:/x") == ws_paths.drive_of("c:/y")
    assert ws_paths.same_drive("C:/x", "D:/y") is False
    assert ws_paths.is_unc_path("\\\\server\\share\\a") is True
    assert ws_paths.is_unc_path("C:/a") is False


def test_tool_runtime_paths_reexports_same_implementation():
    """工具层与 Workspace 必须共用一份路径实现。"""
    import tool_runtime.paths as tool_paths

    assert tool_paths.is_within is ws_paths.is_within
    assert tool_paths.spellings_contained is ws_paths.spellings_contained
