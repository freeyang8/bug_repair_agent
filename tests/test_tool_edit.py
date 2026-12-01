"""Edit：唯一替换、全部替换、读后写、过期恢复、创建、不变量。"""
import os
import time

import pytest

from tool_runtime import ToolUse, build_default_runtime, read_file_state


@pytest.fixture()
def runtime(tmp_path):
    return build_default_runtime(cwd=tmp_path)


def run(runtime, name, payload, tool_id="call-1", context=None):
    ctx = context or runtime.base_context
    return runtime.dispatcher.run(ToolUse(id=tool_id, name=name, input=payload), ctx)


def read(runtime, path):
    return run(runtime, "Read", {"file_path": path})


def edit(runtime, path, old, new, **extra):
    return run(runtime, "Edit", {"file_path": path, "old_string": old, "new_string": new, **extra})


def _touch_future(path, seconds=10):
    future = time.time() + seconds
    os.utime(path, (future, future))


def test_unique_replacement(runtime, tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("alpha beta gamma", encoding="utf-8")
    read(runtime, "a.txt")

    block = edit(runtime, "a.txt", "beta", "BETA")
    assert block.is_error is False
    assert "has been updated successfully" in block.text
    assert target.read_text(encoding="utf-8") == "alpha BETA gamma"


def test_multiline_replacement(runtime, tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("line1\nline2\nline3", encoding="utf-8")
    read(runtime, "a.txt")
    block = edit(runtime, "a.txt", "line1\nline2", "line1\nLINE2")
    assert block.is_error is False
    assert target.read_text(encoding="utf-8") == "line1\nLINE2\nline3"


def test_requires_read(runtime, tmp_path):
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    block = edit(runtime, "a.txt", "x", "y")
    assert block.is_error
    assert "File has not been read yet" in block.text


def test_string_not_found(runtime, tmp_path):
    (tmp_path / "a.txt").write_text("hello", encoding="utf-8")
    read(runtime, "a.txt")
    block = edit(runtime, "a.txt", "missing", "x")
    assert block.is_error
    assert block.text == "String to replace not found in file."


def test_ambiguous_match_requires_replace_all(runtime, tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("a a a", encoding="utf-8")
    read(runtime, "a.txt")
    block = edit(runtime, "a.txt", "a", "b")
    assert block.is_error
    assert "Found 3 matches" in block.text
    assert "replace_all" in block.text
    assert target.read_text(encoding="utf-8") == "a a a"


def test_replace_all(runtime, tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("a a a", encoding="utf-8")
    read(runtime, "a.txt")
    block = edit(runtime, "a.txt", "a", "b", replace_all=True)
    assert block.is_error is False
    assert "All occurrences were successfully replaced" in block.text
    assert target.read_text(encoding="utf-8") == "b b b"


def test_partial_read_still_allows_edit(runtime, tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("one\ntwo\nthree", encoding="utf-8")
    run(runtime, "Read", {"file_path": "a.txt", "offset": 1, "limit": 1})
    block = edit(runtime, "a.txt", "two", "TWO")
    assert block.is_error is False
    assert target.read_text(encoding="utf-8") == "one\nTWO\nthree"


def test_stale_file_still_applies_cleanly(runtime, tmp_path):
    target = tmp_path / "a.txt"
    target.write_bytes(b"alpha\nbeta\n")
    read(runtime, "a.txt")

    target.write_bytes(b"alpha\nbeta\ngamma\n")  # 外部追加，old_string 仍唯一
    _touch_future(target)

    block = edit(runtime, "a.txt", "beta", "BETA")
    assert block.is_error is False
    assert "modified on disk since you last read it" in block.text
    assert target.read_text(encoding="utf-8").startswith("alpha\nBETA")


def test_stale_file_without_match_is_rejected(runtime, tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("original", encoding="utf-8")
    read(runtime, "a.txt")

    target.write_text("completely different", encoding="utf-8")
    _touch_future(target)

    block = edit(runtime, "a.txt", "original", "new")
    assert block.is_error
    assert "modified since read" in block.text


def test_create_with_empty_old_string(runtime, tmp_path):
    block = edit(runtime, "created.txt", "", "hello\n")
    assert block.is_error is False
    assert "File created successfully at" in block.text
    assert (tmp_path / "created.txt").read_text(encoding="utf-8") == "hello\n"


def test_no_changes_requires_approval(runtime, tmp_path):
    (tmp_path / "a.txt").write_text("same", encoding="utf-8")
    read(runtime, "a.txt")
    block = edit(runtime, "a.txt", "same", "same")
    assert block.is_error
    assert block.text == "No changes to make"


def test_unicode_escape_old_string(runtime, tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("你好世界", encoding="utf-8")
    read(runtime, "a.txt")
    block = edit(runtime, "a.txt", r"\u4f60\u597d", "您好")
    assert block.is_error is False
    assert target.read_text(encoding="utf-8") == "您好世界"


def test_content_not_in_model_context_flag(runtime, tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("hello", encoding="utf-8")
    read(runtime, "a.txt")
    read_file_state.mark_not_in_model_context(target)

    result = runtime.dispatcher.execute(
        ToolUse(id="t", name="Edit", input={"file_path": "a.txt", "old_string": "hello", "new_string": "hi"}),
        runtime.base_context,
    )
    assert result.is_error is False
    assert result.data["contentNotInModelContext"] is True


def test_result_data_shape(runtime, tmp_path):
    target = tmp_path / "a.txt"
    target.write_bytes(b"alpha\nbeta\n")
    read(runtime, "a.txt")

    result = runtime.dispatcher.execute(
        ToolUse(id="t", name="Edit", input={"file_path": "a.txt", "old_string": "beta", "new_string": "BETA"}),
        runtime.base_context,
    )
    data = result.data
    assert data["filePath"].endswith("a.txt")
    assert data["oldString"] == "beta"
    assert data["newString"] == "BETA"
    assert data["replaceAll"] is False
    assert data["originalFile"] == "alpha\nbeta\n"
    assert data["structuredPatch"]


def test_definition_flags(runtime):
    definition = runtime.registry.resolve("Edit")
    assert definition.is_read_only({}) is False
    assert definition.is_concurrency_safe({}) is False
    assert definition.max_result_size_chars == 100_000


def test_crlf_file_accepts_lf_old_string(runtime, tmp_path):
    target = tmp_path / "crlf.txt"
    target.write_bytes(b"one\r\ntwo\r\n")
    read(runtime, "crlf.txt")
    block = edit(runtime, "crlf.txt", "one\ntwo", "three")
    assert block.is_error is False
    assert target.read_bytes() == b"three\r\n"
