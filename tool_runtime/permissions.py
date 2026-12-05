"""统一权限层：deny / ask / allow、敏感路径、符号链接、工作目录边界、内容感知。

与 Workspace 的分工：
  - 工作根集合（cwd + 追加目录）来自 `ToolContext`，由 Workspace Manager 提供
  - 边界判定复用 `workspace.boundary`（真实路径 + 全部拼写，不用字符串前缀）
  - 敏感路径即使落在工作根内也拒绝：Agent 自己的状态目录、会话文件、凭据

判定顺序固定：deny 规则 → 敏感路径 → 叶子符号链接 → plan → 边界 → ask 规则 →
allow 规则 → 权限模式。allow 规则不能绕过 restricted / block_* 这类硬边界，
bypassPermissions 也不能绕过敏感路径与符号链接。
"""
from __future__ import annotations

import fnmatch
import os
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Sequence

from workspace.audit import recordWorkspaceAudit
from workspace.boundary import (
    DEFAULT_SENSITIVE_PATTERNS,
    READ_HINT,
    WRITE_HINT,
    dynamicSensitivePatterns,
    matchesSensitive,
)
from workspace.paths import canonical_path, is_path_under

from .auto_classifier import AutoClassifierError, getAutoClassifier
from .danger import catastrophicCommand
from .errors import PermissionDenied
from .paths import (
    escapes_working_directory,
    expand_path,
    is_leaf_symlink,
    normalize_for_match,
    relative_to_roots,
    to_posix,
)
from .types import PERMISSION_MODES, PermissionResult, ToolContext, ToolDefinition, ToolUse


