"""后台子代理任务注册表：一次 Task(run_in_background=True) = 一个 SubagentTask。

仿 shell_runtime/tasks.py 的形态：task_id、会话所有权、status、report 缓冲、完成通知。
停止采用协作式取消：TaskStop 置位 cancel_event，runner 在每次模型调用前检查并退出；
正在执行的单个工具调用不会被强行打断（Python 线程无法安全终止）。
"""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Iterator

from .runner import (
    STATUS_COMPLETED,
    STATUS_ERROR,
    STATUS_KILLED,
    STATUS_MAX_TURNS,
)

MAX_TASKS_PER_SESSION = 50

STATUS_RUNNING = "running"

FINAL_STATUSES = (STATUS_COMPLETED, STATUS_MAX_TURNS, STATUS_KILLED, STATUS_ERROR)


@dataclass
class SubagentTask:
    session_id: str
    subagent_type: str
    prompt: str = ""
    description: str = ""
    task_id: str = field(default_factory=lambda: f"sub-{uuid.uuid4().hex[:12]}")
    status: str = STATUS_RUNNING
    started_at: float = field(default_factory=time.time)
    ended_at: float | None = None
    turns: int = 0
    report: str = ""
    subagent_session_id: str = ""
    error: str = ""
    stop_requested: bool = False
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    thread: threading.Thread | None = field(default=None, repr=False)

    @property
    def duration_ms(self) -> int:
        end = self.ended_at or time.time()
        return int((end - self.started_at) * 1000)

    @property
    def running(self) -> bool:
        return self.status == STATUS_RUNNING

    def to_dict(self) -> dict:
        data = {
            "subagent_type": self.subagent_type,
            "task_id": self.task_id,
            "status": self.status,
            "turns": self.turns,
            "report": self.report,
            "subagent_session_id": self.subagent_session_id,
            "backgrounded": True,
            "duration_ms": self.duration_ms,
        }
        if self.description:
            data["description"] = self.description
        if self.error:
            data["error"] = self.error
        return data


