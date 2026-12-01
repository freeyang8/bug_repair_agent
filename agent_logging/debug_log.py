"""Debug Log 层：本地调试日志，默认关闭，批量异步写入 + 背压 + 轮转 + 退出刷盘。

核心约束（见执行计划任务 5）：
  - 只有 isAnt() 或 isDebugMode() 才真正写：普通用户不产生任何文件、线程、目录
  - 一行一条：ISO 时间戳 + [LEVEL] + 消息（含换行的消息要归一化）
  - 批量异步（flushIntervalMs=1000 / maxBufferSize=100），队列积压要背压并让丢弃可见
  - 单文件 10 MiB 轮转 .txt -> .1.txt；维护 latest（符号链接，不支持时降级为指针文件）
  - 退出 drainSync 刷盘；sync_exit_drain=False 时丢弃并写警告
"""
import json
import os
import re
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Protocol

from . import config, context, redact

FLUSH_INTERVAL_MS = 1000
MAX_BUFFER_SIZE = 100
MAX_FILE_BYTES = 10 * 1024 * 1024
BACKLOG_BYTES_LIMIT = 1024 * 1024
LAG_LIMIT_MS = 10_000
MAX_MESSAGE_CHARS = 8000

LINE_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}\+00:00 "
    r"\[(VERBOSE|DEBUG|INFO|WARN|ERROR)\] .+$"
)

_LEVEL_LABEL = {
    "verbose": "VERBOSE",
    "debug": "DEBUG",
    "info": "INFO",
    "warn": "WARN",
    "error": "ERROR",
}
_SAFE_TOKEN = re.compile(r"[A-Za-z0-9_.:+-]*")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")

_STATS = {
    "produced": 0,
    "written": 0,
    "dropped_backpressure": 0,
    "dropped_backpressure_total": 0,
    "dropped_level": 0,
    "dropped_filtered": 0,
    "dropped_after_drain": 0,
    "rotations": 0,
    "flushes": 0,
    "latest_is_symlink": 0,
    "latest_fallback": 0,
    "internal_failures": 0,
}
_STATS_LOCK = threading.Lock()
_warned: set[str] = set()

_WRITER: "DebugLogWriter | None" = None
_WRITER_LOCK = threading.Lock()
_SYNC_EXIT_DRAIN = True


def _bump(key: str, count: int = 1) -> None:
    if count <= 0:
        return
    with _STATS_LOCK:
        _STATS[key] = _STATS.get(key, 0) + count


def _stderr_once(tag: str, message: str) -> None:
    with _STATS_LOCK:
        if tag in _warned:
            return
        _warned.add(tag)
    try:
        print(f"[agentlog] {message}", file=sys.stderr)
    except Exception:
        pass


# ---------------------------------------------------------------- 格式化

def _normalize(message) -> str:
    if isinstance(message, str):
        text = message
    elif isinstance(message, (dict, list, tuple)):
        try:
            text = json.dumps(message, ensure_ascii=False, default=str)
        except Exception:
            text = str(message)
    else:
        text = str(message)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\n", "\\n").replace("\t", "\\t")
    return _CONTROL.sub("", text)


def formatLine(record: dict) -> str:
    timestamp = record.get("ts") or config.nowIso()
    level = _LEVEL_LABEL.get(str(record.get("level") or "debug").strip().lower(), "DEBUG")
    parts = [f"{timestamp} [{level}] {record.get('message', '')}"]
    for key, value in (record.get("fields") or {}).items():
        if value is None:
            continue
        text = str(value)
        if _SAFE_TOKEN.fullmatch(text):
            parts.append(f" {key}={text}")
        else:
            parts.append(f" {key}={json.dumps(text, ensure_ascii=False)}")
    return "".join(parts)


# ---------------------------------------------------------------- 后端

class DebugLogBackend(Protocol):
    path: Path

    def write(self, records: list[dict]) -> None: ...

    def rotate(self) -> None: ...

    def close(self) -> None: ...

    def size_bytes(self) -> int: ...

    @property
    def current_name(self) -> str: ...


