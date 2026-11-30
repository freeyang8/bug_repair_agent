"""统一权限层：deny / ask / allow、敏感路径、符号链接、工作目录边界、内容感知。

Read 走 check_read；Write/Edit 走 check_write（内容感知时用 check_tool_write）。
"""
from __future__ import annotations

import fnmatch
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Sequence

from .paths import escapes_working_directory, is_leaf_symlink, is_within, normalize_for_match, relative_to_roots, to_posix
from .types import PERMISSION_MODES, PermissionResult, ToolContext, ToolDefinition, ToolUse

DEFAULT_SENSITIVE_PATTERNS: tuple[str, ...] = (
    "**/.ssh/**",
    "**/.aws/**",
    "**/.gnupg/**",
    "**/.kube/config",
    "**/id_rsa",
    "**/id_ed25519",
    "**/.netrc",
    "**/credentials.json",
)


@dataclass(frozen=True)
class PermissionRule:
    behavior: str
    tool: str = "*"
    pattern: str = "*"
    source: str = "config"

    def __post_init__(self) -> None:
        if self.behavior not in ("allow", "ask", "deny"):
            raise ValueError(f"invalid rule behavior: {self.behavior!r}")

    def matches_tool(self, name: str, aliases: Sequence[str] = ()) -> bool:
        target = (self.tool or "*").strip().lower()
        if target in ("", "*"):
            return True
        return target in {name.lower(), *[alias.lower() for alias in aliases]}

    def matches_path(self, path, roots: Sequence) -> bool:
        pattern = (self.pattern or "*").strip()
        if pattern in ("", "*"):
            return True
        if os.name == "nt":
            pattern = pattern.replace("\\", "/").lower()
        candidates = [normalize_for_match(path)]
        relative = relative_to_roots(path, roots)
        if relative:
            text = to_posix(relative)
            candidates.append(text.lower() if os.name == "nt" else text)
        candidates.append(os.path.basename(str(path)).lower() if os.name == "nt" else os.path.basename(str(path)))
        return any(fnmatch.fnmatch(candidate, pattern) for candidate in candidates)


@dataclass
class ContentVerdict:
    behavior: str = "allow"
    message: str | None = None
    content: str | None = None


