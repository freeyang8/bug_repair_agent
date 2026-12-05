"""WorkspaceRegistry：持久化的项目分组与会话归属。

三层身份必须分开：
  - WorkspaceRecord.path        canonical realpath，项目分组身份
  - SessionHeader.cwd           会话创建时的原始项目，不可变
  - WorkspaceContext.cwd        当前有效工作目录，只有 Host 能移动

Registry 只负责第一层和"会话属于哪个项目"；有效目录由 Manager 管理，
写边界由权限层按有效目录解析。三者混在一起会导致移动目录时项目归属漂移。

持久化采用 records + state 两写，并用 `pendingMutation` 标记中间态；
启动时只按 marker 完成/回滚被标记的那一次操作，其余不一致一律 fail loud。
"""
from __future__ import annotations

import os
import stat as stat_module
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Sequence

from .errors import WorkspaceError
from .paths import (
    default_workspace_title,
    fully_qualified_path,
    realpath_normalize,
)
from .registry_store import WorkspaceCorruptionError, WorkspaceStore, initialState

SORT_ORDERS = ("default",)


class WorkspaceUnknownSessionError(WorkspaceError):
    code = "session_not_found"


class WorkspaceActiveSessionError(WorkspaceError):
    code = "session_active"

    def __init__(self, session_id: str, activity: Sequence[str]):
        super().__init__(
            f"Cannot archive session {session_id!r}: it is still active "
            f"({', '.join(str(item) for item in activity)}).",
            code=self.code,
            detail={"session_id": str(session_id), "activity": [str(item) for item in activity]},
        )


@dataclass(frozen=True)
class WorkspaceRecord:
    path: str
    title: str
    session_ids: tuple[str, ...] = ()
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "title": self.title,
            "sessionIds": list(self.session_ids),
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "WorkspaceRecord":
        return cls(
            path=str(data.get("path") or ""),
            title=str(data.get("title") or ""),
            session_ids=tuple(str(item) for item in (data.get("sessionIds") or [])),
            created_at=str(data.get("createdAt") or ""),
            updated_at=str(data.get("updatedAt") or ""),
        )


def _nowIso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _pathKey(path) -> str:
    text = str(realpath_normalize(path)) if fully_qualified_path(path) else str(path)
    return os.path.normcase(text) if os.name == "nt" else text