class FileDebugLogBackend:
    """文本行后端：append 模式常开句柄，轮转时 x.txt -> x.1.txt。"""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = None

    def _open(self):
        if self._handle is None:
            self._handle = open(self.path, "a", encoding="utf-8", newline="\n")
        return self._handle

    def write(self, records: list[dict]) -> None:
        if not records:
            return
        handle = self._open()
        handle.write("".join(formatLine(record) + "\n" for record in records))
        handle.flush()

    def rotate(self) -> None:
        rotated = self.path.with_name(f"{self.path.stem}.1{self.path.suffix}")
        self.close()
        try:
            os.replace(self.path, rotated)
        except FileNotFoundError:
            pass

    def size_bytes(self) -> int:
        try:
            return self.path.stat().st_size
        except OSError:
            return 0

    def close(self) -> None:
        handle, self._handle = self._handle, None
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass

    @property
    def current_name(self) -> str:
        return self.path.name


class StorageV5DebugLogBackend:
    """storageV5 后端：结构 {namespace: "log", sessionId, channel: "debug"}。"""

    def __init__(self, directory, session_id: str):
        self.path = Path(directory) / f"{session_id}.debug.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.session_id = str(session_id)
        self._handle = None

    def _open(self):
        if self._handle is None:
            self._handle = open(self.path, "a", encoding="utf-8", newline="\n")
        return self._handle

    def write(self, records: list[dict]) -> None:
        if not records:
            return
        handle = self._open()
        for record in records:
            envelope = {
                "namespace": "log",
                "sessionId": self.session_id,
                "channel": "debug",
                "ts": record.get("ts"),
                "level": record.get("level"),
                "message": record.get("message"),
                "fields": record.get("fields") or {},
            }
            handle.write(json.dumps(envelope, ensure_ascii=False, separators=(",", ":")) + "\n")
        handle.flush()

    def rotate(self) -> None:
        rotated = self.path.with_name(f"{self.path.stem}.1{self.path.suffix}")
        self.close()
        try:
            os.replace(self.path, rotated)
        except FileNotFoundError:
            pass

    def size_bytes(self) -> int:
        try:
            return self.path.stat().st_size
        except OSError:
            return 0

    def close(self) -> None:
        handle, self._handle = self._handle, None
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass

    @property
    def current_name(self) -> str:
        return self.path.name


# ---------------------------------------------------------------- Writer