class PermissionManager:
    def __init__(
        self,
        rules: Iterable[PermissionRule | tuple] = (),
        *,
        mode: str = "acceptEdits",
        restricted: bool = False,
        block_reads_outside: bool = False,
        block_writes_outside: bool = False,
        sensitive_patterns: Iterable[str] | None = None,
        content_policies: Iterable[Callable] = (),
    ) -> None:
        if mode not in PERMISSION_MODES:
            raise ValueError(f"unknown permission mode: {mode!r}")
        self.rules = [self._coerce(rule) for rule in rules]
        self.mode = mode
        self.restricted = bool(restricted)
        self.block_reads_outside = bool(block_reads_outside)
        self.block_writes_outside = bool(block_writes_outside)
        self.sensitive_patterns = tuple(
            DEFAULT_SENSITIVE_PATTERNS if sensitive_patterns is None else sensitive_patterns
        )
        self.content_policies = list(content_policies)

    @staticmethod
    def _coerce(rule) -> PermissionRule:
        if isinstance(rule, PermissionRule):
            return rule
        if isinstance(rule, dict):
            return PermissionRule(**rule)
        behavior, tool, pattern = rule
        return PermissionRule(str(behavior), str(tool), str(pattern))

    # ---------------------------------------------------------- 规则

    def add_rule(self, rule: PermissionRule | tuple) -> None:
        self.rules.append(self._coerce(rule))

    def _match_rule(
        self, behavior: str, name: str, aliases: Sequence[str], path, roots: Sequence
    ) -> PermissionRule | None:
        for rule in self.rules:
            if rule.behavior != behavior:
                continue
            if not rule.matches_tool(name, aliases):
                continue
            if not rule.matches_path(path, roots):
                continue
            return rule
        return None

    def is_sensitive(self, path) -> bool:
        candidates = [normalize_for_match(path)]
        raw = str(path).replace("\\", "/")
        candidates.append(raw.lower() if os.name == "nt" else raw)
        for pattern in self.sensitive_patterns:
            normalized = pattern.replace("\\", "/")
            if os.name == "nt":
                normalized = normalized.lower()
            if any(fnmatch.fnmatch(candidate, normalized) for candidate in candidates):
                return True
        return False

    # ---------------------------------------------------------- 读权限

    def check_read(
        self,
        name: str,
        aliases: Sequence[str],
        path,
        context: ToolContext,
    ) -> PermissionResult:
        roots = context.roots()
        rule = self._match_rule("deny", name, aliases, path, roots)
        if rule is not None:
            return PermissionResult.deny(
                f"Permission to read {path} has been denied by rule.", rule=str(rule), reason="deny_rule"
            )
        if self.is_sensitive(path):
            return PermissionResult.deny(
                f"Reading sensitive path is not allowed: {path}", reason="sensitive_path"
            )
        outside = escapes_working_directory(path, roots)
        if outside and (context.restricted or self.restricted or self.block_reads_outside):
            return PermissionResult.deny(
                f"Reading outside the working directory is blocked: {path}",
                reason="outside_working_directory",
            )

        ask_rule = self._match_rule("ask", name, aliases, path, roots)
        if ask_rule is not None:
            return PermissionResult.ask(
                f"Reading {path} requires approval.", reason="ask_rule"
            )
        allow_rule = self._match_rule("allow", name, aliases, path, roots)
        if allow_rule is not None:
            return PermissionResult.allow(reason="allow_rule")
        if context.permission_mode == "bypassPermissions":
            return PermissionResult.allow(reason="bypass")
        if not outside:
            return PermissionResult.allow(reason="inside_working_directory")
        return PermissionResult.ask(
            f"Reading outside the working directory requires approval: {path}",
            reason="outside_working_directory",
        )

    # ---------------------------------------------------------- 写权限

    def check_write(
        self,
        name: str,
        aliases: Sequence[str],
        path,
        context: ToolContext,
        *,
        content: str | None = None,
        replaces: str | None = None,
    ) -> PermissionResult:
        roots = context.roots()
        rule = self._match_rule("deny", name, aliases, path, roots)
        if rule is not None:
            return PermissionResult.deny(
                f"Permission to modify {path} has been denied by rule.", rule=str(rule), reason="deny_rule"
            )
        if self.is_sensitive(path):
            return PermissionResult.deny(
                f"Modifying sensitive path is not allowed: {path}", reason="sensitive_path"
            )
        if is_leaf_symlink(path):
            return PermissionResult.deny(
                f"Refusing to write through a symbolic link: {path}", reason="symlink"
            )
        if context.is_plan_mode:
            return PermissionResult.deny(
                "Plan mode does not allow file modifications.", reason="plan_mode"
            )
        outside = escapes_working_directory(path, roots)
        if outside and (context.restricted or self.restricted or self.block_writes_outside):
            return PermissionResult.deny(
                f"Writing outside the working directory is blocked: {path}",
                reason="outside_working_directory",
            )

        ask_rule = self._match_rule("ask", name, aliases, path, roots)
        if ask_rule is not None:
            return PermissionResult.ask(
                f"Modifying {path} requires approval.", reason="ask_rule"
            )
        allow_rule = self._match_rule("allow", name, aliases, path, roots)
        if allow_rule is not None:
            return PermissionResult.allow(reason="allow_rule")
        if context.permission_mode == "bypassPermissions":
            return PermissionResult.allow(reason="bypass")
        if context.permission_mode == "acceptEdits" and not outside:
            return PermissionResult.allow(reason="accept_edits")
        return PermissionResult.ask(
            f"Modifying {path} requires approval.", reason="default_write"
        )

    # ---------------------------------------------------------- 内容感知

    def check_tool_write(
        self,
        definition: ToolDefinition,
        payload: dict,
        spec: dict,
        context: ToolContext,
        tool_use: ToolUse,
    ) -> PermissionResult:
        """kIe 的职责：先判路径写权限，再让内容策略参与判定/改写。"""
        path_text = definition.path_for(payload, context)
        if path_text is None:
            return PermissionResult.allow(reason="no_path")
        path = Path(path_text)
        base = self.check_write(
            definition.name,
            definition.aliases,
            path,
            context,
            content=payload.get(spec.get("field") or "content"),
            replaces=spec.get("replaces"),
        )
        if not base.allowed:
            return base

        field = spec.get("field") or "content"
        content = payload.get(field)
        rewritten = None
        for policy in self.content_policies:
            verdict = policy(definition.name, path, content, spec.get("replaces"))
            if verdict is None:
                continue
            if verdict.behavior != "allow":
                return PermissionResult(
                    verdict.behavior,
                    message=verdict.message,
                    reason="content_policy",
                )
            if verdict.content is not None and verdict.content != content:
                rewritten = verdict.content

        if rewritten is not None:
            updated = dict(payload)
            updated[field] = rewritten
            return PermissionResult.allow(reason=base.reason, updated_input=updated)
        return base

    # ---------------------------------------------------------- 便捷判断

    def can_write_without_asking(self, path, context: ToolContext) -> bool:
        return self.check_write("Write", (), path, context).allowed

    def roots_summary(self, context: ToolContext) -> list[str]:
        return [str(root) for root in context.roots()]
