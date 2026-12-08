"""输出管线：缓冲、解码、ANSI 清理、head+tail 截断。

内存里只保留 head 与 tail（中间部分丢弃），完整内容由 manager 流式写进临时文件，
结束前统一过 `redact()` 再落盘——这是密钥外泄的第二道防线。
"""
from __future__ import annotations

import locale
import re
from collections import deque

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

TRUNCATE_HINT = "[{removed} chars truncated; call TaskOutput(task_id, offset, limit) to page through the full output]"


def stripAnsi(text: str) -> str:
    return ANSI_RE.sub("", str(text or ""))


def _isWideCodec(encoding: str) -> bool:
    """能否编码非 ASCII 字符；单字节西文编码（cp1252/latin-1）返回 False。

    这类编码能一对一吃下任意字节而不报错，会把 GBK 内容解成 `ÖÐÎÄ` 却不抛异常，
    所以不能放进候选链——否则永远走不到真正的 GBK 兜底。
    """
    try:
        "中".encode(encoding)
        return True
    except (UnicodeEncodeError, LookupError):
        return False


def decodeOutput(raw: bytes) -> str:
    """BOM → UTF-8 严格 → 多字节首选编码 → GBK 兜底 → 带替换解码。

    GBK 兜底与平台无关：git 等工具的中文输出在任何系统上都可能是 GBK。
    """
    if not raw:
        return ""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace")
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")

    candidates = ["utf-8"]
    preferred = locale.getpreferredencoding(False) or ""
    if preferred and _isWideCodec(preferred):
        candidates.append(preferred)
    candidates.append("gbk")
    for encoding in candidates:
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def clean(text: str) -> str:
    normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    return _CTRL_RE.sub("", stripAnsi(normalized))


class OutputBuffer:
    """线程安全的 head + tail 缓冲。feed() 只追加，extractSentinel() 只尾部摘除。"""

    def __init__(self, head_chars: int = 65_536, tail_chars: int = 65_536) -> None:
        self.head_chars = max(0, int(head_chars))
        self.tail_chars = max(0, int(tail_chars))
        self._head: list[str] = []
        self._head_len = 0
        self._tail: deque[str] = deque()
        self._tail_len = 0
        self.total_chars = 0

    def feed(self, text: str) -> None:
        chunk = clean(text)
        if not chunk:
            return
        self.total_chars += len(chunk)
        if self._head_len < self.head_chars:
            room = self.head_chars - self._head_len
            self._head.append(chunk[:room])
            self._head_len += min(room, len(chunk))
            rest = chunk[room:]
        else:
            rest = chunk
        if not rest or self.tail_chars == 0:
            return
        self._tail.append(rest)
        self._tail_len += len(rest)
        while self._tail_len > self.tail_chars and self._tail:
            overflow = self._tail_len - self.tail_chars
            first = self._tail[0]
            if len(first) <= overflow:
                self._tail.popleft()
                self._tail_len -= len(first)
            else:
                self._tail[0] = first[overflow:]
                self._tail_len -= overflow

    @property
    def head_text(self) -> str:
        return "".join(self._head)

    @property
    def tail_text(self) -> str:
        return "".join(self._tail)

    def extractSentinel(self, prefix: str) -> tuple[str | None, str | None]:
        """从尾部摘掉哨兵行，返回 (cwd, 剩余文本)；没有哨兵返回 (None, None)。"""
        for attr in ("_tail", "_head"):
            chunks = list(getattr(self, attr))
            if not chunks:
                continue
            text = "".join(chunks)
            index = text.rfind(prefix)
            if index < 0:
                continue
            end = text.find("\n", index)
            line = text[index:] if end < 0 else text[index:end]
            value = line[len(prefix):].strip()
            remaining = (text[:index] + ("" if end < 0 else text[end + 1:])).rstrip("\n")
            removed = len(text) - len(remaining)
            self.total_chars = max(0, self.total_chars - removed)
            if attr == "_tail":
                self._tail.clear()
                self._tail.append(remaining)
                self._tail_len = len(remaining)
            else:
                self._head = [remaining]
                self._head_len = len(remaining)
            return value or None, remaining
        return None, None

    def render(self, max_chars: int, head_ratio: float, label: str = "") -> str:
        head = self.head_text
        tail = self.tail_text
        body = head if not tail else f"{head}\n…\n{tail}"
        if self.total_chars <= max_chars or max_chars <= 0:
            return body
        head_budget = int(max_chars * head_ratio)
        tail_budget = max(0, max_chars - head_budget)
        removed = max(0, self.total_chars - head_budget - tail_budget)
        parts = [head[:head_budget], TRUNCATE_HINT.format(removed=removed)]
        if tail_budget:
            parts.append(tail[-tail_budget:])
        return "\n".join(parts)


def formatResult(
    stdout: OutputBuffer,
    stderr: OutputBuffer,
    *,
    exit_code: int | None,
    duration_ms: int,
    max_chars: int,
    head_ratio: float,
    note: str | None = None,
    extra: list[str] | None = None,
) -> str:
    """模型可见文本：退出码与耗时在前，stdout 在前、stderr 在后。"""
    head = f"Exit code: {exit_code if exit_code is not None else 'running'} · {duration_ms} ms"
    if note:
        head += f" · {note}"
    parts = [head]
    out_text = stdout.render(max_chars, head_ratio)
    err_text = stderr.render(max(2_000, max_chars // 3), 0.5)
    if out_text.strip():
        parts.append(out_text.rstrip())
    if err_text.strip():
        parts.append("[stderr]\n" + err_text.rstrip())
    for line in extra or []:
        parts.append(line)
    if len(parts) == 1:
        parts.append("(no output)")
    return "\n".join(parts)