class DebugLogWriter:
    """批量异步写日志。队列用 deque + Condition，因为要读队头年龄做背压。"""

    def __init__(
        self,
        *,
        flush_interval_ms: int = FLUSH_INTERVAL_MS,
        max_buffer_size: int = MAX_BUFFER_SIZE,
        max_file_bytes: int = MAX_FILE_BYTES,
        backlog_bytes_limit: int = BACKLOG_BYTES_LIMIT,
        lag_limit_ms: int = LAG_LIMIT_MS,
        sync_exit_drain: bool = True,
        to_stderr: bool = False,
        backend: DebugLogBackend | None = None,
    ):
        self.flush_interval_ms = int(flush_interval_ms)
        self.max_buffer_size = max(1, int(max_buffer_size))
        self.max_file_bytes = int(max_file_bytes)
        self.backlog_bytes_limit = int(backlog_bytes_limit)
        self.lag_limit_ms = int(lag_limit_ms)
        self.sync_exit_drain = bool(sync_exit_drain)
        self.to_stderr = bool(to_stderr)
        self.backend = backend
        self._cond = threading.Condition()
        self._write_lock = threading.RLock()
        self._buffer: deque = deque()
        self._pending_bytes = 0
        self._stop = False
        self._closed = False
        self._drain_result: dict | None = None
        self._latest_name: str | None = None
        self._thread = threading.Thread(target=self._run, name="debug-log-writer", daemon=True)
        self._thread.start()

    # -- 入队 ---------------------------------------------------------
    def enqueue(self, record: dict) -> bool:
        with self._cond:
            if self._closed:
                _bump("dropped_after_drain")
                return False
            line = formatLine(record)
            size = len(line.encode("utf-8")) + 1
            now = time.monotonic()
            head_age_ms = (now - self._buffer[0][3]) * 1000.0 if self._buffer else 0.0
            if self._pending_bytes > self.backlog_bytes_limit or head_age_ms > self.lag_limit_ms:
                _bump("dropped_backpressure")
                _bump("dropped_backpressure_total")
                return False
            self._buffer.append((record, line, size, now))
            self._pending_bytes += size
            self._cond.notify_all()
            return True

    # -- 后台线程 -----------------------------------------------------
    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._buffer and not self._stop:
                    self._cond.wait(timeout=0.2)
                if not self._buffer:
                    if self._stop:
                        break
                    continue
                deadline = time.monotonic() + self.flush_interval_ms / 1000.0
                while not self._stop and len(self._buffer) < self.max_buffer_size:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._cond.wait(timeout=remaining)
                batch = []
                while self._buffer and len(batch) < self.max_buffer_size:
                    record, _line, size, _ts = self._buffer.popleft()
                    self._pending_bytes -= size
                    batch.append(record)
            try:
                self._write_batch(batch)
                _bump("written", len(batch))
                _bump("flushes")
            except Exception as exc:
                _bump("internal_failures")
                _stderr_once("write", f"debug log write failed: {exc}")
                if config.isHardFail():
                    raise
            self._maybe_backpressure_marker()

    def _write_batch(self, records: list[dict]) -> None:
        if not records:
            return
        with self._write_lock:
            if self.backend.size_bytes() >= self.max_file_bytes:
                old_name = self.backend.current_name
                self.backend.rotate()
                _bump("rotations")
                new_name = self.backend.current_name
                records = [
                    {
                        "ts": config.nowIso(),
                        "level": "info",
                        "message": f"rotated debug log: {old_name} -> {new_name}",
                        "fields": {"rotations": _STATS["rotations"]},
                    }
                ] + list(records)
            self.backend.write(records)
            if self.to_stderr:
                for record in records:
                    print(formatLine(record), file=sys.stderr)
                sys.stderr.flush()
            self._update_latest()

    def _write_direct(self, records: list[dict]) -> None:
        with self._write_lock:
            try:
                self.backend.write(records)
                self._update_latest()
            except Exception as exc:
                _bump("internal_failures")
                _stderr_once("direct", f"debug log write failed: {exc}")

    def _maybe_backpressure_marker(self) -> None:
        with self._cond:
            if self._pending_bytes > self.backlog_bytes_limit:
                return
            with _STATS_LOCK:
                dropped = _STATS["dropped_backpressure"]
                if dropped <= 0:
                    return
                _STATS["dropped_backpressure"] = 0
        self._write_direct(
            [
                {
                    "ts": config.nowIso(),
                    "level": "warn",
                    "message": f"debug messages not logged: {dropped}",
                    "fields": {},
                }
            ]
        )

    def _update_latest(self) -> None:
        path = getattr(self.backend, "path", None)
        if path is None:
            return
        name = Path(path).name
        if self._latest_name == name:
            return
        latest = config.debugLogsDir() / "latest"
        try:
            latest.parent.mkdir(parents=True, exist_ok=True)
            if latest.is_symlink() or latest.exists():
                latest.unlink()
            os.symlink(str(Path(path).resolve()), str(latest))
            _bump("latest_is_symlink")
        except OSError:
            try:
                latest.write_text(name, encoding="utf-8")
                _bump("latest_fallback")
                _stderr_once("latest", f"symlink not permitted, wrote pointer file: {latest}")
            except OSError as exc:
                _bump("internal_failures")
                _stderr_once("latest", f"failed to update latest: {exc}")
                return
        self._latest_name = name

    # -- 收尾 ---------------------------------------------------------
    def drain(self, timeout_ms: int = 5000) -> dict:
        with self._cond:
            if self._drain_result is not None:
                return dict(self._drain_result)
            discarded = 0
            if not self.sync_exit_drain:
                discarded = len(self._buffer)
                self._buffer.clear()
                self._pending_bytes = 0
            self._stop = True
            self._cond.notify_all()
        if discarded:
            _bump("dropped_after_drain", discarded)
        self._thread.join(timeout=timeout_ms / 1000.0)
        alive = self._thread.is_alive()
        forced = False
        if self.sync_exit_drain:
            if alive:
                forced = True
                with self._cond:
                    rest = [item[0] for item in self._buffer]
                    self._buffer.clear()
                    self._pending_bytes = 0
                if rest:
                    try:
                        self._write_batch(rest)
                        _bump("written", len(rest))
                    except Exception:
                        _bump("internal_failures")
        elif discarded:
            self._write_direct(
                [
                    {
                        "ts": config.nowIso(),
                        "level": "warn",
                        "message": f"debug messages discarded on exit: {discarded}",
                        "fields": {},
                    }
                ]
            )
        self._maybe_backpressure_marker()
        with self._cond:
            self._closed = True
        try:
            self.backend.close()
        except Exception:
            _bump("internal_failures")
        stats = getDebugLogStats()
        self._drain_result = {
            "written": stats["written"],
            "dropped_backpressure": stats["dropped_backpressure"],
            "dropped_after_drain": stats["dropped_after_drain"],
            "rotations": stats["rotations"],
            "forced": forced,
        }
        return dict(self._drain_result)