@dataclass(frozen=True)
class PermissionRule:
    behavior: str
    tool: str = "*"
    pattern: str = "*"
    source: str = "config"
    session_id: str | None = None

    def __post_init__(self) -> None:
        if self.behavior not in ("allow", "ask", "deny"):
            raise ValueError(f"invalid rule behavior: {self.behavior!r}")

    def applies_to_session(self, session_id=None) -> bool:
        """session 层规则只在该会话生效；其余层对所有会话生效。"""
        if self.session_id is None:
            return True
        if session_id is None:
            return False
        return str(self.session_id) == str(session_id)

    def __str__(self) -> str:
        tool = (self.tool or "*").strip() or "*"
        pattern = (self.pattern or "*").strip() or "*"
        if tool == "*" or pattern == "*":
            return tool
        return f"{tool}({pattern})"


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
        test_runs_read_only: bool = False,
        trusted_python: bool = False,
        delete_allow_root: str | None = None,
    ) -> None:
        if mode not in PERMISSION_MODES:
            raise ValueError(f"unknown permission mode: {mode!r}")
        self.rules = [self._coerce(rule) for rule in rules]
        self.mode = mode
        # 只读测试（`pytest tests/...` / `python -m pytest tests/...`）是否免审批。
        # 默认关闭：真实会话里有审批通道，跑测试仍然要问；评测（无审批通道）才打开。
        self.test_runs_read_only = bool(test_runs_read_only)
        # 评测里允许 `python -c` 做 import/版本探测；默认关闭（代码本身可写文件）。
        self.trusted_python = bool(trusted_python)
        # 评测里允许删除该根下的临时文件；None 表示不开放（真实会话保持默认审批）。
        self.delete_allow_root = str(delete_allow_root) if delete_allow_root else None
        self.restricted = bool(restricted)
        self.block_reads_outside = bool(block_reads_outside)
        self.block_writes_outside = bool(block_writes_outside)
        # 显式传入 patterns 表示"完全替换默认策略"，此时不追加运行时敏感目录
        self._dynamic_sensitive = sensitive_patterns is None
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
        self,
        behavior: str,
        name: str,
        aliases: Sequence[str],
        path,
        roots: Sequence,
        session_id=None,
    ) -> PermissionRule | None:
        for rule in self.rules:
            if rule.behavior != behavior:
                continue
            if not rule.applies_to_session(session_id):
                continue
            if not rule.matches_tool(name, aliases):
                continue
            if not rule.matches_path(path, roots):
                continue
            return rule
        return None

    def _patterns(self) -> tuple[str, ...]:
        if not self._dynamic_sensitive:
            return self.sensitive_patterns
        return self.sensitive_patterns + dynamicSensitivePatterns()

    def is_sensitive(self, path) -> bool:
        """原始路径、规范化路径、真实路径、文件名都参与匹配（防符号链接绕过）。"""
        return matchesSensitive(path, self._patterns())

    # ---------------------------------------------------------- 读权限

    def check_read(
        self,
        name: str,
        aliases: Sequence[str],
        path,
        context: ToolContext,
    ) -> PermissionResult:
        roots = context.roots()
        rule = self._match_rule("deny", name, aliases, path, roots, context.session_id)
        if rule is not None:
            return self._finish(
                PermissionResult.deny(
                    f"Permission to read {path} has been denied by rule.",
                    rule=str(rule),
                    reason="deny_rule",
                ),
                context,
                name,
                path,
                "read",
            )
        if self.is_sensitive(path):
            return self._finish(
                PermissionResult.deny(
                    f"Reading sensitive path is not allowed: {path}", reason="sensitive_path"
                ),
                context,
                name,
                path,
                "read",
            )
        outside = escapes_working_directory(path, roots)
        if outside and self._read_blocked(context):
            return self._finish(
                PermissionResult.deny(
                    f"Reading outside the working directory is blocked: {path} {READ_HINT}",
                    reason="outside_working_directory",
                ),
                context,
                name,
                path,
                "read",
            )

        ask_rule = self._match_rule("ask", name, aliases, path, roots, context.session_id)
        if ask_rule is not None:
            return self._finish(
                PermissionResult.ask(f"Reading {path} requires approval.", reason="ask_rule"),
                context,
                name,
                path,
                "read",
            )
        allow_rule = self._match_rule("allow", name, aliases, path, roots, context.session_id)
        if allow_rule is not None:
            return self._finish(
                PermissionResult.allow(reason="allow_rule"), context, name, path, "read"
            )
        if context.permission_mode == "bypassPermissions":
            return self._finish(
                PermissionResult.allow(reason="bypass"), context, name, path, "read"
            )
        if not outside:
            return self._finish(
                PermissionResult.allow(reason="inside_working_directory"),
                context,
                name,
                path,
                "read",
            )
        return self._finish(
            PermissionResult.ask(
                f"Reading outside the working directory requires approval: {path} {READ_HINT}",
                reason="outside_working_directory",
            ),
            context,
            name,
            path,
            "read",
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
        write_roots = context.write_roots() if hasattr(context, "write_roots") else roots
        rule = self._match_rule("deny", name, aliases, path, roots, context.session_id)
        if rule is not None:
            return self._finish(
                PermissionResult.deny(
                    f"Permission to modify {path} has been denied by rule.",
                    rule=str(rule),
                    reason="deny_rule",
                ),
                context,
                name,
                path,
                "write",
            )
        if self.is_sensitive(path):
            return self._finish(
                PermissionResult.deny(
                    f"Modifying sensitive path is not allowed: {path}", reason="sensitive_path"
                ),
                context,
                name,
                path,
                "write",
            )
        if is_leaf_symlink(path):
            return self._finish(
                PermissionResult.deny(
                    f"Refusing to write {path}: it is a symbolic link. "
                    "Write to the link's target path instead, or remove the link first.",
                    reason="symlink",
                ),
                context,
                name,
                path,
                "write",
            )
        if context.is_plan_mode:
            return self._finish(
                PermissionResult.deny(
                    "Plan mode does not allow file modifications.", reason="plan_mode"
                ),
                context,
                name,
                path,
                "write",
            )
        sandbox_mode = getattr(context, "sandbox_mode", "workspace-write")
        if sandbox_mode == "read-only":
            return self._finish(
                PermissionResult.deny(
                    f"Sandbox is read-only; modifying {path} is not allowed.",
                    reason="sandbox_read_only",
                ),
                context,
                name,
                path,
                "write",
            )
        # 写边界用 dev+ino containment，能识别 8.3 短名、大小写别名与目录联接
        outside = (
            False
            if sandbox_mode == "danger-full-access"
            else not is_path_under(path, write_roots)
        )
        if outside and self._write_blocked(context):
            return self._finish(
                PermissionResult.deny(
                    f"Writing outside the working directory is blocked: {path} {WRITE_HINT}",
                    reason="outside_working_directory",
                ),
                context,
                name,
                path,
                "write",
            )

        ask_rule = self._match_rule("ask", name, aliases, path, roots, context.session_id)
        if ask_rule is not None:
            return self._finish(
                PermissionResult.ask(f"Modifying {path} requires approval.", reason="ask_rule"),
                context,
                name,
                path,
                "write",
            )
        allow_rule = self._match_rule("allow", name, aliases, path, roots, context.session_id)
        if allow_rule is not None:
            return self._finish(
                PermissionResult.allow(reason="allow_rule"), context, name, path, "write"
            )
        if context.permission_mode == "bypassPermissions":
            return self._finish(
                PermissionResult.allow(reason="bypass"), context, name, path, "write"
            )
        if context.permission_mode in ("acceptEdits", "auto") and not outside:
            return self._finish(
                PermissionResult.allow(reason="accept_edits"), context, name, path, "write"
            )
        message = f"Modifying {path} requires approval."
        if outside:
            message += " " + WRITE_HINT
        return self._finish(
            PermissionResult.ask(message, reason="default_write"),
            context,
            name,
            path,
            "write",
        )

    # ---------------------------------------------------------- 写入前复查（收窄 TOCTOU）

    def verify_write_target(self, path, context: ToolContext) -> None:
        """落盘前再判一次：符号链接或路径身份可能在两次检查之间被替换。

        只认硬性拒绝。已经拿到授权的 ask 不会重复追问，
        但敏感路径、deny 规则、plan 模式、restricted 边界仍然会拦住。
        """
        result = self.check_write("Write", (), path, context)
        if result.denied:
            raise PermissionDenied(
                result.message or "Permission denied",
                details={
                    "reason": result.reason,
                    "rule": result.rule,
                    "stage": "pre_write_recheck",
                },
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
        """先判路径写权限，再让内容策略参与判定/改写。"""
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

    # ---------------------------------------------------------- 命令权限（Bash）

    def check_command(
        self,
        name: str,
        aliases: Sequence[str],
        command: str,
        context: ToolContext,
    ) -> PermissionResult:
        """命令的授权判定：规则匹配命令串，路径参数仍走敏感/边界检查。

        顺序：deny 规则（整条）→ 敏感路径参数 → plan 模式 → ask 规则（整条）→
        allow 规则（只匹配首个控制运算符前的片段，且剩余必须只读）→ bypass →
        只读放行 → ask。

        `test_runs_read_only` 打开时，「只读测试」（`pytest tests/...`、
        `python -m pytest tests/...`）也计入只读，见 `shell_runtime.classify`。
        """
        from shell_runtime import classify

        analysis = classify(
            command,
            context.cwd,
            test_runs=self.test_runs_read_only,
            trusted_python=self.trusted_python,
        )
        roots = context.roots()
        sandbox_mode = getattr(context, "sandbox_mode", "workspace-write")
        decision_reason = analysis.reason

        def finish(result: PermissionResult) -> PermissionResult:
            if result.needs_approval and context.permission_mode == "auto":
                result = self._autoDecide(result, context, name, analysis.head, "command")
            if result.needs_approval and context.permission_mode == "dontAsk":
                result = PermissionResult.deny(
                    f"Command is not pre-approved and permission mode is dontAsk: {analysis.head}",
                    reason="dont_ask",
                )
            self._auditCommand(result, context, name, analysis)
            return result

        danger = catastrophicCommand(analysis.command)
        if danger is not None:
            return finish(
                PermissionResult.deny(
                    f"Refusing to run a destructive command ({danger}): {analysis.head}",
                    reason="dangerous_command",
                )
            )

        rule = self._match_command_rule("deny", name, aliases, analysis.command, context.session_id)
        if rule is not None:
            return finish(
                PermissionResult.deny(
                    f"Command has been denied by rule: {rule.pattern}", rule=str(rule), reason="deny_rule"
                )
            )

        for raw in analysis.paths:
            target = expand_path(raw, context.cwd)
            if self.is_sensitive(target):
                return finish(
                    PermissionResult.deny(
                        f"Command accesses a sensitive path: {raw}", reason="sensitive_path"
                    )
                )

        outside_paths: list[str] = []
        for raw in analysis.paths:
            target = expand_path(raw, context.cwd)
            if escapes_working_directory(target, roots):
                outside_paths.append(raw)
        if sandbox_mode == "danger-full-access":
            outside_paths = []
        if outside_paths:
            if self._read_blocked(context):
                return finish(
                    PermissionResult.deny(
                        f"Command accesses paths outside the working directories: {outside_paths[0]} "
                        f"{READ_HINT}",
                        reason="outside_working_directory",
                    )
                )
            decision_reason = "path_outside_roots"

        cd_outside = False
        for target in analysis.cds:
            resolved = expand_path(target, context.cwd)
            if escapes_working_directory(resolved, roots):
                cd_outside = True
                decision_reason = "cd_outside_roots"
                break
        if sandbox_mode == "danger-full-access":
            cd_outside = False

        if sandbox_mode == "read-only" and not analysis.read_only:
            return finish(
                PermissionResult.deny(
                    f"Sandbox is read-only; running this command is not allowed: {analysis.head}",
                    reason="sandbox_read_only",
                )
            )

        if context.is_plan_mode and not analysis.read_only:
            return finish(
                PermissionResult.deny(
                    f"Plan mode does not allow running commands: {analysis.head}", reason="plan_mode"
                )
            )

        ask_rule = self._match_command_rule("ask", name, aliases, analysis.command, context.session_id)
        if ask_rule is not None:
            return finish(
                PermissionResult.ask(
                    f"Running this command requires approval: {analysis.head}", reason="ask_rule"
                )
            )

        allow_rule = self._match_command_rule("allow", name, aliases, analysis.head, context.session_id)
        if allow_rule is not None and analysis.forbidden is None:
            tail = analysis.segments[1:]
            if all(
                classify(
                    item,
                    context.cwd,
                    test_runs=self.test_runs_read_only,
                    trusted_python=self.trusted_python,
                ).read_only
                for item in tail
            ):
                return finish(PermissionResult.allow(reason="allow_rule"))

        if self.delete_allow_root and self._workspaceDeleteAllowed(analysis, context):
            return finish(PermissionResult.allow(reason="workspace_delete"))

        if context.permission_mode == "bypassPermissions":
            return finish(PermissionResult.allow(reason="bypass"))

        if analysis.read_only and not outside_paths and not cd_outside:
            return finish(PermissionResult.allow(reason="read_only"))

        if outside_paths or cd_outside:
            return finish(
                PermissionResult.ask(
                    f"Command reaches outside the working directories ({decision_reason}): "
                    f"{analysis.head} {WRITE_HINT}",
                    reason=decision_reason,
                )
            )

        return finish(
            PermissionResult.ask(
                f"Running this command requires approval: {analysis.head} ({decision_reason})",
                reason="default_command",
            )
        )

    def _workspaceDeleteAllowed(self, analysis, context: ToolContext) -> bool:
        """评测专用：只允许删除 delete_allow_root 下、显式列出的临时路径。

        条件缺一不可：结构上没有危险重定向/后台；每段要么是只读命令，要么是简单 rm；
        rm 的目标与 cd 的落点都在删除根内；不允许 glob、`.`、`..`。
        """
        from shell_runtime import classify
        from shell_runtime.classify import removeTargets

        if analysis.forbidden:
            return False
        base = Path(str(self.delete_allow_root)).expanduser().absolute()
        try:
            base_resolved = base.resolve()
        except OSError:
            return False

        def inside(path: Path, *, allow_equal: bool = False) -> bool:
            try:
                target = path.resolve()
            except OSError:
                return False
            if target == base_resolved:
                return allow_equal
            try:
                target.relative_to(base_resolved)
            except ValueError:
                return False
            return True

        current = Path(context.cwd)
        removes = 0
        for segment in analysis.segments:
            targets = removeTargets(segment)
            if targets is not None:
                removes += 1
                for item in targets:
                    if item in (".", "..", "-") or any(ch in item for ch in "*?[]"):
                        return False
                    if not inside(expand_path(item, current)):
                        return False
                continue

            try:
                parts = shlex.split(segment, posix=True)
            except ValueError:
                return False
            if parts and parts[0] == "cd":
                target = parts[1] if len(parts) > 1 else "~"
                if target == "-":
                    return False
                candidate = expand_path(target, current)
                if not inside(candidate, allow_equal=True):
                    return False
                current = candidate
                continue

            if not classify(
                segment,
                current,
                test_runs=self.test_runs_read_only,
                trusted_python=self.trusted_python,
            ).read_only:
                return False
        return removes > 0

    def _match_command_rule(
        self,
        behavior: str,
        name: str,
        aliases: Sequence[str],
        subject: str,
        session_id=None,
    ) -> PermissionRule | None:
        for rule in self.rules:
            if rule.behavior != behavior:
                continue
            if not rule.applies_to_session(session_id):
                continue
            if not rule.matches_tool(name, aliases):
                continue
            pattern = (rule.pattern or "*").strip()
            if pattern in ("", "*"):
                return rule
            candidate = subject
            if os.name == "nt":
                pattern = pattern.lower()
                candidate = candidate.lower()
            if fnmatch.fnmatch(candidate, pattern):
                return rule
        return None

    @staticmethod
    def _auditCommand(result: PermissionResult, context: ToolContext, tool: str, analysis) -> None:
        session_id = getattr(context, "session_id", None)
        if not session_id:
            return
        decision = "allow" if result.allowed else ("deny" if result.denied else "ask")
        try:
            import json

            recordWorkspaceAudit(
                session_id,
                "command_access_decided",
                tool=tool,
                requested_path=str(context.cwd),
                canonical_path=str(context.cwd),
                decision=decision,
                reason=result.reason or result.behavior,
                matched_rule=result.rule,
                restricted=bool(getattr(context, "restricted", False)),
                source="command",
                detail=json.dumps(
                    {"read_only": analysis.read_only, "forbidden": analysis.forbidden,
                     "segments": len(analysis.segments)},
                    ensure_ascii=False,
                ),
            )
        except Exception:
            pass

    # ---------------------------------------------------------- 内部

    def _read_blocked(self, context: ToolContext) -> bool:
        return bool(
            context.restricted
            or self.restricted
            or self.block_reads_outside
            or context.block_reads_outside
        )

    def _write_blocked(self, context: ToolContext) -> bool:
        return bool(
            context.restricted
            or self.restricted
            or self.block_writes_outside
            or context.block_writes_outside
        )

    def _finish(
        self,
        result: PermissionResult,
        context: ToolContext,
        tool: str,
        path,
        access: str,
    ) -> PermissionResult:
        """统一收口：auto 分类器接管 ask + dontAsk 语义 + 审计。"""
        if result.needs_approval and context.permission_mode == "auto":
            result = self._autoDecide(result, context, tool, path, access)
        if result.needs_approval and context.permission_mode == "dontAsk":
            result = PermissionResult.deny(
                f"{tool} is not pre-approved and permission mode is dontAsk: {path}",
                reason="dont_ask",
            )
        self._audit(result, context, tool, path, access)
        return result

    @staticmethod
    def _autoDecide(
        result: PermissionResult, context: ToolContext, tool: str, subject, action: str
    ) -> PermissionResult:
        """auto 模式接管终端 ask；分类器不可用一律拒绝（fail-closed）。"""
        try:
            verdict = getAutoClassifier().classify(tool, str(subject), action, context)
        except AutoClassifierError as exc:
            return PermissionResult.deny(
                f"Automatic permission check is unavailable ({exc}); refusing {action}: {subject}",
                reason="auto_unavailable",
            )
        except Exception as exc:  # noqa: BLE001 - 任何意外都按不可用处理
            return PermissionResult.deny(
                f"Automatic permission check failed ({exc}); refusing {action}: {subject}",
                reason="auto_unavailable",
            )
        if verdict.behavior == "allow":
            return PermissionResult.allow(reason="auto_classifier")
        return PermissionResult.deny(
            verdict.reason or f"Automatic permission check denied {action}: {subject}",
            reason="auto_classifier",
        )

    @staticmethod
    def _audit(
        result: PermissionResult, context: ToolContext, tool: str, path, access: str
    ) -> None:
        session_id = getattr(context, "session_id", None)
        if not session_id:
            return
        decision = "allow" if result.allowed else ("deny" if result.denied else "ask")
        try:
            recordWorkspaceAudit(
                session_id,
                "path_access_decided",
                tool=tool,
                requested_path=str(path),
                canonical_path=str(canonical_path(path)),
                decision=decision,
                reason=result.reason or result.behavior,
                matched_rule=result.rule,
                restricted=bool(getattr(context, "restricted", False)),
                source=access,
            )
        except Exception:
            pass
