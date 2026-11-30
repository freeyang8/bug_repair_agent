"""结果管理：结果映射后的字符预算、截断、超大结果持久化。"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .types import ToolContext, ToolDefinition, ToolUse

_SAFE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")


def _home() -> Path:
    raw = (os.environ.get("BUG_REPAIR_AGENT_HOME") or "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".bug_repair_agent"


def _safe(value) -> str:
    text = str(value or "unknown")
    if _SAFE.match(text):
        return text
    return "s-" + hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def blocks_chars(blocks) -> int:
    total = 0
    for block in blocks or []:
        if not isinstance(block, dict):
            total += len(str(block))
            continue
        if block.get("type") == "text":
            total += len(str(block.get("text") or ""))
        else:
            total += len(json.dumps(block, ensure_ascii=False, default=str))
    return total


def blocks_to_text(blocks) -> str:
    parts = []
    for block in blocks or []:
        if isinstance(block, dict):
            if block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
            else:
                parts.append(f"[{block.get('type')} block]")
        else:
            parts.append(str(block))
    return "\n".join(part for part in parts if part)


@dataclass
class ToolResultBlock:
    tool_use_id: str
    content: list[dict]
    is_error: bool = False
    meta: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "type": "tool_result",
            "tool_use_id": self.tool_use_id,
            "content": self.content,
            "is_error": self.is_error,
        }

    @property
    def text(self) -> str:
        return blocks_to_text(self.content)


class ResultManager:
    """maxResultSizeChars 只约束模型可见结果，不改变工具内部读取限制。"""

    def __init__(self, *, preview_ratio: float = 0.6) -> None:
        self.preview_ratio = preview_ratio

    def finalize(
        self,
        definition: ToolDefinition,
        tool_use: ToolUse,
        blocks: list[dict],
        context: ToolContext,
        *,
        is_error: bool = False,
    ) -> ToolResultBlock:
        limit = definition.max_result_size_chars
        blocks = list(blocks or [])
        total = blocks_chars(blocks)
        if math.isinf(limit) or total <= limit:
            return ToolResultBlock(tool_use.id, blocks, is_error=is_error)

        locator = self._persist(tool_use, blocks, context)
        preview_budget = max(0, int(limit * self.preview_ratio))
        preview = self._truncate(blocks, preview_budget)
        note = (
            f"[Result truncated: {total} chars exceeded the {int(limit)} char budget. "
            f"Full output saved to: {locator}]"
        )
        if not any(block.get("type") == "text" for block in preview):
            preview.append({"type": "text", "text": note})
        else:
            for block in reversed(preview):
                if block.get("type") == "text":
                    block["text"] = str(block.get("text") or "") + "\n\n" + note
                    break
        return ToolResultBlock(tool_use.id, preview, is_error=is_error, meta={"persisted_to": locator})

    def _truncate(self, blocks: list[dict], budget: int) -> list[dict]:
        kept: list[dict] = []
        used = 0
        for block in blocks:
            block = dict(block)
            if block.get("type") != "text":
                kept.append(block)
                continue
            text = str(block.get("text") or "")
            remaining = budget - used
            if remaining <= 0:
                break
            if len(text) <= remaining:
                kept.append(block)
                used += len(text)
                continue
            block["text"] = text[:remaining]
            kept.append(block)
            used += remaining
            break
        return kept

    def _persist(self, tool_use: ToolUse, blocks: list[dict], context: ToolContext) -> str:
        directory = _home() / "tool_results" / _safe(context.session_id or "adhoc")
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{_safe(tool_use.id)}.json"
        payload = {
            "tool_use_id": tool_use.id,
            "tool_name": tool_use.name,
            "saved_at": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "blocks": blocks,
        }
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return str(path)
