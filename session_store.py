"""JSON 文件式会话存储：sessions/{session_id}.json"""
import json
from pathlib import Path

from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)

SESSIONS_DIR = Path(__file__).resolve().parent / "sessions"

_CLASS_BY_TYPE = {
    "human": HumanMessage,
    "ai": AIMessage,
    "system": SystemMessage,
    "tool": ToolMessage,
}


def _session_file(session_id: str) -> Path:
    # Path(...).name 防路径穿越（如 session_id 含 / 或 ..）
    return SESSIONS_DIR / f"{Path(session_id).name}.json"


def save_messages(session_id: str, messages: list[AnyMessage]) -> None:
    SESSIONS_DIR.mkdir(exist_ok=True)
    data = [m.model_dump() for m in messages]
    _session_file(session_id).write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def load_messages(session_id: str) -> list[AnyMessage] | None:
    f = _session_file(session_id)
    if not f.exists():
        return None
    data = json.loads(f.read_text(encoding="utf-8"))
    msgs = []
    for d in data:
        cls = _CLASS_BY_TYPE.get(d.get("type"))
        if cls is None:
            continue
        kwargs = {k: v for k, v in d.items() if k != "type"}
        msgs.append(cls(**kwargs))
    return msgs or None


def clear_session(session_id: str) -> bool:
    f = _session_file(session_id)
    if f.exists():
        f.unlink()
        return True
    return False
