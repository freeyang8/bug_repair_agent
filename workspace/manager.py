"""Workspace Manager：会话级工作空间的唯一权威来源。

规则：
  - 一个会话一个 WorkspaceContext，互不共享；不存在全局可变的 cwd
  - 切换 cwd 不改 original_cwd；删除追加目录不影响 cwd
  - 追加目录必须显式授权、必须是真实存在的目录、不能重复/被已有根覆盖
  - 每会话只水合一次（进程重启后从 `<sessions>/<sid>.workspace.json` 恢复）
  - 每次变更都落盘 + 审计
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

from . import audit, headers, trust
from .boundary import DEFAULT_SENSITIVE_PATTERNS, dynamicSensitivePatterns, matchesSensitive
from .config import bypassAllowed
from .context import (
    SANDBOX_MODES,
    WorkspaceContext,
    WorkspaceDirectoryEntry,
    WorkspacePermissions,
    directory_entry,
)
from .errors import WorkspaceError
from .paths import canonical_path, expand_path, is_within

PROJECT_SETTINGS_PATH = ".bug_repair_agent/settings.json"
LOCAL_SETTINGS_PATH = ".bug_repair_agent/settings.local.json"


@dataclass(frozen=True)
class WorkspaceDefaults:
    """启动配置：只作为新会话的初值，之后由会话自己的快照接管。"""

    cwd: Path
    original_cwd: Path
    restricted: bool = False
    permission_mode: str = "acceptEdits"
    trust_status: str | None = None
    additional: tuple[Path, ...] = ()
    block_reads_outside: bool = False
    block_writes_outside: bool = False


def _permission_modes() -> tuple[str, ...]:
    try:
        from tool_runtime.types import PERMISSION_MODES

        return tuple(PERMISSION_MODES)
    except Exception:  # pragma: no cover - 理论上不会发生
        return ("default", "acceptEdits", "plan", "dontAsk", "auto", "bypassPermissions")


def _readSettingsFile(path: Path, *, strict: bool) -> dict | None:
    import json

    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        # 默认宽容（工作空间初始化不能因为坏文件挡住对话）；
        # 权限规则层用 strict=True，坏 JSON 必须让启动失败，否则等于静默放宽权限。
        if strict:
            raise ValueError(str(exc)) from exc
        return {}
    if not isinstance(data, dict):
        if strict:
            raise ValueError("top-level value must be an object")
        return {}
    return data


def readProjectSettings(cwd, *, strict: bool = False) -> dict | None:
    """读项目级配置（是否采纳由调用方按 trust 决定）。"""
    return _readSettingsFile(Path(cwd) / PROJECT_SETTINGS_PATH, strict=strict)


def readLocalSettings(cwd, *, strict: bool = False) -> dict | None:
    """读本机私有配置（不入库，同样只收收紧项）。"""
    return _readSettingsFile(Path(cwd) / LOCAL_SETTINGS_PATH, strict=strict)


class WorkspaceManager:
    def __init__(
        self,
        *,
        cwd,
        original_cwd=None,
        permission_mode: str = "acceptEdits",
        restricted: bool = False,
        trust_status: str | None = None,
        block_reads_outside: bool = False,
        block_writes_outside: bool = False,
        additional_directories: Sequence = (),
        persist: Callable | None = None,
        loader: Callable | None = None,
        read_settings: Callable | None = None,
        registry=None,
    ) -> None:
        base = expand_path(cwd)
        original = expand_path(original_cwd) if original_cwd else base
        if permission_mode not in _permission_modes():
            raise ValueError(f"unknown permission mode: {permission_mode!r}")
        if permission_mode == "bypassPermissions" and not bypassAllowed():
            raise WorkspaceError(
                "bypassPermissions requires BUG_REPAIR_AGENT_ALLOW_BYPASS=1 "
                "(start with --dangerously-skip-permissions).",
                code="bypass_not_allowed",
            )
        if trust_status is not None and trust_status not in trust.TRUST_STATUSES:
            raise ValueError(f"unknown trust status: {trust_status!r}")

        additional: list[Path] = []
        for item in additional_directories or ():
            candidate = expand_path(item, base)
            if candidate.is_dir():
                additional.append(candidate)

        self._defaults = WorkspaceDefaults(
            cwd=base,
            original_cwd=original,
            restricted=bool(restricted),
            permission_mode=permission_mode,
            trust_status=trust_status,
            additional=tuple(additional),
            block_reads_outside=bool(block_reads_outside),
            block_writes_outside=bool(block_writes_outside),
        )
        self._lock = threading.RLock()
        self._contexts: dict[str, WorkspaceContext] = {}
        self._hydrated: set[str] = set()
        self._persist = persist
        self._loader = loader
        self._read_settings = read_settings or readProjectSettings
        self._registry = registry
        # 额外写根是 runtime-only：不进入快照，resume/fork 后必须重新注册
        self._extra_roots: dict[str, tuple[Path, ...]] = {}

    def attach_registry(self, registry) -> None:
        self._registry = registry

    # ---------------------------------------------------------- 会话头 / 注册表

    def header_for_registry(self, session_id: str) -> dict | None:
        """Registry 读取 header 的入口：只读，不触发上下文水合。"""
        header = headers.read(session_id)
        if header is not None:
            return header
        try:
            from . import store as workspace_store

            data = workspace_store.load(str(session_id))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        cwd = data.get("originalCwd") or data.get("cwd")
        if not cwd:
            return None
        created = data.get("createdAt")
        createdAt = (
            time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(float(created)))
            if isinstance(created, (int, float))
            else "1970-01-01T00:00:00+00:00"
        )
        return {"sessionId": str(session_id), "cwd": str(cwd), "createdAt": createdAt}

    def list_registry_sessions(self) -> list[str]:
        """Registry 做已知会话判断/一次性 bootstrap 时使用的会话列表。"""
        ids = {str(item["sessionId"]) for item in headers.listHeaders()}
        try:
            from session_store import SESSIONS_DIR

            directory = Path(SESSIONS_DIR)
            if directory.exists():
                for path in directory.glob("*.workspace.json"):
                    ids.add(path.name[: -len(".workspace.json")])
                for path in directory.glob("*.json"):
                    if not path.name.endswith(".workspace.json"):
                        ids.add(path.stem)
        except Exception:
            pass
        return sorted(ids)

    def _ensureHeader(self, session_id: str, original_cwd) -> dict:
        return headers.ensure(str(session_id), str(original_cwd))

    def _bindWorkspace(self, session_id: str, ctx: WorkspaceContext) -> WorkspaceContext:
        """把会话绑定到 canonical 原始目录对应的 Workspace；找不到就是未分组。"""
        registry = self._registry
        if registry is None:
            return ctx
        try:
            header = headers.read(session_id) or self._ensureHeader(session_id, ctx.original_cwd)
            original = expand_path(header.get("cwd") or ctx.original_cwd)
            workspace_id = registry.id_for_path(original)
            if workspace_id:
                try:
                    registry.attach_session(workspace_id, session_id)
                except WorkspaceError as exc:
                    audit.recordWorkspaceAudit(
                        session_id,
                        "workspace_bind_failed",
                        decision="deny",
                        reason=exc.code,
                        canonical_path=str(canonical_path(original)),
                    )
                    if ctx.workspace_id != workspace_id:
                        workspace_id = None
            elif ctx.workspace_id:
                record = registry.get(ctx.workspace_id)
                if record is None:
                    workspace_id = None
            return ctx.replace(workspace_id=workspace_id or "")
        except Exception as exc:  # noqa: BLE001 - 绑定失败不能挡住会话
            audit.recordWorkspaceAudit(
                session_id,
                "workspace_bind_failed",
                decision="deny",
                reason="exception",
                detail=str(exc)[:200],
            )
            return ctx

    def _withRuntime(self, session_id: str, ctx: WorkspaceContext) -> WorkspaceContext:
        extra = self._extra_roots.get(str(session_id), ())
        if tuple(ctx.extra_writable_roots) == tuple(extra):
            return ctx
        return ctx.replace(extra_writable_roots=extra)

    # ---------------------------------------------------------- 读取

    def context_for(self, session_id, task_id: str | None = None) -> WorkspaceContext:
        key = str(session_id)
        with self._lock:
            ctx = self._contexts.get(key)
            if ctx is not None:
                if task_id and ctx.task_id != task_id:
                    return self._withRuntime(key, ctx.replace(task_id=task_id))
                return self._withRuntime(key, ctx)
            if key not in self._hydrated:
                self._hydrated.add(key)
                ctx = self._restore(key)
            if ctx is None:
                ctx = self._build_default(key, task_id)
            self._contexts[key] = ctx
            return self._withRuntime(key, ctx)

    def ensure(self, session_id) -> WorkspaceContext:
        return self.context_for(session_id)

    def roots_for(self, session_id) -> tuple[Path, ...]:
        return self.context_for(session_id).roots()

    def contains(self, session_id, path) -> bool:
        ctx = self.context_for(session_id)
        return is_within(path, ctx.roots())

    def all_contexts(self) -> dict[str, WorkspaceContext]:
        with self._lock:
            return dict(self._contexts)

    def ensure_working_directory(self, session_id) -> WorkspaceContext:
        """每个模型 turn 前调用：当前目录失效时恢复原始项目，恢复不了就拒绝。"""
        ctx = self.context_for(session_id)
        if ctx.cwd.is_dir():
            return ctx
        original = ctx.original_cwd
        if original.is_dir():
            updated = ctx.replace(cwd=original)
            audit.recordWorkspaceAudit(
                session_id,
                "working_directory_recovered",
                requested_path=str(ctx.cwd),
                absolute_path=str(original),
                canonical_path=str(canonical_path(original)),
                decision="allow",
                reason="original_project_restored",
            )
            return self._commit(session_id, updated)
        audit.recordWorkspaceAudit(
            session_id,
            "working_directory_unavailable",
            requested_path=str(ctx.cwd),
            absolute_path=str(original),
            decision="deny",
            reason="original_project_missing",
        )
        raise WorkspaceError(
            f"Working directory is unavailable: {ctx.cwd}. "
            f"The original project {original} also does not exist.",
            code="working_directory_unavailable",
            detail={"cwd": str(ctx.cwd), "original_cwd": str(original)},
        )

    def update_sandbox(self, session_id, mode: str) -> WorkspaceContext:
        ctx = self.context_for(session_id)
        if mode not in SANDBOX_MODES:
            raise WorkspaceError(
                f"Unknown sandbox mode: {mode!r}. Expected one of {list(SANDBOX_MODES)}.",
                code="invalid_sandbox_mode",
            )
        updated = ctx.replace(sandbox_mode=mode)
        audit.recordWorkspaceAudit(
            session_id,
            "sandbox_mode_changed",
            decision="allow",
            reason="user_settings",
            detail={"mode": mode},
        )
        return self._commit(session_id, updated)

    def add_writable_root(self, session_id, path) -> WorkspaceContext:
        """运行时额外写根：不落盘，只对当前 live session 生效。"""
        ctx = self.context_for(session_id)
        absolute, canonical = self._require_directory(path, base=ctx.cwd, field="path")
        patterns = DEFAULT_SENSITIVE_PATTERNS + dynamicSensitivePatterns()
        if matchesSensitive(absolute, patterns):
            raise WorkspaceError(
                f"Refusing to grant a sensitive directory: {absolute}", code="sensitive_path"
            )
        for root in ctx.write_roots():
            if canonical == Path(canonical_path(root)):
                return ctx
        updated_roots = (*self._extra_roots.get(str(session_id), ()), absolute)
        self._extra_roots[str(session_id)] = updated_roots
        audit.recordWorkspaceAudit(
            session_id,
            "writable_root_added",
            requested_path=str(path),
            canonical_path=str(canonical),
            decision="allow",
            reason="runtime_grant",
        )
        return self._commit(session_id, ctx.replace(extra_writable_roots=updated_roots))

    def remove_writable_root(self, session_id, path) -> WorkspaceContext:
        ctx = self.context_for(session_id)
        target = Path(canonical_path(expand_path(path, ctx.cwd)))
        kept = tuple(
            item
            for item in self._extra_roots.get(str(session_id), ())
            if Path(canonical_path(item)) != target
        )
        self._extra_roots[str(session_id)] = kept
        audit.recordWorkspaceAudit(
            session_id,
            "writable_root_removed",
            requested_path=str(path),
            canonical_path=str(target),
            decision="allow",
            reason="runtime_grant_removed",
        )
        return self._commit(session_id, ctx.replace(extra_writable_roots=kept))

    def writable_roots(self, session_id) -> tuple[Path, ...]:
        return self._extra_roots.get(str(session_id), ())

    def bind_session(self, session_id, workspace_id) -> WorkspaceContext:
        """Host 把会话归入 Workspace：只校验 header.cwd，不改有效目录。"""
        if self._registry is None:
            raise WorkspaceError("Workspace registry is not configured.", code="registry_unavailable")
        record = self._registry.get(workspace_id)
        if record is None:
            raise WorkspaceError(f"Unknown workspace: {workspace_id}", code="workspace_not_found")
        ctx = self.context_for(session_id)
        self._registry.attach_session(str(workspace_id), str(session_id))
        updated = ctx.replace(workspace_id=str(workspace_id))
        return self._commit(session_id, updated)

    # ---------------------------------------------------------- 变更

    def set_cwd(self, session_id, path) -> WorkspaceContext:
        ctx = self.context_for(session_id)
        absolute, _canonical = self._require_directory(path, base=ctx.cwd, field="cwd")
        if absolute == ctx.cwd:
            return ctx
        updated = ctx.replace(cwd=absolute)
        audit.recordWorkspaceAudit(
            session_id,
            "cwd_changed",
            requested_path=str(path),
            absolute_path=str(absolute),
            canonical_path=str(canonical_path(absolute)),
            decision="allow",
            reason="cwd_switched",
        )
        return self._commit(session_id, updated)

    def add_directory(self, session_id, path, *, source: str = "user", authorized: bool = True):
        ctx = self.context_for(session_id)
        if not authorized:
            audit.recordWorkspaceAudit(
                session_id,
                "directory_add_denied",
                requested_path=str(path),
                decision="deny",
                reason="not_authorized",
            )
            raise WorkspaceError(
                "Adding a working directory requires explicit user authorization.",
                code="not_authorized",
            )

        absolute, canonical = self._require_directory(path, base=ctx.cwd, field="path")
        roots = ctx.roots()
        for root in roots:
            if canonical == Path(canonical_path(root)):
                raise WorkspaceError(
                    f"Directory is already in the working directories: {absolute}",
                    code="duplicate_directory",
                )
        if is_within(canonical, roots):
            raise WorkspaceError(
                f"Directory is already covered by an existing working directory: {absolute}",
                code="directory_already_covered",
            )
        patterns = DEFAULT_SENSITIVE_PATTERNS + dynamicSensitivePatterns()
        if matchesSensitive(absolute, patterns):
            audit.recordWorkspaceAudit(
                session_id,
                "directory_add_denied",
                requested_path=str(path),
                canonical_path=str(canonical),
                decision="deny",
                reason="sensitive_path",
            )
            raise WorkspaceError(
                f"Refusing to add a sensitive directory to the workspace: {absolute}",
                code="sensitive_path",
            )

        entry = WorkspaceDirectoryEntry(
            path=str(absolute),
            canonical_path=str(canonical),
            source=source,
            added_at=time.time(),
        )
        updated = ctx.replace(additional=(*ctx.additional, entry))
        audit.recordWorkspaceAudit(
            session_id,
            "directory_added",
            requested_path=str(path),
            absolute_path=str(absolute),
            canonical_path=str(canonical),
            decision="allow",
            reason="user_authorized",
            source=source,
        )
        return self._commit(session_id, updated)

    def remove_directory(self, session_id, path) -> WorkspaceContext:
        ctx = self.context_for(session_id)
        absolute = expand_path(path, ctx.cwd)
        canonical = str(canonical_path(absolute))

        kept: list[WorkspaceDirectoryEntry] = []
        removed: WorkspaceDirectoryEntry | None = None
        for entry in ctx.additional:
            if str(canonical_path(entry.canonical_path)) == str(canonical_path(canonical)):
                removed = entry
            else:
                kept.append(entry)

        if removed is None:
            raise WorkspaceError(
                f"Directory is not in the working directories: {absolute}",
                code="directory_not_found",
            )
        if str(canonical_path(removed.canonical_path)) == str(canonical_path(ctx.cwd)):
            raise WorkspaceError(
                "Cannot remove the current working directory; switch cwd first.",
                code="cannot_remove_cwd",
            )

        updated = ctx.replace(additional=tuple(kept))
        audit.recordWorkspaceAudit(
            session_id,
            "directory_removed",
            requested_path=str(path),
            canonical_path=removed.canonical_path,
            decision="allow",
            reason="user_removed",
            source=removed.source,
        )
        return self._commit(session_id, updated)

    def update_permissions(
        self,
        session_id,
        *,
        restricted: bool | None = None,
        mode: str | None = None,
        block_writes_outside: bool | None = None,
        block_reads_outside: bool | None = None,
    ) -> WorkspaceContext:
        ctx = self.context_for(session_id)
        changes: dict = {}
        if restricted is not None:
            changes["restricted"] = bool(restricted)
        if mode is not None:
            if mode not in _permission_modes():
                raise WorkspaceError(
                    f"Unknown permission mode: {mode!r}. Expected one of {list(_permission_modes())}.",
                    code="invalid_permission_mode",
                )
            if mode == "bypassPermissions" and not bypassAllowed():
                raise WorkspaceError(
                    "bypassPermissions requires BUG_REPAIR_AGENT_ALLOW_BYPASS=1 "
                    "(start with --dangerously-skip-permissions).",
                    code="bypass_not_allowed",
                )
            changes["permissions"] = ctx.permissions.replace(mode=mode)
        permissions = changes.pop("permissions", ctx.permissions)
        if block_writes_outside is not None:
            permissions = permissions.replace(
                block_writes_outside_working_directories=bool(block_writes_outside)
            )
        if block_reads_outside is not None:
            permissions = permissions.replace(
                block_file_tool_reads_outside_working_directories=bool(block_reads_outside)
            )
        updated = ctx.replace(permissions=permissions, **changes)
        import json

        audit.recordWorkspaceAudit(
            session_id,
            "permissions_updated",
            decision="allow",
            reason="user_settings",
            restricted=updated.restricted,
            detail=json.dumps(
                {
                    "mode": updated.permissions.mode,
                    "blockWrites": updated.permissions.block_writes_outside_working_directories,
                    "blockReads": updated.permissions.block_file_tool_reads_outside_working_directories,
                },
                ensure_ascii=False,
            ),
        )
        result = self._commit(session_id, updated)
        if updated.permissions.mode != ctx.permissions.mode:
            self._recordModeChange(session_id, ctx.permissions.mode, updated.permissions.mode)
        return result

    @staticmethod
    def _recordModeChange(session_id, before: str, after: str) -> None:
        """模式变更进 transcript：脱敏后的事件流是排查权限问题的唯一线索。"""
        try:
            from agent_logging import recordSessionEvent

            recordSessionEvent(
                str(session_id), "permission_mode_changed", **{"from": before, "to": after}
            )
        except Exception:
            pass

    def set_trust(self, session_id, status: str) -> WorkspaceContext:
        if status not in trust.TRUST_STATUSES:
            raise WorkspaceError(
                f"Unknown trust status: {status!r}. Expected one of {list(trust.TRUST_STATUSES)}.",
                code="invalid_trust_status",
            )
        ctx = self.context_for(session_id)
        trust.setTrust(ctx.cwd, status, source="user")
        updated = ctx.replace(trust_status=status)
        audit.recordWorkspaceAudit(
            session_id,
            "trust_changed",
            decision="allow",
            reason=f"trust_{status}",
            canonical_path=str(canonical_path(ctx.cwd)),
        )
        return self._commit(session_id, updated)

    def reset(self, session_id) -> WorkspaceContext:
        """会话重置：清掉持久化与缓存，回到启动默认值。"""
        key = str(session_id)
        with self._lock:
            self._contexts.pop(key, None)
            self._hydrated.add(key)
        try:
            from . import store as workspace_store

            workspace_store.clear(key)
        except Exception:
            pass
        self._extra_roots.pop(key, None)
        audit.recordWorkspaceAudit(key, "workspace_reset", decision="allow", reason="session_reset")
        ctx = self._build_default(key, None)
        with self._lock:
            self._contexts[key] = ctx
        return self._withRuntime(key, ctx)

    # ---------------------------------------------------------- 描述

    def describe(self, session_id) -> dict:
        ctx = self.context_for(session_id)
        record = self._registry.get(ctx.workspace_id) if self._registry and ctx.workspace_id else None
        return {
            "session_id": ctx.session_id,
            "task_id": ctx.task_id,
            "cwd": str(ctx.cwd),
            "original_cwd": str(ctx.original_cwd),
            "workspace_id": ctx.workspace_id,
            "workspace_title": record.title if record is not None else "",
            "workspace_path": record.path if record is not None else "",
            "workspace_status": (
                self._registry.status(ctx.workspace_id) if record is not None else "ungrouped"
            ),
            "project_path": record.path if record is not None else str(ctx.original_cwd),
            "roots": ctx.root_strings(),
            "writable_roots": [str(item) for item in ctx.extra_writable_roots],
            "additional_directories": ctx.directory_entries(),
            "restricted": ctx.restricted,
            "trust_status": ctx.trust_status,
            "sandbox_mode": ctx.sandbox_mode,
            "permissions": ctx.permissions.to_dict(),
        }

    def prompt_block(self, session_id) -> str:
        """注入系统提示的 Workspace 段落：每次模型调用都重新生成，压缩后不会丢。"""
        try:
            ctx = self.context_for(session_id)
        except Exception:
            return ""
        additional = [str(Path(entry.canonical_path)) for entry in ctx.additional]
        record = self._registry.get(ctx.workspace_id) if self._registry and ctx.workspace_id else None
        lines = [
            "## 工作空间",
            f"当前工作目录：{ctx.cwd}",
            f"原始项目目录（本次运行不可变）：{ctx.original_cwd}",
            "额外工作目录：" + ("；".join(additional) if additional else "（无）"),
            "额外写根（仅本次进程有效）："
            + ("；".join(str(item) for item in ctx.extra_writable_roots) if ctx.extra_writable_roots else "（无）"),
            f"沙箱模式：{ctx.sandbox_mode}",
            "工作目录（含额外目录）是文件工具默认允许的范围；范围外的路径需要用户用 /add-dir 显式添加。",
            "当前工作目录只能由用户通过 Host 接口切换；Bash 里的 cd 只在本次命令有效，不会改变工作目录或写边界。",
        ]
        if record is not None:
            lines.append(f"所属工作区：{record.title}（{record.path}）")
        else:
            lines.append("所属工作区：未分组")
        if ctx.restricted:
            lines.append("当前处于 restricted 模式：工作目录之外的读写都会被拒绝。")
        if ctx.permissions.block_file_tool_reads_outside_working_directories:
            lines.append("当前设置禁止读取工作目录之外的文件。")
        if ctx.permissions.block_writes_outside_working_directories:
            lines.append("当前设置禁止写入工作目录之外的文件。")
        if ctx.permissions.mode == "plan":
            lines.append("当前处于 plan 模式：不要修改文件；先输出计划，等待用户确认后再执行。")
        trust_note = {
            "trusted": "项目可信，项目级配置已被采纳。",
            "untrusted": "项目不可信，项目级配置与 Hooks 不会被采纳。",
            "unknown": "项目信任状态未知，项目级配置与 Hooks 不会被采纳。",
        }[ctx.trust_status]
        lines.append(trust_note)
        return "\n".join(lines)

    def snapshot(self, session_id) -> dict:
        return self.context_for(session_id).to_dict()

    # ---------------------------------------------------------- 内部

    def _commit(self, session_id, ctx: WorkspaceContext) -> WorkspaceContext:
        with self._lock:
            self._contexts[str(session_id)] = ctx
        self._persist_safe(session_id, ctx)
        return ctx

    def _persist_safe(self, session_id, ctx: WorkspaceContext) -> None:
        persist = self._persist
        if persist is None:
            try:
                from . import store as workspace_store

                persist = workspace_store.save
            except Exception:
                return
        try:
            persist(str(session_id), ctx.to_dict())
        except Exception as exc:  # noqa: BLE001 - 落盘失败不阻断当前会话
            audit.recordWorkspaceAudit(
                session_id,
                "workspace_persist_failed",
                decision="allow",
                reason="persist_failed",
                detail=str(exc)[:200],
            )

    def _restore(self, session_id: str) -> WorkspaceContext | None:
        loader = self._loader
        if loader is None:
            try:
                from . import store as workspace_store

                loader = workspace_store.load
            except Exception:
                return None
        try:
            data = loader(session_id)
        except Exception as exc:  # noqa: BLE001
            audit.recordWorkspaceAudit(
                session_id,
                "workspace_restore_failed",
                decision="deny",
                reason="load_error",
                detail=str(exc)[:200],
            )
            return None
        if not isinstance(data, dict):
            return None
        try:
            ctx = WorkspaceContext.from_dict(data)
        except Exception as exc:  # noqa: BLE001
            audit.recordWorkspaceAudit(
                session_id,
                "workspace_restore_failed",
                decision="deny",
                reason="invalid_snapshot",
                detail=str(exc)[:200],
            )
            return None

        ctx = self._validate_restored(session_id, ctx)
        self._persist_safe(session_id, ctx)
        audit.recordWorkspaceAudit(
            session_id,
            "workspace_restored",
            decision="allow",
            reason="session_restore",
            canonical_path=str(canonical_path(ctx.cwd)),
            restricted=ctx.restricted,
            detail={
                "roots": len(ctx.roots()),
                "dropped": len(data.get("additionalWorkingDirectories") or []) - len(ctx.additional),
            },
        )
        return ctx

    def _validate_restored(self, session_id: str, ctx: WorkspaceContext) -> WorkspaceContext:
        """恢复时重新校验目录：删除过的目录要剔除，cwd 失效要回退。"""
        defaults = self._defaults
        header = headers.read(session_id)
        original = expand_path(header.get("cwd")) if header is not None else ctx.original_cwd
        if header is None:
            self._ensureHeader(session_id, original)
        cwd = ctx.cwd
        if not cwd.is_dir():
            fallback = original if original.is_dir() else defaults.cwd
            audit.recordWorkspaceAudit(
                session_id,
                "workspace_cwd_missing",
                requested_path=str(cwd),
                decision="allow",
                reason="cwd_missing_fallback",
                canonical_path=str(canonical_path(fallback)),
            )
            cwd = fallback

        kept: list[WorkspaceDirectoryEntry] = []
        for entry in ctx.additional:
            candidate = Path(entry.canonical_path or entry.path)
            if candidate.is_dir():
                kept.append(entry)
            else:
                audit.recordWorkspaceAudit(
                    session_id,
                    "workspace_directory_dropped",
                    requested_path=entry.path,
                    canonical_path=entry.canonical_path,
                    decision="deny",
                    reason="directory_missing",
                )

        status = defaults.trust_status or trust.effectiveTrust(cwd)
        updated = ctx.replace(
            session_id=session_id,
            cwd=cwd,
            original_cwd=original,
            additional=tuple(kept),
            trust_status=status,
        )
        return self._bindWorkspace(session_id, updated)

    def _build_default(self, session_id: str, task_id: str | None) -> WorkspaceContext:
        defaults = self._defaults
        header = headers.read(session_id)
        had_header = header is not None
        if header is None:
            header = self._ensureHeader(session_id, defaults.original_cwd)
        original = expand_path(header.get("cwd") or defaults.original_cwd)
        cwd = defaults.cwd if defaults.cwd.is_dir() else Path.cwd()
        if had_header and original.is_dir():
            # 新会话在创建时就写好了 header：有效目录从原始项目开始
            cwd = original
        status = defaults.trust_status or trust.effectiveTrust(cwd)
        permissions = WorkspacePermissions(
            mode=defaults.permission_mode,
            block_writes_outside_working_directories=defaults.block_writes_outside,
            block_file_tool_reads_outside_working_directories=defaults.block_reads_outside,
        )
        restricted = defaults.restricted

        entries: list[WorkspaceDirectoryEntry] = []
        for path in defaults.additional:
            try:
                entries.append(directory_entry(path, source="cli"))
            except Exception:
                continue

        ctx = WorkspaceContext(
            session_id=session_id,
            cwd=cwd,
            original_cwd=original,
            additional=tuple(entries),
            restricted=restricted,
            trust_status=status,
            permissions=permissions,
            task_id=task_id,
        )

        ctx = self._apply_project_settings(session_id, ctx)
        ctx = self._bindWorkspace(session_id, ctx)
        audit.recordWorkspaceAudit(
            session_id,
            "workspace_initialized",
            decision="allow",
            reason="session_start",
            canonical_path=str(canonical_path(cwd)),
            restricted=ctx.restricted,
            detail={"trust": ctx.trust_status, "roots": len(ctx.roots())},
        )
        self._persist_safe(session_id, ctx)
        return ctx

    def _apply_project_settings(self, session_id: str, ctx: WorkspaceContext) -> WorkspaceContext:
        """项目级配置只在项目被明确信任时采纳，且只能收紧、不能放宽。"""
        try:
            settings = self._read_settings(ctx.cwd)
        except Exception:
            settings = None
        if not settings:
            return ctx
        if not trust.allowsProjectConfig(ctx.trust_status):
            audit.recordWorkspaceAudit(
                session_id,
                "project_settings_ignored",
                decision="deny",
                reason="untrusted_project",
                canonical_path=str(ctx.cwd),
                detail={"trust": ctx.trust_status},
            )
            return ctx

        permissions = settings.get("permissions") or {}
        updates: dict = {}
        if permissions.get("blockWritesOutsideWorkingDirectories"):
            updates["block_writes_outside_working_directories"] = True
        if permissions.get("blockFileToolReadsOutsideWorkingDirectories"):
            updates["block_file_tool_reads_outside_working_directories"] = True
        restricted = bool(settings.get("restricted"))
        ignored = [key for key in ("mode", "additionalDirectories", "hooks") if key in settings]

        updated = ctx
        if updates:
            updated = updated.replace(permissions=updated.permissions.replace(**updates))
        if restricted:
            updated = updated.replace(restricted=True)
        if ignored:
            audit.recordWorkspaceAudit(
                session_id,
                "project_settings_partially_ignored",
                decision="deny",
                reason="requires_explicit_user_action",
                canonical_path=str(ctx.cwd),
                detail={"ignored": ignored},
            )
        audit.recordWorkspaceAudit(
            session_id,
            "project_settings_applied",
            decision="allow",
            reason="trusted_project",
            canonical_path=str(ctx.cwd),
            restricted=updated.restricted,
            detail={"tightened": sorted(updates)},
        )
        return updated

    @staticmethod
    def _require_directory(path, *, base, field: str = "path") -> tuple[Path, Path]:
        if path is None or not str(path).strip():
            raise WorkspaceError(f"{field} is required.", code="invalid_path")
        absolute = expand_path(path, base)
        if not absolute.exists():
            raise WorkspaceError(f"Directory does not exist: {absolute}", code="not_found")
        if not absolute.is_dir():
            raise WorkspaceError(f"Not a directory: {absolute}", code="not_a_directory")
        return absolute, canonical_path(absolute)
