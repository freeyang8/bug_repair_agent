"""Read：文本/图片/PDF/Notebook、分页、限制、状态更新、结果映射。"""
import base64
import json

import pytest

from tool_runtime import ToolContext, ToolUse, build_default_runtime, read_file_state

PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


@pytest.fixture()
def runtime(tmp_path):
    return build_default_runtime(cwd=tmp_path)


def call(runtime, payload, tool_id="call-read"):
    return runtime.dispatcher.run(ToolUse(id=tool_id, name="Read", input=payload), runtime.base_context)


def test_read_text_with_line_numbers(runtime, tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
    block = call(runtime, {"file_path": "a.txt"})
    assert block.is_error is False
    assert "1\talpha" in block.text
    assert "3\tgamma" in block.text
    assert "of 3" in block.text


def test_read_offset_and_limit(runtime, tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("\n".join(f"line{i}" for i in range(1, 11)), encoding="utf-8")
    block = call(runtime, {"file_path": "a.txt", "offset": 3, "limit": 2})
    assert "3\tline3" in block.text
    assert "4\tline4" in block.text
    assert "line5" not in block.text
    record = read_file_state.get(target)
    assert record.is_partial_view is True


def test_read_offset_beyond_end(runtime, tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("one\n", encoding="utf-8")
    block = call(runtime, {"file_path": "a.txt", "offset": 10})
    assert "beyond the end" in block.text


def test_read_empty_file(runtime, tmp_path):
    target = tmp_path / "empty.txt"
    target.write_text("", encoding="utf-8")
    block = call(runtime, {"file_path": "empty.txt"})
    assert "File is empty" in block.text


def test_read_missing_file(runtime):
    block = call(runtime, {"file_path": "nope.txt"})
    assert block.is_error
    assert "File does not exist" in block.text


def test_read_directory(runtime, tmp_path):
    (tmp_path / "dir").mkdir()
    block = call(runtime, {"file_path": "dir"})
    assert block.is_error
    assert "directory" in block.text


def test_read_binary_file(runtime, tmp_path):
    (tmp_path / "bin.dat").write_bytes(b"\x00\x01\x02\xff")
    block = call(runtime, {"file_path": "bin.dat"})
    assert block.is_error
    assert "cannot read binary files" in block.text


def test_read_image_block(runtime, tmp_path):
    (tmp_path / "pic.png").write_bytes(PNG_1PX)
    block = call(runtime, {"file_path": "pic.png"})
    assert block.is_error is False
    types = [item["type"] for item in block.content]
    assert "image" in types
    image = next(item for item in block.content if item["type"] == "image")
    assert image["source"]["media_type"] == "image/png"
    assert image["source"]["data"]


def test_read_pdf_document(runtime, tmp_path):
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    target = tmp_path / "doc.pdf"
    with open(target, "wb") as handle:
        writer.write(handle)

    block = call(runtime, {"file_path": "doc.pdf"})
    assert block.is_error is False
    types = [item["type"] for item in block.content]
    assert "document" in types
    assert "1 pages" in block.text


def test_read_pdf_bad_pages_spec(runtime, tmp_path):
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    with open(tmp_path / "doc.pdf", "wb") as handle:
        writer.write(handle)

    block = call(runtime, {"file_path": "doc.pdf", "pages": "9-12"})
    assert block.is_error
    assert "out of range" in block.text


def test_read_notebook(runtime, tmp_path):
    notebook = {
        "cells": [
            {"cell_type": "markdown", "id": "c1", "source": ["# 标题"]},
            {"cell_type": "code", "id": "c2", "source": "print(1)"},
        ]
    }
    (tmp_path / "nb.ipynb").write_text(json.dumps(notebook), encoding="utf-8")
    block = call(runtime, {"file_path": "nb.ipynb"})
    assert block.is_error is False
    assert '<cell id="c1" type="markdown">' in block.text
    assert "<cell id=\"c2\" type=\"code\">" in block.text
    assert "2 cells" in block.text


def test_read_updates_state_and_stash(runtime, tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("hello", encoding="utf-8")
    call(runtime, {"file_path": "a.txt"})
    record = read_file_state.get(target)
    assert record is not None
    assert record.content == "hello"
    assert read_file_state.has_write_permission(target) is True


def test_read_large_file_guard(runtime, tmp_path, monkeypatch):
    import tool_runtime.builtin.read as read_module

    monkeypatch.setattr(read_module, "MAX_SIZE_BYTES", 10)
    target = tmp_path / "big.txt"
    target.write_text("x" * 100, encoding="utf-8")
    block = call(runtime, {"file_path": "big.txt"})
    assert block.is_error
    assert "too large" in block.text

    # 带 offset/limit 时允许
    block = call(runtime, {"file_path": "big.txt", "offset": 1, "limit": 1})
    assert block.is_error is False


def test_read_large_file_streaming(runtime, tmp_path, monkeypatch):
    import tool_runtime.builtin.read as read_module

    # 阈值设 5：10 字节的文件在 Linux（LF）和 Windows（CRLF）上都一定超限，
    # 不能依赖 write_text 的换行转换（Linux 上 "a\nb\n..." 正好是 10 字节）
    monkeypatch.setattr(read_module, "MAX_SIZE_BYTES", 5)
    monkeypatch.setattr(read_module, "MAX_LARGE_PAGE_LINES", 2)
    target = tmp_path / "big.txt"
    target.write_text("a\nb\nc\nd\ne\n", encoding="utf-8")
    block = call(runtime, {"file_path": "big.txt", "offset": 1, "limit": 2})
    assert block.is_error is False
    assert "total line count is unavailable" in block.text
    record = read_file_state.get(target)
    assert record.is_partial_view is True


def test_read_allow_large(runtime, tmp_path, monkeypatch):
    import tool_runtime.builtin.read as read_module

    monkeypatch.setattr(read_module, "MAX_SIZE_BYTES", 10)
    target = tmp_path / "big.txt"
    target.write_text("abc", encoding="utf-8")
    block = call(runtime, {"file_path": "big.txt", "allow_large": True})
    assert block.is_error is False


def test_read_token_cap(runtime, tmp_path, monkeypatch):
    import tool_runtime.builtin.read as read_module

    monkeypatch.setattr(read_module, "MAX_TOKENS", 10)
    target = tmp_path / "long.txt"
    target.write_text("\n".join("x" * 50 for _ in range(20)), encoding="utf-8")
    block = call(runtime, {"file_path": "long.txt"})
    assert "token limit" in block.text


def test_read_bad_pages_format(runtime, tmp_path):
    target = tmp_path / "doc.pdf"
    target.write_bytes(b"%PDF-1.4")
    block = call(runtime, {"file_path": "doc.pdf", "pages": "abc"})
    assert block.is_error
    assert "Invalid pages format" in block.text


def test_read_definition_flags(runtime):
    definition = runtime.registry.resolve("Read")
    assert definition.is_read_only({}) is True
    assert definition.is_concurrency_safe({}) is True
    assert definition.max_result_size_chars == float("inf")
    assert definition.backgrounding == "never"
    assert definition.remote_execution is False