class WorkspaceRegistry:
    def __init__(
        self,
        *,
        store: WorkspaceStore | None = None,
        header_provider: Callable[[str], dict | None] | None = None,
        session_lister: Callable[[], Iterable[str]] | None = None,
        activity_provider: Callable[[str], Sequence[str]] | None = None,
        stop_provider: Callable[[str], None] | None = None,
    ) -> None:
        self._store = store or WorkspaceStore()
        self._header_provider = header_provider
        self._session_lister = session_lister
        self._activity_provider = activity_provider
        self._stop_provider = stop_provider
        self._lock = threading.RLock()
        self._records: dict[str, WorkspaceRecord] = {}
        self._state: dict = initialState()
        self._initialized = False

    # ---------------------------------------------------------- 生命周期

    def initialize(self, *, default_directory=None) -> None:
        """加载并校验；首次启动时从 header 做一次性 bootstrap。

        `default_directory` 只在 registry 与 Session 历史都为空时使用；
        删除过默认 Workspace 后不会再自动重建（defaultWorkspaceId 保留）。
        """
        with self._lock:
            records, state = self._load()
            records, state = self._recoverPending(records, state)
            self._validate(records, state)

            if not state.get("initialized"):
                headers = self._list_headers()
                if headers:
                    records, state = self._bootstrap(records, state, headers)
                elif not records and not state.get("workspaceIds"):
                    if default_directory is not None and not self._hasSessionHistory():
                        records, state = self._createDefault(records, state, default_directory)
                    else:
                        state = {**state, "initialized": True}
                        self._store.saveState(state)
                else:
                    state = {**state, "initialized": True}
                    self._store.saveState(state)
            else:
                self._validate(records, state, strict=True)

            self._records = records
            self._state = state
            self._initialized = True

    def initializeDefault(self, resolve_directory) -> WorkspaceRecord | None:
        """首次使用时创建默认 Workspace；只在 registry 与历史都为空时生效。"""
        with self._lock:
            if not self._initialized:
                self.initialize(default_directory=None)
            if self._state.get("defaultWorkspaceId"):
                return self._records.get(str(self._state["defaultWorkspaceId"]))
            if self._state.get("workspaceIds") or self._list_headers() or self._hasSessionHistory():
                return None
            directory = resolve_directory() if callable(resolve_directory) else resolve_directory
            return self._createDefaultAndCommit(directory)

    # ---------------------------------------------------------- 读

    def get(self, workspace_id) -> WorkspaceRecord | None:
        with self._lock:
            return self._records.get(str(workspace_id))

    def list(self) -> list[WorkspaceRecord]:
        with self._lock:
            return [
                self._records[wid]
                for wid in self._state.get("workspaceIds") or []
                if wid in self._records
            ]

    def find_by_path(self, path) -> WorkspaceRecord | None:
        try:
            canonical = realpath_normalize(path)
        except (ValueError, OSError):
            return None
        key = _pathKey(canonical)
        with self._lock:
            for record in self._records.values():
                if _pathKey(record.path) == key:
                    return record
        return None

    def resolveByPath(self, path) -> WorkspaceRecord | None:
        return self.find_by_path(path)

    def id_for_path(self, path) -> str | None:
        try:
            canonical = realpath_normalize(path)
        except (ValueError, OSError):
            return None
        key = _pathKey(canonical)
        with self._lock:
            for workspace_id, record in self._records.items():
                if _pathKey(record.path) == key:
                    return workspace_id
        return None

    def session_ids(self, workspace_id) -> list[str]:
        with self._lock:
            record = self._records.get(str(workspace_id))
            if record is None:
                return []
            return [sid for sid in record.session_ids if self._candidateMatches(sid, record.path)]

    def workspace_for_session(self, session_id) -> WorkspaceRecord | None:
        sid = str(session_id)
        with self._lock:
            for record in self._records.values():
                if sid in record.session_ids and self._candidateMatches(sid, record.path):
                    return record
        return None

    def workspace_id_for_session(self, session_id) -> str | None:
        sid = str(session_id)
        with self._lock:
            for workspace_id, record in self._records.items():
                if sid in record.session_ids and self._candidateMatches(sid, record.path):
                    return workspace_id
        return None

    def status(self, workspace_id) -> str:
        with self._lock:
            record = self._records.get(str(workspace_id))
            if record is None:
                return "missing"
        try:
            return "ok" if Path(record.path).is_dir() else "missing-dir"
        except OSError:
            return "missing-dir"

    @property
    def archived_session_ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(str(item) for item in self._state.get("archivedSessionIds") or [])

    @property
    def pinned_session_ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(str(item) for item in self._state.get("pinnedSessionIds") or [])

    def is_archived(self, session_id) -> bool:
        return str(session_id) in self.archived_session_ids

    def is_pinned(self, session_id) -> bool:
        return str(session_id) in self.pinned_session_ids

    def describe(self) -> list[dict]:
        with self._lock:
            result = []
            for workspace_id in self._state.get("workspaceIds") or []:
                record = self._records.get(workspace_id)
                if record is None:
                    continue
                result.append(
                    {
                        "id": workspace_id,
                        "path": record.path,
                        "title": record.title,
                        "session_ids": [
                            sid
                            for sid in record.session_ids
                            if self._candidateMatches(sid, record.path)
                        ],
                        "status": self._statusOf(record),
                        "created_at": record.created_at,
                        "updated_at": record.updated_at,
                    }
                )
            return result

    def stateSnapshot(self) -> dict:
        with self._lock:
            return {
                "initialized": bool(self._state.get("initialized")),
                "workspaceIds": list(self._state.get("workspaceIds") or []),
                "archivedSessionIds": list(self._state.get("archivedSessionIds") or []),
                "pinnedSessionIds": list(self._state.get("pinnedSessionIds") or []),
                "defaultWorkspaceId": self._state.get("defaultWorkspaceId"),
                "pendingMutation": self._state.get("pendingMutation"),
            }

    # ---------------------------------------------------------- 写：项目

    def create(self, path, title: str | None = None) -> WorkspaceRecord:
        with self._lock:
            self._requireInitialized()
            return self._createCanonical(path, title)

    def _createCanonical(self, path, title: str | None = None) -> WorkspaceRecord:
        if not fully_qualified_path(path):
            raise WorkspaceError(
                f"Workspace path must be fully qualified: {path!r}", code="invalid_path"
            )
        try:
            canonical = realpath_normalize(path)
        except (ValueError, OSError) as exc:
            raise WorkspaceError(f"Cannot resolve path: {path}", code="invalid_path") from exc
        try:
            info = os.stat(str(canonical))
        except FileNotFoundError as exc:
            raise WorkspaceError(f"Directory does not exist: {path}", code="not_found") from exc
        except OSError as exc:
            raise WorkspaceError(f"Cannot access path: {path}", code="not_found") from exc
        if not os.path.isdir(str(canonical)):
            raise WorkspaceError(f"Not a directory: {path}", code="not_a_directory")

        key = _pathKey(canonical)
        for existing in self._records.values():
            if _pathKey(existing.path) == key:
                return existing

        workspace_id = uuid.uuid4().hex
        now = _nowIso()
        record = WorkspaceRecord(
            path=str(canonical),
            title=(str(title).strip() if title and str(title).strip() else default_workspace_title(canonical)),
            session_ids=(),
            created_at=now,
            updated_at=now,
        )
        records = dict(self._records)
        records[workspace_id] = record
        state = dict(self._state)
        previous_state = dict(state)

        # 两写第一步：先写 pending marker，再写 record
        pending_state = {
            **state,
            "pendingMutation": {"operation": "create", "workspaceId": workspace_id},
            "initialized": True,
        }
        self._store.saveState(pending_state)
        try:
            self._store.saveRecords(records)
        except Exception:
            try:
                self._store.saveState(previous_state)
            except Exception:
                pass
            raise

        # 两写第二步：提交顺序并清除 marker
        final_state = {
            **pending_state,
            "pendingMutation": None,
            "workspaceIds": [workspace_id, *list(state.get("workspaceIds") or [])],
        }
        try:
            self._store.saveState(final_state)
        except Exception:
            try:
                self._store.saveRecords(dict(self._records))
            except Exception:
                pass
            raise

        self._records = records
        self._state = final_state
        return record

    def rename(self, workspace_id, title: str) -> WorkspaceRecord:
        with self._lock:
            self._requireInitialized()
            record = self._requireRecord(workspace_id)
            clean = str(title or "").strip()
            if not clean:
                raise WorkspaceError("Workspace title must not be empty.", code="invalid_title")
            updated = WorkspaceRecord(
                path=record.path,
                title=clean,
                session_ids=record.session_ids,
                created_at=record.created_at,
                updated_at=_nowIso(),
            )
            records = dict(self._records)
            records[str(workspace_id)] = updated
            self._store.saveRecords(records)
            self._records = records
            return updated

    def delete(self, workspace_id) -> bool:
        """只删注册记录与顺序；目录、文件、会话历史全部保留。"""
        with self._lock:
            self._requireInitialized()
            wid = str(workspace_id)
            record = self._records.get(wid)
            if record is None:
                return False

            previous_state = dict(self._state)
            order = [item for item in self._state.get("workspaceIds") or [] if item != wid]
            pending_state = {
                **self._state,
                "workspaceIds": order,
                "pendingMutation": {"operation": "delete", "workspaceId": wid},
                "initialized": True,
            }
            self._store.saveState(pending_state)
            records = dict(self._records)
            records.pop(wid, None)
            try:
                self._store.saveRecords(records)
            except Exception:
                try:
                    self._store.saveState(previous_state)
                except Exception:
                    pass
                raise
            final_state = {**pending_state, "pendingMutation": None}
            try:
                self._store.saveState(final_state)
            except Exception:
                # 记录已删除；marker 留在磁盘上，下次启动会完成清理。
                pass
            self._records = records
            self._state = final_state
            return True

    def insert_before(self, workspace_id, before_id=None) -> list[str]:
        with self._lock:
            self._requireInitialized()
            wid = str(workspace_id)
            order = list(self._state.get("workspaceIds") or [])
            if wid not in order:
                raise WorkspaceError(f"Unknown workspace: {workspace_id}", code="workspace_not_found")
            if before_id is not None and str(before_id) not in order:
                raise WorkspaceError(f"Unknown anchor workspace: {before_id}", code="workspace_not_found")
            if before_id is not None and str(before_id) == wid:
                return order
            without = [item for item in order if item != wid]
            index = len(without) if before_id is None else without.index(str(before_id))
            updated = [*without[:index], wid, *without[index:]]
            state = {**self._state, "workspaceIds": updated}
            self._store.saveState(state)
            self._state = state
            return updated

    # ---------------------------------------------------------- 写：会话归属

    def attach_session(self, workspace_id, session_id) -> None:
        with self._lock:
            self._requireInitialized()
            record = self._requireRecord(workspace_id)
            sid = str(session_id)
            if sid in record.session_ids:
                return
            header = self._header(sid)
            if header is None:
                raise WorkspaceUnknownSessionError(
                    f"Cannot attach session {sid!r}: its header carries no cwd.",
                    detail={"session_id": sid},
                )
            cwd = header.get("cwd")
            if not fully_qualified_path(cwd):
                raise WorkspaceError(
                    f"Cannot attach session {sid!r}: header cwd is not fully qualified.",
                    code="invalid_session_cwd",
                    detail={"session_id": sid},
                )
            try:
                canonical = realpath_normalize(cwd)
                if not os.path.isdir(str(canonical)):
                    raise WorkspaceError(
                        f"Cannot attach session {sid!r}: its cwd is not a directory.",
                        code="not_a_directory",
                        detail={"session_id": sid},
                    )
            except WorkspaceError:
                raise
            except (OSError, ValueError) as exc:
                raise WorkspaceError(
                    f"Cannot attach session {sid!r}: its cwd does not resolve.",
                    code="invalid_session_cwd",
                    detail={"session_id": sid},
                ) from exc
            if _pathKey(canonical) != _pathKey(record.path):
                raise WorkspaceError(
                    f"Cannot attach session {sid!r}: its cwd resolves to {canonical}, "
                    f"not the workspace path {record.path}.",
                    code="workspace_cwd_mismatch",
                    detail={"session_id": sid, "cwd": str(canonical), "workspace": record.path},
                )
            self._mutateRecord(
                record,
                lambda current: (sid, *[item for item in current.session_ids if item != sid]),
            )

    def detach_session(self, session_id) -> bool:
        with self._lock:
            self._requireInitialized()
            sid = str(session_id)
            changed = False
            records = dict(self._records)
            for wid, record in list(records.items()):
                if sid not in record.session_ids:
                    continue
                records[wid] = WorkspaceRecord(
                    path=record.path,
                    title=record.title,
                    session_ids=tuple(item for item in record.session_ids if item != sid),
                    created_at=record.created_at,
                    updated_at=_nowIso(),
                )
                changed = True
            if changed:
                self._store.saveRecords(records)
                self._records = records
            return changed

    def insert_session_before(self, workspace_id, session_id, before_id=None) -> None:
        with self._lock:
            self._requireInitialized()
            record = self._requireRecord(workspace_id)
            sid = str(session_id)
            if sid not in record.session_ids:
                raise WorkspaceError(
                    f"Session {sid!r} is not accounted by this workspace.",
                    code="session_not_found",
                )
            if before_id is not None and str(before_id) not in record.session_ids:
                raise WorkspaceError(
                    f"Anchor session {before_id!r} is not accounted by this workspace.",
                    code="session_not_found",
                )
            if before_id is not None and str(before_id) == sid:
                return
            without = [item for item in record.session_ids if item != sid]
            index = len(without) if before_id is None else without.index(str(before_id))
            self._mutateRecord(record, lambda _current: tuple([*without[:index], sid, *without[index:]]))

    # ---------------------------------------------------------- 写：归档 / 置顶

    def archive_session(self, session_id, *, stop_activity: bool = False) -> None:
        with self._lock:
            self._requireInitialized()
            sid = str(session_id)
            if sid in (self._state.get("archivedSessionIds") or []):
                return
            if not self._sessionKnown(sid):
                raise WorkspaceUnknownSessionError(
                    f"Cannot archive session {sid!r}: no such session.", detail={"session_id": sid}
                )
            if not stop_activity and self._activity_provider is not None:
                activity = list(self._activity_provider(sid) or [])
                if activity:
                    raise WorkspaceActiveSessionError(sid, activity)

            archived = [*list(self._state.get("archivedSessionIds") or []), sid]
            pinned = [item for item in self._state.get("pinnedSessionIds") or [] if item != sid]
            state = {
                **self._state,
                "archivedSessionIds": archived,
                "pinnedSessionIds": pinned,
            }
            self._store.saveState(state)
            self._state = state
            if stop_activity and self._stop_provider is not None:
                try:
                    self._stop_provider(sid)
                except Exception:
                    pass

    def unarchive_session(self, session_id) -> None:
        with self._lock:
            self._requireInitialized()
            sid = str(session_id)
            archived = self._state.get("archivedSessionIds") or []
            if sid not in archived:
                return
            state = {
                **self._state,
                "archivedSessionIds": [item for item in archived if item != sid],
            }
            self._store.saveState(state)
            self._state = state

    def pin_session(self, session_id) -> None:
        with self._lock:
            self._requireInitialized()
            sid = str(session_id)
            if sid in (self._state.get("pinnedSessionIds") or []):
                return
            if sid in (self._state.get("archivedSessionIds") or []):
                raise WorkspaceError(
                    f"Cannot pin session {sid!r}: it is archived.", code="session_archived"
                )
            if not self._sessionKnown(sid):
                raise WorkspaceUnknownSessionError(
                    f"Cannot pin session {sid!r}: no such session.", detail={"session_id": sid}
                )
            state = {
                **self._state,
                "pinnedSessionIds": [sid, *list(self._state.get("pinnedSessionIds") or [])],
            }
            self._store.saveState(state)
            self._state = state

    def unpin_session(self, session_id) -> None:
        with self._lock:
            self._requireInitialized()
            sid = str(session_id)
            pinned = self._state.get("pinnedSessionIds") or []
            if sid not in pinned:
                return
            state = {**self._state, "pinnedSessionIds": [item for item in pinned if item != sid]}
            self._store.saveState(state)
            self._state = state

    # ---------------------------------------------------------- 内部：加载/恢复/校验

    def _requireInitialized(self) -> None:
        if not self._initialized:
            self.initialize()

    def _load(self) -> tuple[dict[str, WorkspaceRecord], dict]:
        try:
            raw_records, state = self._store.load()
        except WorkspaceCorruptionError as exc:
            raise WorkspaceError(str(exc), code="registry_corrupt") from exc
        records: dict[str, WorkspaceRecord] = {}
        for workspace_id, payload in raw_records.items():
            records[str(workspace_id)] = WorkspaceRecord.from_dict(payload)
        return records, state

    def _recoverPending(self, records: dict[str, WorkspaceRecord], state: dict):
        pending = state.get("pendingMutation")
        if not isinstance(pending, dict):
            return records, {**state, "pendingMutation": None}
        workspace_id = str(pending.get("workspaceId") or "")
        operation = str(pending.get("operation") or "")
        if operation not in ("create", "delete") or not workspace_id:
            raise WorkspaceError(
                f"Workspace registry has an invalid pending mutation: {pending!r}",
                code="registry_corrupt",
            )
        if workspace_id in (state.get("workspaceIds") or []):
            raise WorkspaceError(
                f"Workspace registry is inconsistent: pending {operation} workspace "
                f"{workspace_id!r} is still present in registry order.",
                code="registry_corrupt",
            )
        # create 的 record 未进入 order ⇒ 回滚；delete 的 record 可能残留 ⇒ 再删一次
        cleaned = dict(records)
        cleaned.pop(workspace_id, None)
        recovered_state = {**state, "pendingMutation": None}
        self._store.saveRecords(cleaned)
        self._store.saveState(recovered_state)
        return cleaned, recovered_state

    def _validate(self, records: dict, state: dict, *, strict: bool = False) -> None:
        def fail(message: str):
            raise WorkspaceError(f"Workspace registry is inconsistent: {message}", code="registry_corrupt")

        order = state.get("workspaceIds")
        if not isinstance(order, list):
            fail("workspaceIds must be an array")
        seen: set[str] = set()
        for item in order:
            if not isinstance(item, str):
                fail("workspaceIds contains a non-string id")
            if item in seen:
                fail(f"registry order repeats workspace {item!r}")
            seen.add(item)
            if item not in records:
                fail(f"registry order references missing workspace {item!r}")

        initialized = bool(state.get("initialized"))
        if initialized and strict and len(seen) != len(records):
            orphan = next((key for key in records if key not in seen), "")
            fail(f"workspace {orphan!r} is absent from registry order")

        paths: dict[str, str] = {}
        accounted: dict[str, str] = {}
        for workspace_id, record in records.items():
            if not record.path or not fully_qualified_path(record.path):
                fail(f"workspace {workspace_id!r} has a non-absolute path")
            if not record.title:
                fail(f"workspace {workspace_id!r} has an empty title")
            key = _pathKey(record.path)
            holder = paths.get(key)
            if holder is not None:
                fail(f"path {record.path!r} is claimed by both {holder!r} and {workspace_id!r}")
            paths[key] = workspace_id
            if len(set(record.session_ids)) != len(record.session_ids):
                fail(f"workspace {workspace_id!r} repeats a session id")
            for session_id in record.session_ids:
                owner = accounted.get(session_id)
                if owner is not None:
                    fail(
                        f"session {session_id!r} is accounted by both "
                        f"{owner!r} and {workspace_id!r}"
                    )
                accounted[session_id] = workspace_id

        for field_name in ("archivedSessionIds", "pinnedSessionIds"):
            values = state.get(field_name) or []
            if not isinstance(values, list) or any(not isinstance(item, str) for item in values):
                fail(f"{field_name} must be an array of session ids")
            if len(set(values)) != len(values):
                fail(f"{field_name} repeats a session id")

        default_id = state.get("defaultWorkspaceId")
        if default_id is not None and not isinstance(default_id, str):
            fail("defaultWorkspaceId must be a string or null")

    def _bootstrap(self, records: dict, state: dict, headers: list[dict]):
        groups: dict[str, list[dict]] = {}
        for header in headers:
            cwd = header.get("cwd")
            if not fully_qualified_path(cwd):
                continue
            try:
                canonical = realpath_normalize(cwd)
                if not os.path.isdir(str(canonical)):
                    continue
            except (OSError, ValueError):
                continue
            groups.setdefault(str(canonical), []).append(header)

        ordered = sorted(
            groups.items(),
            key=lambda item: (
                max(str(header.get("createdAt") or "") for header in item[1]),
                item[0],
            ),
            reverse=True,
        )

        by_path = {_pathKey(record.path): workspace_id for workspace_id, record in records.items()}
        accounted = {sid for record in records.values() for sid in record.session_ids}
        next_records = dict(records)
        order: list[str] = []

        for path, group in ordered:
            key = _pathKey(path)
            workspace_id = by_path.get(key)
            group_ids = [
                str(header.get("sessionId"))
                for header in sorted(
                    group,
                    key=lambda item: str(item.get("createdAt") or ""),
                    reverse=True,
                )
                if header.get("sessionId") and str(header.get("sessionId")) not in accounted
            ]
            if workspace_id is None:
                if not group_ids:
                    continue
                workspace_id = uuid.uuid4().hex
                created = max(str(header.get("createdAt") or _nowIso()) for header in group)
                next_records[workspace_id] = WorkspaceRecord(
                    path=path,
                    title=default_workspace_title(path),
                    session_ids=tuple(group_ids),
                    created_at=created,
                    updated_at=created,
                )
                by_path[key] = workspace_id
            else:
                record = next_records[workspace_id]
                if group_ids:
                    next_records[workspace_id] = WorkspaceRecord(
                        path=record.path,
                        title=record.title,
                        session_ids=tuple([*group_ids, *record.session_ids]),
                        created_at=record.created_at,
                        updated_at=_nowIso(),
                    )
            accounted.update(group_ids)
            order.append(workspace_id)

        for workspace_id in records:
            if workspace_id not in order:
                order.append(workspace_id)

        next_state = {
            **state,
            "initialized": True,
            "workspaceIds": order,
            "pendingMutation": None,
        }
        self._store.saveRecords(next_records)
        self._store.saveState(next_state)
        return next_records, next_state

    def _createDefault(self, records: dict, state: dict, requested_directory):
        path = requested_directory
        if not fully_qualified_path(path):
            raise WorkspaceError(
                f"Default workspace path must be fully qualified: {path!r}",
                code="invalid_path",
            )
        Path(str(path)).mkdir(parents=True, exist_ok=True)
        canonical = realpath_normalize(path)
        workspace_id = uuid.uuid4().hex
        now = _nowIso()
        record = WorkspaceRecord(
            path=str(canonical),
            title=default_workspace_title(path, canonical=False),
            session_ids=(),
            created_at=now,
            updated_at=now,
        )
        records = {**records, workspace_id: record}
        state = {
            **state,
            "initialized": True,
            "defaultWorkspaceId": workspace_id,
            "workspaceIds": [workspace_id, *list(state.get("workspaceIds") or [])],
            "pendingMutation": None,
        }
        self._store.saveRecords(records)
        self._store.saveState(state)
        return records, state

    def _createDefaultAndCommit(self, directory) -> WorkspaceRecord | None:
        records, state = self._load()
        records, state = self._createDefault(records, state, directory)
        self._records = records
        self._state = state
        default_id = state.get("defaultWorkspaceId")
        return records.get(str(default_id)) if default_id else None

    # ---------------------------------------------------------- 内部：辅助

    def _requireRecord(self, workspace_id) -> WorkspaceRecord:
        record = self._records.get(str(workspace_id))
        if record is None:
            raise WorkspaceError(
                f"Unknown workspace: {workspace_id}", code="workspace_not_found"
            )
        return record

    def _mutateRecord(self, record: WorkspaceRecord, fn) -> None:
        workspace_id = next(
            (wid for wid, item in self._records.items() if item is record),
            None,
        )
        if workspace_id is None:
            raise WorkspaceError("Workspace record is no longer registered.", code="workspace_not_found")
        session_ids = fn(record)
        kept = tuple(
            sid for sid in session_ids if self._candidateMatches(sid, record.path)
        )
        updated = WorkspaceRecord(
            path=record.path,
            title=record.title,
            session_ids=kept,
            created_at=record.created_at,
            updated_at=_nowIso(),
        )
        records = dict(self._records)
        records[workspace_id] = updated
        self._store.saveRecords(records)
        self._records = records

    def _header(self, session_id) -> dict | None:
        if self._header_provider is None:
            return None
        try:
            header = self._header_provider(str(session_id))
        except Exception:
            return None
        return header if isinstance(header, dict) else None

    def _hasSessionHistory(self) -> bool:
        if self._session_lister is None:
            return False
        try:
            return any(True for _ in self._session_lister())
        except Exception:
            return False

    def _list_headers(self) -> list[dict]:
        if self._header_provider is None:
            return []
        ids: list[str] = []
        if self._session_lister is not None:
            try:
                ids = [str(item) for item in self._session_lister()]
            except Exception:
                ids = []
        headers: list[dict] = []
        for session_id in ids:
            header = self._header(session_id)
            if header is not None:
                headers.append(header)
        return headers

    def _candidateMatches(self, session_id: str, workspace_path: str) -> bool:
        header = self._header(session_id)
        if header is None:
            return False
        cwd = header.get("cwd")
        if not fully_qualified_path(cwd):
            return False
        try:
            canonical = realpath_normalize(cwd)
            info = os.stat(str(canonical))
        except FileNotFoundError:
            # 已经 attach 的会话：原始路径暂不存在也保留归属，但不重建目录
            return True
        except NotADirectoryError:
            return True
        except OSError:
            return False
        except ValueError:
            return False
        if not stat_module.S_ISDIR(info.st_mode):
            return False
        return _pathKey(canonical) == _pathKey(workspace_path)

    def _sessionKnown(self, session_id: str) -> bool:
        if self._header(session_id) is not None:
            return True
        if self._session_lister is not None:
            try:
                return session_id in {str(item) for item in self._session_lister()}
            except Exception:
                return False
        return False

    @staticmethod
    def _statusOf(record: WorkspaceRecord) -> str:
        try:
            return "ok" if Path(record.path).is_dir() else "missing-dir"
        except OSError:
            return "missing-dir"

    def resetForTests(self) -> None:
        with self._lock:
            self._records = {}
            self._state = initialState()
            self._initialized = False


__all__ = [
    "WorkspaceRecord",
    "WorkspaceRegistry",
    "WorkspaceUnknownSessionError",
    "WorkspaceActiveSessionError",
]
