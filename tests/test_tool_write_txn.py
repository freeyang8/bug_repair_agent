"""Write/Edit 共用写事务：原子写、编码换行、patch、staged、锁、历史。"""
import os
import threading

import pytest

from tool_runtime import (
    set_lsp_notifier,
    staging_area,
    write_transaction,
)
from tool_runtime.errors import BinaryFileError, ExecutionError
from tool_runtime.filestate import file_history, read_file_state


class RecordingLsp:
    def __init__(self):
        self.changes = []
        self.saves = []

    def change_file(self, path):
        self.changes.append(path)

    def save_file(self, path):
        self.saves.append(path)


def test_create_file(tmp_path):
    target = tmp_path / "new" / "a.txt"
    outcome = write_transaction(target, build_new_text=lambda old, existed: "hello\n")
    assert outcome.type == "create"
    assert outcome.original_file is None
    assert target.read_text(encoding="utf-8") == "hello\n"
    assert outcome.bytes_written == 6


def test_update_keeps_original_and_patch(tmp_path):
    target = tmp_path / "a.txt"
    target.write_bytes(b"alpha\nbeta\n")  # 用字节写，避免 Windows 把 \n 转成 \r\n
    outcome = write_transaction(target, build_new_text=lambda old, existed: old.replace("beta", "gamma"))
    assert outcome.type == "update"
    assert outcome.original_file == "alpha\nbeta\n"
    assert target.read_text(encoding="utf-8") == "alpha\ngamma\n"
    assert outcome.structured_patch
    hunk = outcome.structured_patch[0]
    assert {"oldStart", "oldLines", "newStart", "newLines", "lines"} <= set(hunk)
    assert any(line.startswith("+gamma") for line in hunk["lines"])


def test_preserves_bom_and_crlf(tmp_path):
    target = tmp_path / "a.txt"
    target.write_bytes(b"\xef\xbb\xbfone\r\ntwo\r\n")
    write_transaction(target, build_new_text=lambda old, existed: old + "three\n")
    raw = target.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    assert b"three\r\n" in raw
    assert b"three\n" not in raw.replace(b"three\r\n", b"")


def test_saves_text_as_sent_uses_lf(tmp_path):
    target = tmp_path / "a.txt"
    target.write_bytes(b"one\r\n")
    write_transaction(
        target,
        build_new_text=lambda old, existed: "x\ny\n",
        saves_text_as_sent=True,
    )
    assert target.read_bytes() == b"x\ny\n"


def test_staged_does_not_write(tmp_path):
    target = tmp_path / "a.txt"
    outcome = write_transaction(
        target, build_new_text=lambda old, existed: "proposed", staged=True, tool_name="Write"
    )
    assert outcome.staged is True
    assert not target.exists()
    assert staging_area.get(target).content == "proposed"


def test_creates_folders_false_rejects_missing_file(tmp_path):
    with pytest.raises(ExecutionError):
        write_transaction(
            tmp_path / "missing.txt",
            build_new_text=lambda old, existed: "x",
            creates_folders=False,
        )


def test_binary_file_rejected(tmp_path):
    target = tmp_path / "bin.dat"
    target.write_bytes(b"\x00\x01\x02")
    with pytest.raises(BinaryFileError):
        write_transaction(target, build_new_text=lambda old, existed: "x")


def test_check_existing_failure_leaves_file_untouched(tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("original", encoding="utf-8")

    def check(old, existed, mtime):
        raise RuntimeError("blocked")

    with pytest.raises(RuntimeError):
        write_transaction(target, build_new_text=lambda old, existed: "changed", check_existing=check)
    assert target.read_text(encoding="utf-8") == "original"
    leftovers = [item.name for item in tmp_path.iterdir() if item.name != "a.txt"]
    assert leftovers == []


def test_write_updates_read_state(tmp_path):
    target = tmp_path / "a.txt"
    write_transaction(target, build_new_text=lambda old, existed: "fresh")
    record = read_file_state.get(target)
    assert record is not None
    assert record.content == "fresh"
    assert read_file_state.is_fresh(target) is True


def test_history_snapshot_before_write(tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("v1", encoding="utf-8")
    write_transaction(target, build_new_text=lambda old, existed: "v2")
    snapshot = file_history.last(target)
    assert snapshot is not None
    assert snapshot.content == "v1"


def test_lsp_notifier_called(tmp_path):
    target = tmp_path / "a.txt"
    notifier = RecordingLsp()
    set_lsp_notifier(notifier)
    try:
        write_transaction(target, build_new_text=lambda old, existed: "x")
        assert notifier.changes == [str(target)]
        assert notifier.saves == [str(target)]
    finally:
        set_lsp_notifier(None)


def test_concurrent_writes_are_serialized(tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("0", encoding="utf-8")
    errors: list[BaseException] = []

    def bump(old, existed):
        return str(int(old or "0") + 1)

    def worker():
        try:
            write_transaction(target, build_new_text=bump)
        except BaseException as exc:  # noqa: BLE001 - 线程里的异常要带回主线程才看得见
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == [], errors
    assert target.read_text(encoding="utf-8") == "8"


def test_no_temp_files_left(tmp_path):
    target = tmp_path / "a.txt"
    write_transaction(target, build_new_text=lambda old, existed: "x" * 1000)
    names = sorted(item.name for item in tmp_path.iterdir())
    assert names == ["a.txt"]
