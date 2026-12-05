"""Write / Edit 共用的文件写事务。

顺序：路径锁 → 写前快照 → 读取现有内容（编码/换行）→ checkExisting →
buildNewText → 写前复查 → 原子写 → 更新 readFileState → LSP 通知 → diff。
"""
from __future__ import annotations

import difflib
import os
import stat as stat_module
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol

from .errors import BinaryFileError, ExecutionError
from .filestate import FileHistory, file_history, file_locks, read_file_state
from .paths import canonical_path

_BOM_UTF8 = b"\xef\xbb\xbf"
_BOM_UTF16_LE = b"\xff\xfe"
_BOM_UTF16_BE = b"\xfe\xff"


class LspNotifier(Protocol):
    def change_file(self, path) -> None: ...

    def save_file(self, path) -> None: ...


class NullLspNotifier:
    def change_file(self, path) -> None:
        return None

    def save_file(self, path) -> None:
        return None


lsp_notifier: LspNotifier = NullLspNotifier()


def set_lsp_notifier(notifier: LspNotifier | None) -> None:
    global lsp_notifier
    lsp_notifier = notifier or NullLspNotifier()


# ---------------------------------------------------------------- 编码 / 换行


def detect_encoding(raw: bytes) -> str:
    if raw.startswith(_BOM_UTF8):
        return "utf-8-sig"
    if raw.startswith(_BOM_UTF16_LE) or raw.startswith(_BOM_UTF16_BE):
        return "utf-16"
    return "utf-8"


def decode_bytes(raw: bytes) -> tuple[str, str]:
    """返回 (text, encoding)。真正的二进制文件抛 BinaryFileError。"""
    encoding = detect_encoding(raw)
    if encoding == "utf-16":
        try:
            return raw.decode("utf-16"), encoding
        except UnicodeDecodeError as exc:
            raise BinaryFileError(f"Cannot decode file as UTF-16: {exc}") from exc

    if b"\x00" in raw[:65536]:
        raise BinaryFileError("File appears to be binary (contains NUL bytes).")

    try:
        return raw.decode(encoding), encoding
    except UnicodeDecodeError:
        pass

    # 非 UTF-8 的文本（例如 GBK）尝试一次自动检测；识别不出就当二进制
    try:
        from charset_normalizer import from_bytes

        best = from_bytes(raw).best()
        if best is not None and best.encoding and best.encoding.lower() not in ("utf-8", "ascii"):
            return str(best), best.encoding
    except Exception:
        pass
    raise BinaryFileError("File is not valid UTF-8 text and cannot be decoded safely.")


def detect_line_ending(text: str) -> str:
    if "\r\n" in text:
        return "\r\n"
    return "\n"


def normalize_to_eol(text: str, eol: str) -> str:
    if not eol or eol == "\n":
        return text.replace("\r\n", "\n").replace("\r", "\n")
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return normalized.replace("\n", eol)


# ---------------------------------------------------------------- diff


def make_structured_patch(old_text: str, new_text: str, path: str) -> list[dict]:
    old_lines = old_text.splitlines(keepends=True)
    new_lines = new_text.splitlines(keepends=True)
    diff = list(
        difflib.unified_diff(old_lines, new_lines, fromfile=str(path), tofile=str(path), n=3)
    )
    hunks: list[dict] = []
    current: dict | None = None
    for line in diff:
        if line.startswith("@@"):
            if current:
                hunks.append(current)
            header = line.strip().strip("@").strip()
            old_part, _, new_part = header.partition(" ")
            current = {
                "oldStart": _parse_hunk_range(old_part),
                "oldLines": _parse_hunk_count(old_part),
                "newStart": _parse_hunk_range(new_part),
                "newLines": _parse_hunk_count(new_part),
                "lines": [],
            }
        elif current is not None and line[:1] in (" ", "+", "-"):
            current["lines"].append(line.rstrip("\n"))
    if current:
        hunks.append(current)
    return hunks


def _parse_hunk_range(value: str) -> int:
    text = value.lstrip("-").split(",")[0]
    try:
        return int(text)
    except ValueError:
        return 0


def _parse_hunk_count(value: str) -> int:
    parts = value.lstrip("+").split(",")
    if len(parts) == 1:
        return 1
    try:
        return int(parts[1])
    except ValueError:
        return 0


# ---------------------------------------------------------------- 原子写


def _sandbox_check(path) -> None:
    """系统级沙箱兜底：当前平台未接入时适配器是 no-op，拒绝时抛 sandbox_violation。"""
    try:
        from workspace import checkSandbox
    except ImportError:
        return
    checkSandbox(path, "write")


