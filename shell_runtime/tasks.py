"""任务注册表：一次命令 = 一个 ShellTask，只活在内存里。"""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Iterator

from .output import OutputBuffer

MAX_TASKS_PER_SESSION = 50


@dataclass
class ShellTask:
    session_id: str
    command: str
    cwd: str
    tool_use_id: str = ""
    task_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    nonce: str = ""
    status: str = "running"  # running | completed | failed | killed
    pid: int | None = None
    started_at: float = field(default_factory=time.time)
    ended_at: float | None = None
    exit_code: int | None = None
    backgrounded: bool = False
    timed_out_after_ms: int | None = None
    stop_requested: bool = False
    output_path: str | None = None
    new_cwd: str | None = None
    sandbox_applied: bool = False
    sandbox_reason: str | None = None
    sandbox_start_failed: bool = False
    violations: list = field(default_factory=list)
    spawn: object | None = None
    stdout: OutputBuffer = field(default_factory=OutputBuffer)
    stderr: OutputBuffer = field(default_factory=OutputBuffer)
    watcher: threading.Thread | None = None
    readers: list = field(default_factory=list)
    _finish_lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    _finished: bool = False

    @property
    def duration_ms(self) -> int:
        end = self.ended_at or time.time()
        return int((end - self.started_at) * 1000)

    @property
    def running(self) -> bool:
        return self.status == "running"

    def to_dict(self, *, include_command: bool = True) -> dict:
        return {
            "task_id": self.task_id,
            "session_id": self.session_id,
            "status": self.status,
            "exit_code": self.exit_code,
            "backgrounded": self.backgrounded,
            "timed_out_after_ms": self.timed_out_after_ms,
            "duration_ms": self.duration_ms,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "output_path": self.output_path,
            "cwd": self.cwd,
            "new_cwd": self.new_cwd,
            "sandbox_applied": self.sandbox_applied,
            "sandbox_reason": self.sandbox_reason,
            "violations": list(self.violations),
            "command": self.command if include_command else None,
        }


class TaskRegistry:
    """线程安全；每会话保留最近 50 个已结束任务，正在跑的永不淘汰。"""

    def __init__(self, keep: int = MAX_TASKS_PER_SESSION) -> None:
        self._lock = threading.RLock()
        self._by_id: dict[str, ShellTask] = {}
        self._by_session: dict[str, list[str]] = {}
        self.keep = max(1, int(keep))

    def add(self, task: ShellTask) -> ShellTask:
        with self._lock:
            self._by_id[task.task_id] = task
            self._by_session.setdefault(task.session_id, []).append(task.task_id)
            self.prune(task.session_id)
        return task

    def get(self, task_id: str) -> ShellTask | None:
        with self._lock:
            return self._by_id.get(task_id)

    def list(self, session_id: str) -> list[ShellTask]:
        with self._lock:
            ids = list(self._by_session.get(session_id, []))
        return [self._by_id[item] for item in ids if item in self._by_id]

    def running(self, session_id: str | None = None) -> list[ShellTask]:
        tasks = self.list(session_id) if session_id is not None else list(self._by_id.values())
        return [task for task in tasks if task.running]

    def prune(self, session_id: str) -> int:
        with self._lock:
            ids = self._by_session.get(session_id, [])
            finished = [item for item in ids if not self._by_id[item].running]
            overflow = len(ids) - self.keep
            if overflow <= 0:
                return 0
            removed = 0
            for task_id in finished:
                if removed >= overflow:
                    break
                ids.remove(task_id)
                self._by_id.pop(task_id, None)
                removed += 1
            return removed

    def clear(self) -> None:
        with self._lock:
            self._by_id.clear()
            self._by_session.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._by_id)

    def __iter__(self) -> Iterator[ShellTask]:
        with self._lock:
            return iter(list(self._by_id.values()))
