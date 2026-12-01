"""评估脚手架：进程内跑 agent、收集工具轨迹、隔离 eval_workspace。

工具根目录由 agent_loop 固定为项目根，所以评估产生的文件一律放在
`eval_workspace/` 下，每个用例结束（含异常）整目录删除。
"""
from __future__ import annotations

import functools
import shutil
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from deepeval.test_case import ToolCall

PROJECT_ROOT = Path(__file__).resolve().parent.parent
# deepeval/pytest 的入口不会把 CWD 加进 sys.path，这里显式补上项目根
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agent_loop import app  # noqa: E402  (必须在 sys.path 调整之后)

WORKSPACE = PROJECT_ROOT / "eval_workspace"
WORKSPACE_PREFIX = "eval_workspace/"


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(block.get("text") or "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
    return str(content or "")


def run_agent(session_id: str, prompt: str) -> tuple[str, list]:
    """进程内调 agent_loop.app.invoke，返回 (回复文本, [ToolCall...])。"""
    result = app.invoke(
        {"messages": [("user", prompt)]},
        {"configurable": {"thread_id": session_id}, "recursion_limit": 12},
    )
    messages = result["messages"]

    reply = ""
    for message in reversed(messages):
        if getattr(message, "type", None) == "ai" and not getattr(message, "tool_calls", None):
            reply = _text_of(message.content)
            if reply:
                break

    tools_called: list[ToolCall] = []
    for message in messages:
        for call in getattr(message, "tool_calls", None) or []:
            tools_called.append(
                ToolCall(name=call["name"], input_parameters=dict(call.get("args") or {}))
            )
    return reply, tools_called


# ---------------------------------------------------------------- workspace


@contextmanager
def workspace() -> Iterator[Path]:
    """建（或重建）eval_workspace/，退出时删除。"""
    shutil.rmtree(WORKSPACE, ignore_errors=True)
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    try:
        yield WORKSPACE
    finally:
        shutil.rmtree(WORKSPACE, ignore_errors=True)


def seed_file(relative_path: str, content: str) -> Path:
    """在 eval_workspace/ 下预置文件；只接受该前缀，防止误写仓库真实文件。"""
    if not str(relative_path).startswith(WORKSPACE_PREFIX):
        raise ValueError(f"evaluation files must live under {WORKSPACE_PREFIX}: {relative_path}")
    target = PROJECT_ROOT / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8", newline="\n")
    return target


def with_workspace(fn):
    """装饰器形式：建目录 → 执行 → 无论成败都清理。"""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with workspace():
            return fn(*args, **kwargs)

    return wrapper
