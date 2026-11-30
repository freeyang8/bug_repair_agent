"""三个文件工具的协作状态：readFileState、writePermissionStash、路径级文件锁。"""
from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

from .paths import normalize_for_match


@dataclass
class FileReadRecord:
    path: str
    content: str
    timestamp: float
    mtime: float
    size: int
    offset: int | None = None
    limit: int | None = None
    is_partial_view: bool = False
    content_not_in_model_context: bool = False

    def is_stale(self, current_mtime: float | None = None) -> bool:
        reference = self.mtime if current_mtime is None else float(current_mtime)
        return abs(reference - self.mtime) > 1e-6

    @property
    def covers_whole_file(self) -> bool:
        return not self.is_partial_view


class ReadFileState:
    """进程级读状态；key 用规范化真实路径，避免大小写/符号链接绕开。"""

    def __init__(self) -> None:
        self._records: dict[str, FileReadRecord] = {}
        self._write_stash: set[str] = set()
        self._lock = threading.RLock()

    @staticmethod
    def key(path) -> str:
        return normalize_for_match(path)

    def record(
        self,
        path,
        content: str,
        *,
        mtime: float | None = None,
        size: int | None = None,
        offset: int | None = None,
        limit: int | None = None,
        is_partial_view: bool = False,
        content_not_in_model_context: bool = False,
    ) -> FileReadRecord:
        stat = None
        try:
            stat = os.stat(path)
        except OSError:
            stat = None
        record = FileReadRecord(
            path=str(path),
            content=content,
            timestamp=time.time(),
            mtime=float(mtime if mtime is not None else (stat.st_mtime if stat else 0.0)),
            size=int(size if size is not None else (stat.st_size if stat else len(content.encode("utf-8")))),
            offset=offset,
            limit=limit,
            is_partial_view=bool(is_partial_view),
            content_not_in_model_context=bool(content_not_in_model_context),
        )
        with self._lock:
            self._records[self.key(path)] = record
        return record

    def get(self, path) -> FileReadRecord | None:
        with self._lock:
            return self._records.get(self.key(path))

    def is_fresh(self, path) -> bool:
        record = self.get(path)
        if record is None:
            return False
        try:
            current = os.stat(path).st_mtime
        except OSError:
            return False
        return not record.is_stale(current)

    def current_mtime(self, path) -> float | None:
        try:
            return os.stat(path).st_mtime
        except OSError:
            return None

    def mark_not_in_model_context(self, path) -> None:
        record = self.get(path)
        if record is not None:
            record.content_not_in_model_context = True

    def invalidate(self, path) -> None:
        with self._lock:
            self._records.pop(self.key(path), None)

    # ---------------------------------------------------------- write stash

    def stash_write_permission(self, path) -> None:
        with self._lock:
            self._write_stash.add(self.key(path))

    def has_write_permission(self, path) -> bool:
        with self._lock:
            return self.key(path) in self._write_stash

    def clear(self) -> None:
        with self._lock:
            self._records.clear()
            self._write_stash.clear()

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "reads": {
                    key: {
                        "path": record.path,
                        "mtime": record.mtime,
                        "size": record.size,
                        "partial": record.is_partial_view,
                    }
                    for key, record in self._records.items()
                },
                "write_stash": len(self._write_stash),
            }


class FileLockManager:
    """同一路径的写入串行执行；不同路径互不阻塞。"""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, threading.RLock] = {}

    def _lock_for(self, path) -> threading.RLock:
        key = normalize_for_match(path)
        with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._locks[key] = lock
            return lock

    @contextmanager
    def lock(self, path) -> Iterator[None]:
        lock = self._lock_for(path)
        lock.acquire()
        try:
            yield
        finally:
            lock.release()

    def clear(self) -> None:
        with self._guard:
            self._locks.clear()


read_file_state = ReadFileState()
file_locks = FileLockManager()


@dataclass
class FileSnapshot:
    path: str
    existed: bool
    content: str | None
    mtime: float | None
    size: int
    taken_at: float = field(default_factory=time.time)


class FileHistory:
    """写前快照，供 checkpoint / rewind 使用（本项目只保留最近 N 份）。"""

    def __init__(self, limit: int = 20) -> None:
        self.limit = limit
        self._history: dict[str, list[FileSnapshot]] = {}
        self._lock = threading.RLock()

    def snapshot(self, path) -> FileSnapshot:
        key = normalize_for_match(path)
        try:
            stat = os.stat(path)
            content = Path(path).read_text(encoding="utf-8", errors="replace")
            snap = FileSnapshot(str(path), True, content, stat.st_mtime, stat.st_size)
        except (OSError, UnicodeError):
            snap = FileSnapshot(str(path), False, None, None, 0)
        with self._lock:
            entries = self._history.setdefault(key, [])
            entries.append(snap)
            if len(entries) > self.limit:
                del entries[: len(entries) - self.limit]
        return snap

    def history(self, path) -> list[FileSnapshot]:
        with self._lock:
            return list(self._history.get(normalize_for_match(path), []))

    def last(self, path) -> FileSnapshot | None:
        entries = self.history(path)
        return entries[-1] if entries else None

    def restore(self, snapshot: FileSnapshot) -> None:
        target = Path(snapshot.path)
        if not snapshot.existed or snapshot.content is None:
            if target.exists():
                target.unlink()
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(snapshot.content, encoding="utf-8")

    def clear(self) -> None:
        with self._lock:
            self._history.clear()


file_history = FileHistory()
