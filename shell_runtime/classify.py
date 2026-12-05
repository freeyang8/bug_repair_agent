"""命令分类器：纯函数、数据表驱动、可审计。

只回答一个问题：**这条命令是不是"只读"**。它不做路径级判定（敏感文件、工作根边界），
那部分需要 cwd/roots，放在 `tool_runtime.permissions.check_command` 里做。

判定原则：任何能写文件、能联网、能执行子进程、能改变 shell 状态的结构，都不是只读。
宁可多问一次，也不要把 `ls; rm -rf x` 判成只读。
"""
from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path

# 目录/文件查看、搜索、文本处理：默认只读，无附加条件
_READ_ONLY = frozenset(
    """
    ls dir pwd cat head tail wc nl cut tr uniq od file stat du df basename dirname
    which type echo printf true false grep egrep fgrep rg jq
    """.split()
)

# 会泄露环境变量结构，永远不进只读表
_NEVER_READ_ONLY = frozenset({"env", "printenv", "set", "export", "declare", "typeset", "alias"})

_FIND_FORBIDDEN = ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprintf")
_SORT_FORBIDDEN = ("-o", "--output")

# ---------------------------------------------------------------- 只读测试
#
# 唯一的一类"跑代码但仍按只读处理"的命令：`pytest <测试路径>` 与
# `python -m pytest <测试路径>`。它必须显式开关（classify(..., test_runs=True)），
# 默认关闭——真实会话里跑测试仍然走审批，只有评测这种没有审批通道的场景才打开。
#
# 收窄条件（缺一不可）：
#   1. 入口只能是 pytest 本身，或 `python -m pytest`；
#   2. 至少有一个位置参数指向测试路径（`tests/`、`test_*.py`、`*_test.py`）；
#   3. 不出现会写文件或加载任意插件的参数（`--basetemp`、`-o`、`-p` …）。
_TEST_ENTRYPOINTS = frozenset({"pytest"})
_TEST_LAUNCHERS = frozenset({"python", "python3", "py"})
_PYTEST_WRITE_FLAGS = (
    "--basetemp",
    "--junitxml",
    "--junit-xml",
    "--html",
    "--cov-report",
    "--result-log",
    "--pastebin",
    "--log-file",
    "--override-ini",
    "--plugin",
    "-o",
    "-p",
)
# 这些参数后面跟一个值，值不是测试路径，不能拿去做路径判定
_PYTEST_VALUE_FLAGS = frozenset(
    {
        "-k",
        "-m",
        "-r",
        "-W",
        "-n",
        "-c",
        "--tb",
        "--maxfail",
        "--durations",
        "--timeout",
        "--rootdir",
        "--ignore",
        "--ignore-glob",
        "--deselect",
        "--color",
        "--log-level",
        "--capture",
        "--import-mode",
        "--cov",
        "--cov-report",
    }
)

# `cmd 2>&1` / `cmd 1>&2` 只是把 stderr 并到 stdout，不落盘，不算重定向
_FD_DUP_RE = re.compile(r"(^|\s)[12]>&[12](?=\s|$)")

_GIT_READ_ONLY = frozenset(
    """
    status log diff show rev-parse rev-list ls-files show-ref describe blame cat-file whatchanged
    """.split()
)
_GIT_CONFIG_READ = ("--get", "--list", "--get-all", "--get-regexp")
# git 全局选项里有值的这些：跳过它们和值，才能找到真正的子命令（如 `git -C repo log`）
_GIT_GLOBAL_WITH_VALUE = ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path")

# pip 里只读的子命令；install/uninstall/download 等仍然要审批
_PIP_READ_ONLY = frozenset({"list", "show", "freeze", "--version", "-V"})

# `2>/dev/null` / `> /dev/null` / `2>NUL` 不落盘，不算危险重定向
_NULL_REDIRECT_RE = re.compile(
    r"(?:^|\s)[12]?\s*[<>]\s*(?:/dev/null|NUL)(?=\s|$)", re.IGNORECASE
)