class SubagentTaskRegistry:
    """线程安全；每会话保留最近 50 个已结束任务，正在跑的永不淘汰。"""

    def __init__(self, keep: int = MAX_TASKS_PER_SESSION) -> None:
        self._lock = threading.RLock()
        self._by_id: dict[str, SubagentTask] = {}
        self._by_session: dict[str, list[str]] = {}
        self._notifications: dict[str, list[dict]] = {}
        self.keep = max(1, int(keep))

    # ---------------------------------------------------------- 注册表

    def add(self, task: SubagentTask) -> SubagentTask:
        with self._lock:
            self._by_id[task.task_id] = task
            self._by_session.setdefault(task.session_id, []).append(task.task_id)
            self.prune(task.session_id)
        return task

    def get(self, task_id: str) -> SubagentTask | None:
        with self._lock:
            return self._by_id.get(str(task_id))

    def list(self, session_id: str) -> list[SubagentTask]:
        with self._lock:
            ids = list(self._by_session.get(str(session_id), []))
            return [self._by_id[item] for item in ids if item in self._by_id]

    def running(self, session_id: str | None = None) -> list[SubagentTask]:
        tasks = self.list(session_id) if session_id is not None else list(self)
        return [task for task in tasks if task.running]

    def prune(self, session_id: str) -> int:
        with self._lock:
            ids = self._by_session.get(str(session_id), [])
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
            self._notifications.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._by_id)

    def __iter__(self) -> Iterator[SubagentTask]:
        with self._lock:
            return iter(list(self._by_id.values()))

    # ---------------------------------------------------------- 执行

    def start(
        self,
        runner,
        subagent_type: str,
        prompt: str,
        parent_context,
        *,
        description: str = "",
    ) -> SubagentTask:
        """启动后台线程并立即返回任务句柄；失败在任务状态里体现，不抛给父级。"""
        task = SubagentTask(
            session_id=str(getattr(parent_context, "session_id", None) or "adhoc"),
            subagent_type=str(subagent_type),
            prompt=str(prompt),
            description=str(description or ""),
        )
        self.add(task)
        thread = threading.Thread(
            target=self._execute,
            args=(task, runner, str(prompt), parent_context),
            name=f"subagent-{task.task_id}",
            daemon=True,
        )
        task.thread = thread
        thread.start()
        return task

    def _execute(self, task: SubagentTask, runner, prompt: str, parent_context) -> None:
        try:
            run = runner.run(
                task.subagent_type,
                prompt,
                parent_context,
                description=task.description,
                task_id=task.task_id,
                cancel_event=task.cancel_event,
            )
        except Exception as exc:  # noqa: BLE001 - 后台失败只落状态，不能拖垮父图
            self._finish(
                task,
                status=STATUS_ERROR,
                report=f"{type(exc).__name__}: {exc}",
                error=f"{type(exc).__name__}: {exc}",
            )
            return
        self._finish(
            task,
            status=run.status,
            turns=run.turns,
            report=run.report,
            subagent_session_id=run.subagent_session_id,
            error=run.error,
        )

    def _finish(
        self,
        task: SubagentTask,
        *,
        status: str,
        turns: int = 0,
        report: str = "",
        subagent_session_id: str = "",
        error: str = "",
    ) -> None:
        with self._lock:
            task.ended_at = time.time()
            task.turns = int(turns or 0)
            task.report = str(report or "")
            task.subagent_session_id = str(subagent_session_id or "")
            task.error = str(error or "")
            self._notifications.setdefault(task.session_id, []).append(
                {
                    "task_id": task.task_id,
                    "subagent_type": task.subagent_type,
                    "status": status,
                    "turns": task.turns,
                    "report_chars": len(task.report),
                    "duration_ms": task.duration_ms,
                    "description": task.description,
                }
            )
            # 最后才置位：读方看到"已结束"时，通知一定已经入队
            task.status = status

    # ---------------------------------------------------------- 查询 / 控制

    def output(
        self,
        task_id: str,
        offset: int = 1,
        limit: int = 200,
        session_id: str | None = None,
    ) -> dict:
        task = self.get(str(task_id))
        if task is None:
            return {"ok": False, "error_code": "task_not_found", "task_id": task_id}
        if session_id is not None and task.session_id != str(session_id):
            return {"ok": False, "error_code": "task_not_owner", "task_id": task_id}

        if task.running:
            text = (
                f"Subagent ({task.subagent_type}) is still running. "
                "Use TaskOutput again later, or TaskStop to cancel it."
            )
            lines = [text]
        else:
            text = task.report or "(empty report)"
            lines = text.splitlines() or [""]

        total = len(lines)
        offset = max(1, int(offset or 1))
        limit = max(1, min(int(limit or 200), 2_000))
        chunk = lines[offset - 1: offset - 1 + limit]
        return {
            "ok": True,
            "kind": "subagent",
            "task_id": task.task_id,
            "status": task.status,
            "subagent_type": task.subagent_type,
            "turns": task.turns,
            "subagent_session_id": task.subagent_session_id,
            "description": task.description,
            "total_lines": total,
            "offset": offset,
            "limit": limit,
            "next_offset": offset + len(chunk) if offset - 1 + len(chunk) < total else None,
            "text": "\n".join(chunk),
        }

    def stop(self, task_id: str, session_id: str | None = None) -> dict:
        task = self.get(str(task_id))
        if task is None:
            return {"ok": False, "error_code": "task_not_found", "task_id": task_id}
        if session_id is not None and task.session_id != str(session_id):
            return {"ok": False, "error_code": "task_not_owner", "task_id": task_id}
        if not task.running:
            return {
                "ok": True,
                "kind": "subagent",
                "already_finished": True,
                "status": task.status,
                "task_id": task.task_id,
            }
        task.stop_requested = True
        task.cancel_event.set()
        return {
            "ok": True,
            "kind": "subagent",
            "task_id": task.task_id,
            "status": "stopping",
            "graceful": True,
        }

    # ---------------------------------------------------------- 通知

    def notifications(self, session_id: str) -> list[dict]:
        """取走并清空：一次对话里完成通知只出现一次。"""
        with self._lock:
            return self._notifications.pop(str(session_id), [])

    def resetForTests(self) -> None:
        for task in list(self):
            task.cancel_event.set()
        with self._lock:
            self._by_id.clear()
            self._by_session.clear()
            self._notifications.clear()


_default_registry: SubagentTaskRegistry | None = None


def getSubagentTaskRegistry() -> SubagentTaskRegistry:
    global _default_registry
    if _default_registry is None:
        _default_registry = SubagentTaskRegistry()
    return _default_registry


def setSubagentTaskRegistry(registry: SubagentTaskRegistry | None) -> None:
    """替换进程级注册表；传 None 表示恢复默认单例（测试收尾用）。"""
    global _default_registry
    _default_registry = registry


def resetForTests() -> None:
    if _default_registry is not None:
        _default_registry.resetForTests()
