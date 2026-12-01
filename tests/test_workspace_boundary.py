"""Boundary Checker：工作根判定 + 敏感路径（即使落在根内也要拒绝）。"""
from types import SimpleNamespace

import pytest

import workspace
from workspace.boundary import checkBoundary, dynamicSensitivePatterns, matchesSensitive


@pytest.fixture
def paths(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    return SimpleNamespace(root=root, outside=outside, tmp=tmp_path)


def test_inside_root(paths):
    target = paths.root / "sub" / "a.txt"
    target.parent.mkdir()
    result = checkBoundary(target, (paths.root,))
    assert result.inside is True
    assert result.reason == "inside_working_directory"
    assert result.root == workspace.canonical_path(paths.root)


def test_root_itself_is_inside(paths):
    assert checkBoundary(paths.root, (paths.root,)).inside is True


def test_outside_root_explains_add_dir(paths):
    result = checkBoundary(paths.outside / "a.txt", (paths.root,), access="write")
    assert result.inside is False
    assert result.reason == "outside_working_directory"
    assert "/add-dir" in (result.message or "")


def test_no_roots(paths):
    result = checkBoundary(paths.root / "a.txt", ())
    assert result.inside is False
    assert result.reason == "no_working_directories"


def test_multiple_roots(paths):
    extra = paths.tmp / "extra"
    extra.mkdir()
    assert checkBoundary(extra / "a.txt", (paths.root, extra)).inside is True


def test_sensitive_env_file_inside_root(paths):
    env = paths.root / ".env"
    env.write_text("DEEPSEEK_API_KEY=xxx", encoding="utf-8")
    assert matchesSensitive(env, workspace.DEFAULT_SENSITIVE_PATTERNS) is True
    # 在根内也一样敏感
    assert checkBoundary(env, (paths.root,)).inside is True


def test_sensitive_ssh_key_inside_root(paths):
    key = paths.root / ".ssh" / "id_rsa"
    key.parent.mkdir()
    key.write_text("key", encoding="utf-8")
    assert matchesSensitive(key, workspace.DEFAULT_SENSITIVE_PATTERNS) is True


def test_agent_state_directory_is_sensitive(paths, monkeypatch, tmp_path):
    home = tmp_path / "home" / ".bug_repair_agent"
    home.mkdir(parents=True)
    monkeypatch.setenv("BUG_REPAIR_AGENT_HOME", str(home))

    patterns = workspace.DEFAULT_SENSITIVE_PATTERNS + dynamicSensitivePatterns()
    assert matchesSensitive(home, patterns) is True
    assert matchesSensitive(home / "cost" / "s1.json", patterns) is True
    assert matchesSensitive(home / "trust.json", patterns) is True


def test_project_sessions_directory_is_sensitive(paths, monkeypatch, tmp_path):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setattr("session_store.SESSIONS_DIR", sessions)

    patterns = workspace.DEFAULT_SENSITIVE_PATTERNS + dynamicSensitivePatterns()
    assert matchesSensitive(sessions / "abc.json", patterns) is True


def test_regular_file_is_not_sensitive(paths):
    target = paths.root / "notes.md"
    target.write_text("hello", encoding="utf-8")
    assert matchesSensitive(target, workspace.DEFAULT_SENSITIVE_PATTERNS) is False