_PATH_LIKE = re.compile(r"^(?:/|\./|\.\./|~|[A-Za-z]:[\\/]|\\\\)")


@dataclass(frozen=True)
class CommandAnalysis:
    """一次分类的完整结果，直接可进审计（reason 是给人和模型的解释）。"""

    command: str
    segments: tuple[str, ...] = ()
    read_only: bool = False
    reason: str = ""
    paths: tuple[str, ...] = ()
    forbidden: str | None = None
    cds: tuple[str, ...] = ()
    head: str = ""

    def to_dict(self) -> dict:
        return {
            "read_only": self.read_only,
            "reason": self.reason,
            "forbidden": self.forbidden,
            "segments": list(self.segments),
            "paths": list(self.paths),
            "cds": list(self.cds),
            "head": self.head,
        }


# ---------------------------------------------------------------- 扫描


def splitSegments(command: str) -> tuple[list[str], str | None, list[str]]:
    """按顶层控制运算符切段，同时抓结构级危险。

    返回 (segments, forbidden, cds)。引号内、转义后、括号内的运算符不切。
    """
    segments: list[str] = []
    buffer: list[str] = []
    quote: str | None = None
    escaped = False
    depth = 0
    forbidden: str | None = None

    text = str(command or "")
    index = 0
    while index < len(text):
        char = text[index]
        nxt = text[index + 1] if index + 1 < len(text) else ""

        if escaped:
            buffer.append(char)
            escaped = False
            index += 1
            continue
        if char == "\\" and quote != "'":
            buffer.append(char)
            escaped = True
            index += 1
            continue
        if quote:
            buffer.append(char)
            if char == quote:
                quote = None
            index += 1
            continue
        if char in ("'", '"'):
            buffer.append(char)
            quote = char
            index += 1
            continue
        if char == "`":
            forbidden = forbidden or "command_substitution"
            buffer.append(char)
            index += 1
            continue
        if char == "$" and nxt == "(":
            forbidden = forbidden or "command_substitution"
            buffer.append(char)
            index += 1
            continue
        if char in ("<", ">"):
            forbidden = forbidden or "redirect"
            buffer.append(char)
            index += 1
            continue
        if char in ("\n", "\r"):
            forbidden = forbidden or "newline"
            buffer.append(" ")
            index += 1
            continue
        if char == "(":
            depth += 1
            buffer.append(char)
            index += 1
            continue
        if char == ")":
            depth = max(0, depth - 1)
            buffer.append(char)
            index += 1
            continue
        if depth == 0 and char in (";", "&", "|"):
            operator = char
            if char == "&" and nxt == "&":
                operator = "&&"
            elif char == "|" and nxt == "|":
                operator = "||"
            elif char == "&":
                forbidden = forbidden or "background"
            elif char == "|" and nxt == "&":
                forbidden = forbidden or "background"
            segments.append("".join(buffer).strip())
            buffer = []
            index += len(operator)
            continue
        buffer.append(char)
        index += 1

    segments.append("".join(buffer).strip())
    segments = [item for item in segments if item]
    cds = []
    for segment in segments:
        tokens = _tokens(segment)
        if tokens and tokens[0] == "cd":
            cds.append(tokens[1] if len(tokens) > 1 else "~")
    return segments, forbidden, cds


def _tokens(segment: str) -> list[str]:
    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        return segment.split()


def _strip_quotes(token: str) -> str:
    return token.strip().strip("'\"")


def _stripFdDup(command: str) -> str:
    """去掉 `2>&1` / `1>&2` 这类 fd 复制，避免被当成重定向。"""
    return _FD_DUP_RE.sub(r"\1", str(command or ""))


def _stripNullRedirect(command: str) -> str:
    """去掉写向 /dev/null（或 Windows NUL）的重定向；其它重定向仍然危险。"""
    return _NULL_REDIRECT_RE.sub(" ", str(command or ""))


def _isTestPath(value: str) -> bool:
    text = _strip_quotes(value).replace("\\", "/")
    if "::" in text:
        text = text.split("::", 1)[0]
    base = text.rsplit("/", 1)[-1]
    return (
        "tests/" in text
        or text.startswith("tests")
        or base.startswith("test_")
        or base.endswith("_test.py")
    )