def atomic_write(path: Path, data: bytes, *, mode: int | None = None) -> None:
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(dir=str(directory), prefix=".~write-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            try:
                os.chmod(temp_path, mode)
            except OSError:
                pass
        os.replace(temp_path, path)
    except Exception as exc:  # noqa: BLE001
        try:
            if os.path.exists(temp_path):
                os.unlink(temp_path)
        except OSError:
            pass
        raise ExecutionError(f"Failed to write {path}: {exc}") from exc


# ---------------------------------------------------------------- staged


@dataclass
class StagedWrite:
    path: str
    content: str
    tool: str
    created_at: float = field(default_factory=time.time)


class StagingArea:
    """staged 的提案内容：不落盘，等待审核。"""

    def __init__(self) -> None:
        self._items: dict[str, StagedWrite] = {}

    def put(self, path, content: str, tool: str) -> StagedWrite:
        item = StagedWrite(str(path), content, tool)
        self._items[str(path)] = item
        return item

    def get(self, path) -> StagedWrite | None:
        return self._items.get(str(path))

    def pop(self, path) -> StagedWrite | None:
        return self._items.pop(str(path), None)

    def clear(self) -> None:
        self._items.clear()

    def __len__(self) -> int:
        return len(self._items)


staging_area = StagingArea()


# ---------------------------------------------------------------- 事务


@dataclass
class WriteOutcome:
    type: str
    file_path: Path
    content: str
    original_file: str | None
    structured_patch: list[dict]
    encoding: str
    line_ending: str
    bytes_written: int = 0
    staged: bool = False
    user_modified: bool = False


def write_transaction(
    path,
    *,
    build_new_text: Callable[[str, bool], str],
    creates_folders: bool = True,
    check_existing: Callable[[str, bool, float | None], None] | None = None,
    staged: bool = False,
    history: FileHistory | None = None,
    lsp: LspNotifier | None = None,
    saves_text_as_sent: bool = False,
    tool_name: str = "Write",
    user_modified: bool = False,
    pre_write_check: Callable[[Path], None] | None = None,
) -> WriteOutcome:
    target = Path(path)
    history = history or file_history
    notifier = lsp or lsp_notifier

    with file_locks.lock(target):
        existed = target.exists()
        mode: int | None = None
        mtime: float | None = None

        if existed:
            stat_result = target.stat()
            if stat_module.S_ISDIR(stat_result.st_mode):
                raise ExecutionError(f"Cannot write to a directory: {target}")
            if not stat_module.S_ISREG(stat_result.st_mode):
                raise ExecutionError(f"Refusing to write to a non-regular file: {target}")
            mode = stat_module.S_IMODE(stat_result.st_mode)
            mtime = stat_result.st_mtime
            raw = target.read_bytes()
            old_text, encoding = decode_bytes(raw)
        else:
            if not creates_folders:
                raise ExecutionError(f"File does not exist: {target}")
            old_text, encoding = "", "utf-8"

        history.snapshot(target)

        if check_existing is not None:
            check_existing(old_text, existed, mtime)

        new_text = build_new_text(old_text, existed)
        if not isinstance(new_text, str):
            raise ExecutionError("buildNewText must return a string")

        eol = detect_line_ending(old_text) if existed else "\n"
        final_text = new_text if saves_text_as_sent else normalize_to_eol(new_text, eol)

        patch = make_structured_patch(old_text, final_text, str(target))

        if staged:
            staging_area.put(target, final_text, tool_name)
            return WriteOutcome(
                type="update" if existed else "create",
                file_path=target,
                content=final_text,
                original_file=old_text if existed else None,
                structured_patch=patch,
                encoding=encoding,
                line_ending=eol,
                staged=True,
                user_modified=user_modified,
            )

        data = final_text.encode(encoding)
        # 落盘前的最后一道门：路径身份可能在上面的校验之后被替换（符号链接/目录交换）
        if pre_write_check is not None:
            pre_write_check(target)
        _sandbox_check(target)
        from .quota import checkWriteBudget

        checkWriteBudget(target, len(data))
        atomic_write(target, data, mode=mode)

        # 写后状态：保证紧接着的 Edit 不会被误判为过期
        read_file_state.record(target, final_text, size=len(data))
        try:
            notifier.change_file(str(target))
            notifier.save_file(str(target))
        except Exception:
            pass

        return WriteOutcome(
            type="update" if existed else "create",
            file_path=target,
            content=final_text,
            original_file=old_text if existed else None,
            structured_patch=patch,
            encoding=encoding,
            line_ending=eol,
            bytes_written=len(data),
            user_modified=user_modified,
        )


def read_text_file(path) -> tuple[str, str, str]:
    """读取文本文件：返回 (text, encoding, eol)。供 Read/Edit 预检复用。"""
    raw = Path(path).read_bytes()
    text, encoding = decode_bytes(raw)
    return text, encoding, detect_line_ending(text)
