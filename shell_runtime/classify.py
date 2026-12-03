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

_GIT_READ_ONLY = frozenset(
    """
    status log diff show rev-parse rev-list ls-files show-ref describe blame cat-file whatchanged
    """.split()
)
_GIT_CONFIG_READ = ("--get", "--list", "--get-all", "--get-regexp")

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


# ---------------------------------------------------------------- 只读判定


def _git_read_only(tokens: list[str]) -> tuple[bool, str]:
    if len(tokens) < 2:
        return False, "git_without_subcommand"
    sub = tokens[1]
    rest = tokens[2:]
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


def _segment_read_only(segment: str) -> tuple[bool, str]:
    tokens = _tokens(segment)
    if not tokens:
        return False, "empty"
    # 允许前置的 VAR=value 前缀，但它会改变环境，按非只读处理更安全
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[0]):
        return False, "env_assignment"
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


def classify(command: str, cwd: str | os.PathLike | None = None) -> CommandAnalysis:
    """唯一的分类入口：结构检查 → 逐段只读判定 → 路径提取。"""
    text = str(command or "").strip()
    if not text:
        return CommandAnalysis(command=text, read_only=False, reason="empty_command")

    segments, forbidden, cds = splitSegments(text)
    head = segments[0] if segments else text
    paths = extractPaths(segments, cwd)

    if forbidden:
        return CommandAnalysis(
            command=text,
            segments=tuple(segments),
            read_only=False,
            reason=forbidden,
            paths=paths,
            forbidden=forbidden,
            cds=tuple(cds),
            head=head,
        )

    for segment in segments:
        ok, reason = _segment_read_only(segment)
        if not ok:
            return CommandAnalysis(
                command=text,
                segments=tuple(segments),
                read_only=False,
                reason=reason,
                paths=paths,
                cds=tuple(cds),
                head=head,
            )

    return CommandAnalysis(
        command=text,
        segments=tuple(segments),
        read_only=True,
        reason="read_only",
        paths=paths,
        cds=tuple(cds),
        head=head,
    )
