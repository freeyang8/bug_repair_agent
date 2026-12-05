"""Workspace 文件视图：列表、树、预览、搜索、下载与安全目录浏览。"""
import os

import pytest

import session_store
import workspace
from workspace import browse, files


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path / "sessions")
    root = tmp_path / "project"
    root.mkdir()
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("print('hello')\n", encoding="utf-8")
    (root / "README.md").write_text("hello world\nsecond line\n", encoding="utf-8")
    (root / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (root / ".ssh").mkdir()
    (root / ".ssh" / "id_rsa").write_text("key", encoding="utf-8")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "x.js").write_text("hello", encoding="utf-8")
    (root / "binary.bin").write_bytes(b"\x00\x01\x02")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("outside", encoding="utf-8")
    manager = workspace.WorkspaceManager(cwd=root)
    return {
        "tmp": tmp_path,
        "root": root,
        "outside": outside,
        "manager": manager,
        "sid": "s1",
    }


def test_list_directory_is_anchored_and_hides_sensitive(env):
    data = files.listDirectory(env["manager"], env["sid"], "")

    names = {item["name"] for item in data["entries"]}
    assert {"src", "README.md", "binary.bin", "node_modules"} <= names
    assert ".env" not in names
    assert ".ssh" not in names
    assert data["workspace_root"] == str(env["root"].resolve())
    assert data["path"] == ""
    assert data["entries"][0]["type"] == "directory"


def test_list_directory_rejects_escape(env):
    with pytest.raises(workspace.WorkspaceError) as traversal:
        files.listDirectory(env["manager"], env["sid"], "../outside")
    assert traversal.value.code == "workspace_file_outside"

    with pytest.raises(workspace.WorkspaceError) as absolute:
        files.listDirectory(env["manager"], env["sid"], env["outside"])
    assert absolute.value.code == "workspace_file_outside"


def test_sensitive_path_cannot_be_read(env):
    with pytest.raises(workspace.WorkspaceError) as info:
        files.readText(env["manager"], env["sid"], ".env")
    assert info.value.code == "sensitive_path"


def test_read_text_pages_lines(env):
    data = files.readText(env["manager"], env["sid"], "README.md", offset=2, limit=1)

    assert data["lines"] == ["second line"]
    assert data["path"] == "README.md"
    assert data["truncated"] is True


def test_read_text_rejects_binary(env):
    with pytest.raises(workspace.WorkspaceError) as info:
        files.readText(env["manager"], env["sid"], "binary.bin")
    assert info.value.code == "not_text"


def test_search_is_anchored_and_skips_ignored(env):
    data = files.search(env["manager"], env["sid"], "hello")

    paths = {item["path"] for item in data["results"]}
    assert "README.md" in paths
    assert "src/app.py" in paths
    assert all("node_modules" not in item for item in paths)
    assert data["truncated"] is False


def test_tree_depth_and_sensitive_filter(env):
    data = files.tree(env["manager"], env["sid"], depth=1)

    names = {item["name"] for item in data["entries"]}
    assert "src" in names
    assert ".env" not in names
    assert ".ssh" not in names
    src = next(item for item in data["entries"] if item["name"] == "src")
    assert "children" in src


def test_download_target_stays_inside(env):
    target = files.downloadTarget(env["manager"], env["sid"], "README.md")
    assert target == env["root"].resolve() / "README.md"

    with pytest.raises(workspace.WorkspaceError):
        files.downloadTarget(env["manager"], env["sid"], env["outside"] / "secret.txt")


def test_browse_roots_are_configurable(env, monkeypatch):
    host = env["tmp"] / "host"
    host.mkdir()
    (host / "Alpha").mkdir()
    (host / "beta").mkdir()
    (host / "note.txt").write_text("x", encoding="utf-8")
    (host / ".ssh").mkdir()
    monkeypatch.setenv(browse.ENV_BROWSE_ROOTS, str(host))

    data = browse.directoryListing(host)

    assert data["path"] == str(host.resolve())
    assert [item["name"] for item in data["directories"]] == ["Alpha", "beta"]
    assert data["roots"] == [{"name": str(host.resolve()), "path": str(host.resolve())}]


def test_browse_rejects_outside_and_sensitive(env, monkeypatch):
    host = env["tmp"] / "host"
    host.mkdir()
    secret = host / ".ssh"
    secret.mkdir()
    monkeypatch.setenv(browse.ENV_BROWSE_ROOTS, str(host))

    with pytest.raises(workspace.WorkspaceError) as outside:
        browse.directoryListing(env["outside"])
    assert outside.value.code == "outside_browse_roots"

    with pytest.raises(workspace.WorkspaceError) as sensitive:
        browse.directoryListing(secret)
    assert sensitive.value.code == "sensitive_path"


def test_browse_empty_path_returns_roots_and_shortcuts(env, monkeypatch):
    host = env["tmp"] / "host"
    host.mkdir()
    monkeypatch.setenv(browse.ENV_BROWSE_ROOTS, str(host))

    data = browse.directoryListing(None)

    assert data["path"] is None
    assert data["roots"]
    assert any(item["name"] == "主目录" for item in data["shortcuts"])


def test_browse_skips_symlink_directories(env, monkeypatch):
    host = env["tmp"] / "host"
    host.mkdir()
    (host / "real").mkdir()
    try:
        os.symlink(env["outside"], host / "link", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink not available")
    monkeypatch.setenv(browse.ENV_BROWSE_ROOTS, str(host))

    data = browse.directoryListing(host)

    assert [item["name"] for item in data["directories"]] == ["real"]
