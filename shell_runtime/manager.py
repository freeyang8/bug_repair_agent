"""ShellRuntime：把命令变成"可观察、可停止、可翻页"的任务。

同步实现（不引入 asyncio）：调用线程 `wait(timeout)`，读线程持续把输出抽进缓冲；
超时不杀进程，转后台并立刻返回 task_id。
"""
from __future__ import annotations

import os
import re
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from . import process as shell_process
from .config import ShellConfig
from .sandbox import (
    SandboxConfig,
    SandboxPolicy,
    detectProxyDenial,
    formatViolations,
    parseViolations,
    removeCommandScript,
    removeSettings,
)
from .output import OutputBuffer, decodeOutput, formatResult
from .tasks import ShellTask, TaskRegistry

_SAFE = re.compile(r"[^A-Za-z0-9_.-]")
MAX_OUTPUT_FILE_BYTES = 10 * 1024 * 1024


def _home() -> Path:
    raw = (os.environ.get("BUG_REPAIR_AGENT_HOME") or "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".bug_repair_agent"


def _safe(value) -> str:
    text = _SAFE.sub("-", str(value or "unknown"))[:64]
    return text or "unknown"


@dataclass
class RunOutcome:
    task_id: str
    backgrounded: bool
    exit_code: int | None
    duration_ms: int
    text: str
    new_cwd: str | None = None
    output_path: str | None = None
    timed_out_after_ms: int | None = None
    truncated: bool = False
    info: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "backgrounded": self.backgrounded,
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
            "new_cwd": self.new_cwd,
            "output_path": self.output_path,
            "timed_out_after_ms": self.timed_out_after_ms,
            "truncated": self.truncated,
        }


class _RawSink:
    """读线程写原始输出到临时文件（有上限）；结束时统一脱敏再落最终文件。"""

    def __init__(self, path: Path, cap: int) -> None:
        self.path = path
        self.cap = max(0, int(cap))
        self.written = 0
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = open(self.path, "wb")

    def write(self, text: str) -> None:
        if not text:
            return
        data = text.encode("utf-8", errors="replace")
        with self._lock:
            if self.written >= self.cap:
                return
            room = self.cap - self.written
            chunk = data[:room]
            self._handle.write(chunk)
            self._handle.flush()
            self.written += len(chunk)

    def close(self) -> None:
        with self._lock:
            try:
                self._handle.close()
            except Exception:
                pass

    def read_text(self) -> str:
        try:
            return self.path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def discard(self) -> None:
        try:
            self.path.unlink()
        except OSError:
            pass