def isReadOnlyTestRun(segment: str) -> bool:
    """`pytest <测试路径>` / `python -m pytest <测试路径>` 且没有写文件类参数。"""
    tokens = [_strip_quotes(item) for item in _tokens(segment)]
    if not tokens:
        return False
    head = Path(tokens[0]).name.lower()
    if head.endswith(".exe"):
        head = head[:-4]
    if head in _TEST_ENTRYPOINTS:
        rest = tokens[1:]
    elif head in _TEST_LAUNCHERS and tokens[1:3] == ["-m", "pytest"]:
        rest = tokens[3:]
    else:
        return False

    test_paths = 0
    index = 0
    while index < len(rest):
        token = rest[index]
        if token.startswith("-"):
            if any(token == flag or token.startswith(flag + "=") for flag in _PYTEST_WRITE_FLAGS):
                return False
            index += 2 if token in _PYTEST_VALUE_FLAGS else 1
            continue
        if not _isTestPath(token):
            return False
        test_paths += 1
        index += 1
    return test_paths > 0


# ---------------------------------------------------------------- 只读判定


def _git_subcommand_index(tokens: list[str]) -> int:
    """跳过 git 全局选项，返回子命令下标；找不到返回 len(tokens)。"""
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token in _GIT_GLOBAL_WITH_VALUE:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        break
    return index


def _git_read_only(tokens: list[str]) -> tuple[bool, str]:
    index = _git_subcommand_index(tokens)
    if index >= len(tokens):
        return False, "git_without_subcommand"
    sub = tokens[index]
    rest = tokens[index + 1:]
    if sub in _GIT_READ_ONLY:
        return True, "git_read_only"
    if sub == "branch":
        return (not any(not item.startswith("-") for item in rest)), "git_branch"
    if sub == "tag":
        listing = not rest or "-l" in rest or "--list" in rest
        return (listing and not any(not item.startswith("-") for item in rest)), "git_tag"
    if sub == "stash":
        return (rest[:1] == ["list"]), "git_stash"
    if sub == "remote":
        return (rest[:1] in (["-v"], ["show"], ["get-url"])), "git_remote"
    if sub == "config":
        return (any(item in _GIT_CONFIG_READ for item in rest)), "git_config"
    return False, f"git_{sub}"


def _sed_writes(tokens: list[str]) -> bool:
    """`sed -i` / `sed -ni` / `--in-place` 会写回文件。"""
    for token in tokens[1:]:
        if token == "--in-place" or token.startswith("--in-place="):
            return True
        if token.startswith("-") and not token.startswith("--") and "i" in token[1:]:
            return True
    return False


def _pip_read_only(tokens: list[str]) -> bool:
    return bool(tokens[1:2]) and tokens[1] in _PIP_READ_ONLY


def _isTrustedPythonInline(segment: str) -> bool:
    """`python -c "..."` 只有在评测这种显式开关下才按只读处理（代码本身可写文件）。"""
    tokens = [_strip_quotes(item) for item in _tokens(segment)]
    if not tokens:
        return False
    head = Path(tokens[0]).name.lower()
    if head.endswith(".exe"):
        head = head[:-4]
    return head in _TEST_LAUNCHERS and tokens[1:2] == ["-c"]


_RM_FLAGS = frozenset(
    {
        "-f", "--force", "-r", "-R", "--recursive", "-rf", "-fr", "-v", "--verbose",
        "-i", "--interactive", "-d", "--dir",
    }
)


def removeTargets(segment: str) -> list[str] | None:
    """如果是简单 `rm` 命令，返回要删除的路径参数；否则返回 None。"""
    tokens = _tokens(segment)
    if not tokens:
        return None
    if Path(_strip_quotes(tokens[0])).name.lower() != "rm":
        return None
    targets: list[str] = []
    for token in tokens[1:]:
        if token.startswith("-"):
            if token == "--no-preserve-root":
                return None
            continue
        targets.append(_strip_quotes(token))
    return targets or None


