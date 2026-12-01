"""结果管理：预算、截断、超大结果持久化、块与文本转换。"""
import json
from pathlib import Path

from tool_runtime import ResultManager, ToolContext, ToolDefinition, ToolUse
from tool_runtime.results import blocks_chars, blocks_to_text


def make_definition(limit: float) -> ToolDefinition:
    return ToolDefinition(
        registry_tool_id="77777777-7777-7777-7777-777777777777",
        name="Toy",
        create=lambda context: None,
        description="toy",
        input_schema={"type": "object", "properties": {}},
        max_result_size_chars=limit,
    )


def _use(tool_id="call-1") -> ToolUse:
    return ToolUse(id=tool_id, name="Toy", input={})


def test_small_result_untouched(tmp_path):
    block = ResultManager().finalize(
        make_definition(1000), _use(), [{"type": "text", "text": "hi"}], ToolContext(cwd=tmp_path)
    )
    assert block.text == "hi"
    assert block.tool_use_id == "call-1"
    assert "persisted_to" not in block.meta


def test_infinite_budget_keeps_everything(tmp_path):
    text = "x" * 5000
    block = ResultManager().finalize(
        make_definition(float("inf")), _use(), [{"type": "text", "text": text}], ToolContext(cwd=tmp_path)
    )
    assert block.text == text


def test_truncates_and_persists(tmp_path, monkeypatch):
    monkeypatch.setenv("BUG_REPAIR_AGENT_HOME", str(tmp_path / "home"))
    text = "x" * 1000
    block = ResultManager().finalize(
        make_definition(100), _use(), [{"type": "text", "text": text}], ToolContext(cwd=tmp_path)
    )

    assert len(block.text) < len(text)
    assert "Full output saved to" in block.text
    locator = block.meta["persisted_to"]
    payload = json.loads(Path(locator).read_text(encoding="utf-8"))
    assert payload["blocks"][0]["text"] == text
    assert payload["tool_use_id"] == "call-1"


def test_non_text_blocks_survive_truncation(tmp_path, monkeypatch):
    monkeypatch.setenv("BUG_REPAIR_AGENT_HOME", str(tmp_path / "home"))
    blocks = [
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAA"}},
        {"type": "text", "text": "y" * 500},
    ]
    block = ResultManager().finalize(
        make_definition(100), _use(), blocks, ToolContext(cwd=tmp_path)
    )
    assert any(item["type"] == "image" for item in block.content)
    assert "Full output saved to" in block.text


def test_blocks_helpers():
    blocks = [{"type": "text", "text": "abc"}, {"type": "image", "source": {}}]
    assert blocks_chars(blocks) > 3
    text = blocks_to_text(blocks)
    assert "abc" in text
    assert "[image block]" in text
    assert blocks_to_text([]) == ""