class ShellRuntime:
    def __init__(
        self,
        config: ShellConfig | None = None,
        registry: TaskRegistry | None = None,
        sandbox_config: SandboxConfig | None = None,
    ) -> None:
        self.config = config or ShellConfig()
        self.sandbox_config = sandbox_config or SandboxConfig.fromEnv()
        self.registry = registry or TaskRegistry()
        self._lock = threading.RLock()
        self._notifications: dict[str, list[dict]] = {}

    @classmethod
    def fromEnv(cls) -> "ShellRuntime":
        return cls(ShellConfig.fromEnv(), sandbox_config=SandboxConfig.fromEnv())

    # ---------------------------------------------------------- 执行

    def run(
        self,
        command: str,
        cwd: str | os.PathLike,
        session_id: str,
        tool_use_id: str = "",
        *,
        timeout_ms: int | None = None,
        run_in_background: bool = False,
        sandbox: SandboxPolicy | None = None,
    ) -> RunOutcome:
        if not self.config.enabled:
            raise RuntimeError("shell runtime is disabled (BUG_REPAIR_AGENT_SHELL_ENABLED=0)")

        effective_timeout = self.config.clamp_timeout(timeout_ms)
        nonce = uuid.uuid4().hex[:10]
        spawned = shell_process.spawn(
            command,
            cwd,
            self.config,
            nonce,
            sandbox=sandbox,
            sandbox_config=self.sandbox_config,
            settings_dir=_home() / "sandbox",
            session_id=str(session_id),
        )

        task = ShellTask(
            session_id=str(session_id),
            command=str(command),
            cwd=str(cwd),
            tool_use_id=str(tool_use_id or ""),
            nonce=nonce,
            pid=spawned.proc.pid,
            backgrounded=bool(run_in_background),
            spawn=spawned,
            sandbox_applied=spawned.sandbox_applied,
            sandbox_reason=spawned.sandbox_reason,
        )
        raw = _RawSink(self._rawPath(task), min(self.config.output_file_cap, MAX_OUTPUT_FILE_BYTES))
        task.info = {"raw": raw}
        self.registry.add(task)

        task.readers = [
            self._startReader(spawned.proc.stdout, task.stdout, raw),
            self._startReader(spawned.proc.stderr, task.stderr, raw),
        ]
        task.watcher = threading.Thread(target=self._watch, args=(task,), name=f"shell-{task.task_id}", daemon=True)
        task.watcher.start()

        if run_in_background:
            return self._backgroundOutcome(task, note="started_in_background")

        started = time.monotonic()
        try:
            spawned.proc.wait(timeout=effective_timeout / 1000.0)
        except Exception:
            elapsed = int((time.monotonic() - started) * 1000)
            task.backgrounded = True
            task.timed_out_after_ms = effective_timeout
            return RunOutcome(
                task_id=task.task_id,
                backgrounded=True,
                exit_code=None,
                duration_ms=elapsed,
                text=(
                    f"Command still running after {effective_timeout} ms; moved to background.\n"
                    f"task_id: {task.task_id}\n"
                    f"Use TaskOutput(task_id='{task.task_id}') to read output, TaskStop to stop it."
                ),
                output_path=task.output_path,
                timed_out_after_ms=effective_timeout,
            )

        if task.watcher is not None:
            task.watcher.join(timeout=3.0)
        self._finalize(task)
        return RunOutcome(
            task_id=task.task_id,
            backgrounded=False,
            exit_code=task.exit_code,
            duration_ms=task.duration_ms,
            text=self._render(task),
            new_cwd=task.new_cwd,
            output_path=task.output_path,
            truncated=task.stdout.total_chars > self.config.output_max_chars,
            info=self._sandboxInfo(task),
        )

    def _backgroundOutcome(self, task: ShellTask, *, note: str) -> RunOutcome:
        return RunOutcome(
            task_id=task.task_id,
            backgrounded=True,
            exit_code=None,
            duration_ms=task.duration_ms,
            text=(
                f"Command running in background ({note}).\n"
                f"task_id: {task.task_id}\n"
                f"Use TaskOutput(task_id='{task.task_id}') to read output, TaskStop to stop it."
            ),
            output_path=None,
            info=self._sandboxInfo(task),
        )

    # ---------------------------------------------------------- 查询 / 控制

    def stop(self, task_id: str, session_id: str | None = None) -> dict:
        task = self.registry.get(str(task_id))
        if task is None:
            return {"ok": False, "error_code": "task_not_found", "task_id": task_id}
        if session_id is not None and task.session_id != str(session_id):
            return {"ok": False, "error_code": "task_not_owner", "task_id": task_id}
        if not task.running:
            return {"ok": True, "already_finished": True, "status": task.status, "task_id": task.task_id}

        task.stop_requested = True
        outcome = {"ok": True, "task_id": task.task_id}
        if task.spawn is not None:
            outcome.update(shell_process.killTree(task.spawn, self.config.kill_grace_ms))
        if task.watcher is not None:
            task.watcher.join(timeout=3.0)
        self._finalize(task)
        outcome.update({"status": task.status, "exit_code": task.exit_code})
        return outcome

    def output(self, task_id: str, offset: int = 1, limit: int = 200, session_id: str | None = None) -> dict:
        task = self.registry.get(str(task_id))
        if task is None:
            return {"ok": False, "error_code": "task_not_found", "task_id": task_id}
        if session_id is not None and task.session_id != str(session_id):
            return {"ok": False, "error_code": "task_not_owner", "task_id": task_id}

        lines: list[str] = []
        path = Path(task.output_path) if task.output_path else None
        if path is not None and path.exists():
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                lines = []
        if not lines:
            lines = (task.stdout.head_text + ("\n" + task.stdout.tail_text if task.stdout.tail_text else "")).splitlines()

        total = len(lines)
        offset = max(1, int(offset or 1))
        limit = max(1, min(int(limit or 200), 2_000))
        chunk = lines[offset - 1: offset - 1 + limit]
        return {
            "ok": True,
            "task_id": task.task_id,
            "status": task.status,
            "total_lines": total,
            "offset": offset,
            "limit": limit,
            "next_offset": offset + len(chunk) if offset - 1 + len(chunk) < total else None,
            "text": "\n".join(chunk),
        }

    def tasks(self, session_id: str) -> list[dict]:
        return [task.to_dict() for task in self.registry.list(str(session_id))]

    def notifications(self, session_id: str) -> list[dict]:
        with self._lock:
            items = self._notifications.pop(str(session_id), [])
        return items

    def sweep(self, session_id: str | None = None) -> dict:
        targets = self.registry.running(session_id)
        for task in targets:
            self.stop(task.task_id)
        return {"stopped": len(targets), "session_id": session_id}

    def capabilities(self) -> dict:
        caps = shell_process.capabilities(self.config, self.sandbox_config)
        caps.update(
            {
                "enabled": self.config.enabled,
                "defaultTimeoutMs": self.config.default_timeout_ms,
                "maxTimeoutMs": self.config.max_timeout_ms,
                "outputMaxChars": self.config.output_max_chars,
                "tasks": len(self.registry),
            }
        )
        return caps

    def resetForTests(self) -> None:
        for task in list(self.registry):
            try:
                if task.running and task.spawn is not None:
                    shell_process.killTree(task.spawn, 200)
            except Exception:
                pass
        self.registry.clear()
        with self._lock:
            self._notifications.clear()

    # ---------------------------------------------------------- 内部

    def _startReader(self, stream, buffer: OutputBuffer, sink: _RawSink) -> threading.Thread:
        def pump() -> None:
            try:
                while True:
                    chunk = stream.read(4096)
                    if not chunk:
                        break
                    text = decodeOutput(chunk)
                    buffer.feed(text)
                    sink.write(text)
            except Exception:
                pass

        thread = threading.Thread(target=pump, name="shell-reader", daemon=True)
        thread.start()
        return thread

    def _watch(self, task: ShellTask) -> None:
        try:
            task.spawn.proc.wait()
        except Exception:
            pass
        self._finalize(task)

    def _finalize(self, task: ShellTask) -> None:
        with task._finish_lock:
            if task._finished:
                return
            task._finished = True
        for reader in task.readers:
            try:
                reader.join(timeout=1.0)
            except Exception:
                pass
        proc = task.spawn.proc if task.spawn is not None else None
        task.exit_code = proc.poll() if proc is not None else None
        task.ended_at = time.time()

        prefix = shell_process.sentinelPrefix(task.nonce)
        cwd, _ = task.stdout.extractSentinel(prefix)
        task.new_cwd = cwd
        final_status = "killed" if task.stop_requested else ("completed" if task.exit_code == 0 else "failed")

        if task.sandbox_applied:
            stderr_text = task.stderr.head_text + "\n" + task.stderr.tail_text
            task.violations = parseViolations(stderr_text)
            if not task.violations:
                proxy_hit = detectProxyDenial(stderr_text + "\n" + task.stdout.tail_text)
                if proxy_hit:
                    task.violations = [proxy_hit]
            # srt 自己起不来时 bash 根本没跑，哨兵必然缺席
            if cwd is None and final_status != "killed":
                task.sandbox_start_failed = True
                final_status = "failed"
        self._cleanupSandbox(task)

        task.output_path = self._persist(task)

        if task.backgrounded:
            with self._lock:
                self._notifications.setdefault(task.session_id, []).append(
                    {
                        "task_id": task.task_id,
                        "command": task.command[:120],
                        "status": final_status,
                        "exit_code": task.exit_code,
                        "duration_ms": task.duration_ms,
                    }
                )

        # 最后才置位：读方看到 "已结束" 时，通知一定已经入队
        task.status = final_status

    def _render(self, task: ShellTask) -> str:
        note = None
        if task.exit_code not in (0, None):
            note = f"command exited with {task.exit_code}"
        extra = []
        if task.new_cwd and str(task.new_cwd) != str(task.cwd):
            extra.append(f"cwd: {task.new_cwd}")
        if task.violations:
            extra.append(formatViolations(task.violations))
        if (
            not task.sandbox_applied
            and task.sandbox_reason
            and self.sandbox_config.mode != "off"
        ):
            extra.append(f"[sandbox] not applied ({task.sandbox_reason}); this command ran unsandboxed")
        if task.sandbox_start_failed:
            extra.append(
                "[sandbox] the sandbox failed to start this command; see stderr above. "
                "Nothing was executed."
            )
        if task.output_path:
            extra.append(f"full_output: {task.output_path} (use TaskOutput to page)")
        return formatResult(
            task.stdout,
            task.stderr,
            exit_code=task.exit_code,
            duration_ms=task.duration_ms,
            max_chars=self.config.output_max_chars,
            head_ratio=self.config.output_head_ratio,
            note=note,
            extra=extra,
        )

    def _sandboxInfo(self, task: ShellTask) -> dict:
        if task.spawn is None:
            return {}
        return {
            "sandbox": {
                "applied": task.sandbox_applied,
                "mechanism": "srt-win" if os.name == "nt" else "srt",
                "mode": self.sandbox_config.mode,
                "reason": task.sandbox_reason,
                "violations": list(task.violations),
                "start_failed": task.sandbox_start_failed,
            }
        }

    def _cleanupSandbox(self, task: ShellTask) -> None:
        spawn = task.spawn
        if spawn is None:
            return
        removeSettings(getattr(spawn, "settings_path", None))
        removeCommandScript(getattr(spawn, "script_path", None))

    def _rawPath(self, task: ShellTask) -> Path:
        return Path(tempfile.gettempdir()) / f"bra-shell-{task.task_id}.raw"

    def _persist(self, task: ShellTask) -> str | None:
        info = getattr(task, "info", {}) or {}
        sink: _RawSink | None = info.get("raw")
        if sink is None:
            return None
        sink.close()
        try:
            text = sink.read_text()
            # 哨兵只用于回写 cwd，不能进模型可见的日志文件
            prefix = shell_process.sentinelPrefix(task.nonce)
            if prefix in text:
                text = "\n".join(
                    line for line in text.splitlines() if prefix not in line
                ) + ("\n" if text.endswith("\n") else "")
            text = _redact(text)
            target = _home() / "shell" / _safe(task.session_id) / f"{task.task_id}.log"
            target.parent.mkdir(parents=True, exist_ok=True)
            if len(text) > self.config.output_file_cap:
                text = text[: self.config.output_file_cap] + "\n[output file truncated at cap]\n"
            target.write_text(text, encoding="utf-8")
            return str(target)
        except Exception:
            return None
        finally:
            sink.discard()


def _redact(text: str) -> str:
    """落盘前整段脱敏：`.env` 值泄露的第二道防线。"""
    try:
        from agent_logging.redact import redact

        return redact(text)
    except Exception:
        return text
