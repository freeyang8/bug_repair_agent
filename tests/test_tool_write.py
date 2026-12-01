"""Write：创建/覆盖、读后写、部分读、过期、staged、内容改写、消息。"""
import os
import time

import pytest

from tool_runtime import (
    ContentVerdict,
    ToolUse,
    build_default_runtime,
    staging_area,
)


@pytest.fixture()
def runtime(tmp_path):
    return build_default_runtime(cwd=tmp_path)


def run(runtime, name, payload, tool_id="call-1", context=None):
    ctx = context or runtime.base_context
    return runtime.dispatcher.run(ToolUse(id=tool_id, name=name, input=payload), ctx)


def read(runtime, path, **extra):
    return run(runtime, "Read", {"file_path": path, **extra})


def write(runtime, path, content):
    return run(runtime, "Write", {"file_path": path, "content": content})


def test_create_file(runtime, tmp_path):
    block = write(runtime, "new.txt", "hello\n")
    assert block.is_error is False
    assert "File created successfully at" in block.text
    assert (tmp_path / "new.txt").read_text(encoding="utf-8") == "hello\n"


def test_create_nested_directories(runtime, tmp_path):
    block = write(runtime, "a/b/c.txt", "x")
    assert block.is_error is False
    assert (tmp_path / "a" / "b" / "c.txt").exists()


def test_overwrite_requires_read(runtime, tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("old", encoding="utf-8")
    block = write(runtime, "a.txt", "new")
    assert block.is_error
    assert "File has not been read yet" in block.text
    assert target.read_text(encoding="utf-8") == "old"


def test_overwrite_after_full_read(runtime, tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("old\n", encoding="utf-8")
    read(runtime, "a.txt")
    block = write(runtime, "a.txt", "new\n")
    assert block.is_error is False
    assert "has been updated" in block.text
    assert target.read_text(encoding="utf-8") == "new\n"


def test_partial_read_blocks_overwrite(runtime, tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("1\n2\n3\n", encoding="utf-8")
    read(runtime, "a.txt", offset=1, limit=1)
    block = write(runtime, "a.txt", "new")
    assert block.is_error
    assert "partially read" in block.text


def test_stale_file_blocks_overwrite(runtime, tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("old", encoding="utf-8")
    read(runtime, "a.txt")

    target.write_text("changed by user", encoding="utf-8")
    future = time.time() + 10
    os.utime(target, (future, future))

    block = write(runtime, "a.txt", "new")
    assert block.is_error
    assert "modified since read" in block.text
    assert target.read_text(encoding="utf-8") == "changed by user"


def test_directory_target_rejected(runtime, tmp_path):
    (tmp_path / "dir").mkdir()
    block = write(runtime, "dir", "x")
    assert block.is_error
    assert "directory" in block.text


def test_result_data_shape(runtime, tmp_path):
    target = tmp_path / "a.txt"
    target.write_bytes(b"alpha\n")  # 字节写入，保持 LF
    read(runtime, "a.txt")
    result = runtime.dispatcher.execute(
        ToolUse(id="t", name="Write", input={"file_path": "a.txt", "content": "beta\n"}),
        runtime.base_context,
    )
    assert result.is_error is False
    data = result.data
    assert data["type"] == "update"
    assert data["filePath"].endswith("a.txt")
    assert data["originalFile"] == "alpha\n"
    assert data["structuredPatch"]
    assert data["staged"] is False


def test_staged_does_not_touch_disk(runtime, tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("old", encoding="utf-8")
    read(runtime, "a.txt")

    ctx = runtime.base_context.replace(features=frozenset({"stage_writes"}))
    block = run(runtime, "Write", {"file_path": "a.txt", "content": "proposed"}, context=ctx)
    assert block.is_error is False
    assert "staged" in block.text
    assert target.read_text(encoding="utf-8") == "old"
    assert staging_area.get(target).content == "proposed"


def test_content_policy_rewrites_and_marks_user_modified(tmp_path):
    def policy(tool_name, path, content, replaces):
        if "SECRET" in (content or ""):
            return ContentVerdict(behavior="allow", content=content.replace("SECRET", "***"))
        return None

    runtime = build_default_runtime(cwd=tmp_path, content_policies=[policy])
    block = write(runtime, "a.txt", "token=SECRET")
    assert block.is_error is False
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "token=***"
    assert "user edited" in block.text


def test_subagent_cannot_write_report_files(runtime, tmp_path):
    ctx = runtime.base_context.replace(features=frozenset({"subagent"}))
    block = run(runtime, "Write", {"file_path": "REPORT.md", "content": "x"}, context=ctx)
    assert block.is_error
    assert "Subagents must not write" in block.text
    assert not (tmp_path / "REPORT.md").exists()


def test_write_outside_working_directory_needs_approval(runtime, tmp_path):
    outside = tmp_path.parent / "outside.txt"
    block = run(runtime, "Write", {"file_path": str(outside), "content": "x"})
    assert block.is_error
    assert "requires approval" in block.text
    assert not outside.exists()


def test_definition_flags(runtime):
    definition = runtime.registry.resolve("Write")
    assert definition.is_read_only({}) is False
    assert definition.is_concurrency_safe({}) is False
    assert definition.max_result_size_chars == 100_000
    assert definition.backgrounding == "never"
