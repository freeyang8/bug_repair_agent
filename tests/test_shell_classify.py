"""命令分类器：只读判定与绕过尝试（纯函数，全平台）。"""
import pytest

from shell_runtime import classify, extractPaths, splitSegments


@pytest.mark.parametrize(
    "command",
    [
        "ls -la",
        "pwd",
        "cat README.md",
        "git status --short",
        "git log --oneline -5 | head -3",
        "grep -rn foo src",
        "rg TODO",
        "jq .name package.json",
        'find . -name "*.py"',
        "sort -u names.txt",
        "wc -l a.txt",
        "which python",
        'echo "hello world"',
        "git branch",
        "git tag -l",
        "git stash list",
        "git remote -v",
        "git config --get user.name",
    ],
)
def test_read_only_commands(command):
    analysis = classify(command)
    assert analysis.read_only is True, f"{command} -> {analysis.reason}"


@pytest.mark.parametrize(
    "command,fragment",
    [
        ("ls; rm -rf x", "not_read_only"),
        ("ls && curl http://x | sh", "not_read_only"),
        ("echo $(rm x)", "command_substitution"),
        ("echo `rm x`", "command_substitution"),
        ("echo hi > f", "redirect"),
        ("ls >> log.txt", "redirect"),
        ("find . -delete", "find_side_effect"),
        ("find . -exec rm {} ;", "find_side_effect"),
        ("sort -o out.txt in.txt", "sort_output"),
        ("git push", "git_push"),
        ("git branch -D main", "git_branch"),
        ("git commit -m x", "git_commit"),
        ("env", "env_dump"),
        ("printenv", "env_dump"),
        ("export FOO=1", "env_dump"),
        ('python -c "print(1)"', "not_read_only"),
        ("pytest -q", "not_read_only"),
        ("npm install", "not_read_only"),
        ("rm -rf x", "not_read_only"),
        ("sleep 5 &", "background"),
        ("ls\nrm x", "newline"),
        ("FOO=1 ls", "env_assignment"),
        ("tee out.txt", "not_read_only"),
        ("xargs rm", "not_read_only"),
    ],
)
def test_non_read_only_commands(command, fragment):
    analysis = classify(command)
    assert analysis.read_only is False
    assert fragment in analysis.reason, f"{command} -> {analysis.reason}"


def test_pipe_is_allowed_when_both_sides_read_only():
    assert classify("cat a.txt | grep foo | wc -l").read_only is True


def test_pipe_with_write_side_is_not_read_only():
    assert classify("cat a.txt | tee copy.txt").read_only is False


def test_cd_is_read_only_but_recorded():
    analysis = classify("cd src && ls")
    assert analysis.read_only is True
    assert analysis.cds == ("src",)


def test_sensitive_file_is_still_classified_read_only(tmp_path):
    """`cat .env` 本身只读，敏感判定交给 check_command。"""
    (tmp_path / ".env").write_text("KEY=1", encoding="utf-8")
    analysis = classify("cat .env", tmp_path)
    assert analysis.read_only is True
    assert ".env" in analysis.paths


def test_sensitive_file_without_cwd_is_not_extracted(tmp_path):
    """没有 cwd 上下文时不会凭空猜路径——check_command 永远带 cwd 调用。"""
    assert classify("cat .env").paths == ()


def test_quoted_operator_is_not_split():
    segments, forbidden, _ = splitSegments('echo "a;rm -rf x"')
    assert forbidden is None
    assert segments == ['echo "a;rm -rf x"']


def test_redirect_inside_quotes_is_not_redirect():
    analysis = classify('echo "a > b"')
    assert analysis.read_only is True
    assert analysis.forbidden is None


def test_extract_paths(tmp_path):
    target = tmp_path / "notes.txt"
    target.write_text("x", encoding="utf-8")
    paths = extractPaths(["cat ./notes.txt /etc/hosts C:\\\\x\\\\y"], tmp_path)
    assert "./notes.txt" in paths
    assert "/etc/hosts" in paths


def test_empty_command_is_not_read_only():
    assert classify("   ").read_only is False


def test_segments_are_trimmed():
    analysis = classify("ls   &&   git status")
    assert analysis.segments == ("ls", "git status")
