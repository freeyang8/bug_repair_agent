"""readFileState / writePermissionStash / 文件锁 / 文件历史。"""
import os
import threading
import time

from tool_runtime import file_history, file_locks, read_file_state


def test_record_and_freshness(tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("hello", encoding="utf-8")

    record = read_file_state.record(target, "hello")
    assert read_file_state.get(target) is record
    assert read_file_state.is_fresh(target) is True
    assert record.covers_whole_file is True

    future = time.time() + 10
    os.utime(target, (future, future))
    assert read_file_state.is_fresh(target) is False
    assert record.is_stale(read_file_state.current_mtime(target)) is True


def test_partial_view_flag(tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("a\nb\nc\n", encoding="utf-8")
    record = read_file_state.record(target, "a", offset=1, limit=1, is_partial_view=True)
    assert record.covers_whole_file is False
    assert record.offset == 1 and record.limit == 1


def test_invalidate_and_mark_not_in_context(tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("x", encoding="utf-8")
    read_file_state.record(target, "x")
    read_file_state.mark_not_in_model_context(target)
    assert read_file_state.get(target).content_not_in_model_context is True
    read_file_state.invalidate(target)
    assert read_file_state.get(target) is None


def test_write_permission_stash(tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("x", encoding="utf-8")
    assert read_file_state.has_write_permission(target) is False
    read_file_state.stash_write_permission(target)
    assert read_file_state.has_write_permission(target) is True


def test_state_key_is_case_and_separator_insensitive(tmp_path):
    target = tmp_path / "Case.TXT"
    target.write_text("x", encoding="utf-8")
    read_file_state.record(str(target), "x")
    variant = str(target).replace("\\", "/")
    record = read_file_state.get(variant)
    if os.name == "nt":
        assert record is not None
        assert read_file_state.get(str(target).upper()) is not None


def test_file_lock_serializes_same_path(tmp_path):
    target = tmp_path / "counter.txt"
    target.write_text("0", encoding="utf-8")
    errors = []

    def worker():
        try:
            with file_locks.lock(target):
                value = int(target.read_text(encoding="utf-8"))
                time.sleep(0.001)
                target.write_text(str(value + 1), encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert target.read_text(encoding="utf-8") == "10"


def test_file_history_snapshot_and_restore(tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("v1", encoding="utf-8")
    snapshot = file_history.snapshot(target)
    assert snapshot.existed is True
    assert snapshot.content == "v1"

    target.write_text("v2", encoding="utf-8")
    file_history.restore(snapshot)
    assert target.read_text(encoding="utf-8") == "v1"
    assert file_history.last(target) is snapshot


def test_file_history_records_missing_file(tmp_path):
    target = tmp_path / "missing.txt"
    snapshot = file_history.snapshot(target)
    assert snapshot.existed is False
    assert snapshot.content is None