# ---------------------------------------------------------------- 对外入口

def shouldLog(level="debug") -> bool:
    return config.shouldLog(level)


def getDebugLogWriter() -> "DebugLogWriter | None":
    global _WRITER
    if not config.isDebugMode():
        return None
    with _WRITER_LOCK:
        if _WRITER is None:
            _WRITER = _createWriter()
        return _WRITER


def _createWriter() -> DebugLogWriter:
    if config.debugBackendName() == "storageV5":
        backend: DebugLogBackend = StorageV5DebugLogBackend(config.debugLogsDir(), config.getProcessRunId())
    else:
        override = config.debugFileOverride()
        path = override if override is not None else config.debugLogsDir() / f"{config.getProcessRunId()}.txt"
        backend = FileDebugLogBackend(path)
    return DebugLogWriter(
        to_stderr=config.debugToStderr(),
        sync_exit_drain=_SYNC_EXIT_DRAIN,
        backend=backend,
    )


def logForDebugging(msg, options: dict | None = None, **fields) -> bool:
    opts = options or {}
    level = str(opts.get("level") or "debug").strip().lower()
    category = opts.get("category")
    try:
        if not config.shouldLog(level):
            if config.isDebugMode():
                _bump("dropped_level")
            return False
        _bump("produced")
        wanted = config.debugFilter()
        if wanted and (not category or wanted.lower() not in str(category).lower()):
            _bump("dropped_filtered")
            return False
        text = redact.redact(_normalize(msg))
        extra: dict = {}
        if len(text) > MAX_MESSAGE_CHARS:
            text = text[:MAX_MESSAGE_CHARS] + "...[truncated]"
            extra["truncated"] = 1
        merged = context.contextFields(context.currentContext(), **fields)
        if category:
            merged["category"] = category
        merged.update(extra)
        writer = getDebugLogWriter()
        if writer is None:
            return False
        record = {
            "ts": config.nowIso(),
            "level": level,
            "category": category,
            "message": text,
            "fields": merged,
        }
        return writer.enqueue(record)
    except Exception as exc:
        _bump("internal_failures")
        _stderr_once("log", f"logForDebugging failed: {exc}")
        if config.isHardFail():
            raise
        return False


def drainSync(timeout_ms: int = 5000) -> dict:
    writer = _WRITER
    if writer is None:
        return {"written": 0, "dropped_backpressure": 0, "dropped_after_drain": 0, "rotations": 0, "forced": False}
    return writer.drain(timeout_ms=timeout_ms)


def setSyncExitDrain(enabled: bool) -> None:
    global _SYNC_EXIT_DRAIN
    _SYNC_EXIT_DRAIN = bool(enabled)
    if _WRITER is not None:
        _WRITER.sync_exit_drain = bool(enabled)


def getDebugLogStats() -> dict:
    with _STATS_LOCK:
        return dict(_STATS)


# ---------------------------------------------------------------- 测试辅助

def _setWriterForTests(writer: "DebugLogWriter | None") -> None:
    global _WRITER
    old = _WRITER
    _WRITER = writer
    if old is not None and old is not writer:
        try:
            old.drain(timeout_ms=1000)
        except Exception:
            pass


def _resetDebugLogForTests() -> None:
    global _WRITER, _SYNC_EXIT_DRAIN
    writer, _WRITER = _WRITER, None
    _SYNC_EXIT_DRAIN = True
    if writer is not None:
        try:
            writer.drain(timeout_ms=1000)
        except Exception:
            pass
    with _STATS_LOCK:
        for key in _STATS:
            _STATS[key] = 0
        _warned.clear()