def _segment_read_only(
    segment: str, *, test_runs: bool = False, trusted_python: bool = False
) -> tuple[bool, str]:
    tokens = _tokens(segment)
    if not tokens:
        return False, "empty"
    # 允许前置的 VAR=value 前缀，但它会改变环境，按非只读处理更安全
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[0]):
        return False, "env_assignment"
    if test_runs and isReadOnlyTestRun(segment):
        return True, "read_only_test"
    if trusted_python and _isTrustedPythonInline(segment):
        return True, "trusted_python"
    cmd = Path(_strip_quotes(tokens[0])).name.lower()
    if cmd.endswith(".exe"):
        cmd = cmd[:-4]

    if cmd in _NEVER_READ_ONLY:
        return False, f"env_dump:{cmd}"
    if cmd == "git":
        return _git_read_only(tokens)
    if cmd == "find":
        if any(item in _FIND_FORBIDDEN for item in tokens[1:]):
            return False, "find_side_effect"
        return True, "read_only"
    if cmd == "sort":
        if any(item in _SORT_FORBIDDEN or item.startswith("--output=") for item in tokens[1:]):
            return False, "sort_output"
        return True, "read_only"
    if cmd == "sed":
        if _sed_writes(tokens):
            return False, "sed_in_place"
        return True, "read_only"
    if cmd == "pip":
        return (_pip_read_only(tokens), "read_only" if _pip_read_only(tokens) else "not_read_only:pip")
    if cmd == "cd":
        return True, "cd"
    if cmd in _READ_ONLY:
        return True, "read_only"
    return False, f"not_read_only:{cmd}"


def extractPaths(segments: list[str], cwd: str | os.PathLike | None = None) -> tuple[str, ...]:
    """挑出"看起来像路径"的参数，供上层做敏感路径与边界判定。"""
    base = Path(cwd) if cwd else None
    found: list[str] = []
    for segment in segments:
        for token in _tokens(segment):
            value = _strip_quotes(token)
            if not value or value.startswith("-"):
                continue
            is_path = bool(_PATH_LIKE.match(value)) or "/" in value or "\\" in value
            if not is_path and base is not None and "/" not in value and "\\" not in value:
                try:
                    is_path = (base / value).exists()
                except OSError:
                    is_path = False
            if is_path and value not in found:
                found.append(value)
    return tuple(found)


def classify(
    command: str,
    cwd: str | os.PathLike | None = None,
    *,
    test_runs: bool = False,
    trusted_python: bool = False,
) -> CommandAnalysis:
    """唯一的分类入口：结构检查 → 逐段只读判定 → 路径提取。

    `test_runs=True` 时把「只读测试」也算作只读；`trusted_python=True` 时
    `python -c` 也算只读。两者都默认关闭，只有评测这种没有审批通道的场景才打开。
    """
    raw = str(command or "").strip()
    text = _stripNullRedirect(raw)
    if not text:
        return CommandAnalysis(command=raw, read_only=False, reason="empty_command")

    segments, forbidden, cds = splitSegments(_stripFdDup(text))
    head = segments[0] if segments else text
    paths = extractPaths(segments, cwd)

    if forbidden:
        return CommandAnalysis(
            command=raw,
            segments=tuple(segments),
            read_only=False,
            reason=forbidden,
            paths=paths,
            forbidden=forbidden,
            cds=tuple(cds),
            head=head,
        )

    for segment in segments:
        ok, reason = _segment_read_only(
            segment, test_runs=test_runs, trusted_python=trusted_python
        )
        if not ok:
            return CommandAnalysis(
                command=raw,
                segments=tuple(segments),
                read_only=False,
                reason=reason,
                paths=paths,
                cds=tuple(cds),
                head=head,
            )

    return CommandAnalysis(
        command=raw,
        segments=tuple(segments),
        read_only=True,
        reason="read_only",
        paths=paths,
        cds=tuple(cds),
        head=head,
    )
