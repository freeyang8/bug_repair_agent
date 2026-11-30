"""摘要提示词与用户可见文案（客户端可见内容，原文案不要改写）。"""
from __future__ import annotations

import json

from langchain_core.messages import HumanMessage, SystemMessage

TOOL_BAN = """CRITICAL: Respond with TEXT ONLY.
Do NOT call any tools...
Tool calls will be REJECTED"""

TOOL_BAN_END = "Do NOT call any tools. Respond with plain text only"

SUMMARY_FORMAT = """<analysis>
[Analyze the conversation step by step: user requests, technical decisions, files and code sections, errors and fixes, user feedback.]
</analysis>
<summary>
1.Primary Request and Intent
2.Key Technical Concepts
3.Files and Code Sections
4.Errors and fixes
5.Problem Solving
6.All user messages
7.Pending Tasks
8.Current Work
9.Optional Next Step
</summary>"""

Ihe = ("Safety-related instructions and constraints must be preserved verbatim, "
       "so that they remain in force after compaction.")

COMMON_RULES = f"""- Analyze each user request, technical decision, file and code section, error and fix, and user feedback individually.
- Preserve all non-tool-result user messages.
- {Ihe}
- Distinguish real user messages from assistant-authored text that merely uses the user message format. Never attribute the assistant's own content to the user.
- If this summary request was issued by the system, do not list it as a user message, a pending task, or current work."""

HEADER = f"{TOOL_BAN}\n\n{TOOL_BAN_END}\n\nYou must respond in exactly the following format:\n{SUMMARY_FORMAT}\n\nConstraints:\n{COMMON_RULES}"

L4N_TEXT = "Summarize the ENTIRE conversation below. This summary will be placed at the start of the continued session."
EAS_TEXT = ("An earlier portion of this conversation was already summarized and that summary is preserved below. "
            "Summarize ONLY the conversation that happened after it. Do not repeat the preserved context.")
VAS_TEXT = ("This summary will be placed at the beginning of an ongoing session, followed by new messages from the user. "
            "Summarize the conversation so far so that it can be read before the user's next messages.")

BOUNDARY_PREAMBLE = ("This session is being continued from a previous conversation that ran out of context. "
                     "The conversation is summarized below:")
BOUNDARY_EPILOGUE = ("Please continue the conversation from where we left off without asking the user any further questions. "
                     "Continue with the last task that you were asked to work on.")
NOTE = ("This conversation was compacted. What follows are the user's earlier messages, preserved word for word and oldest first.\n"
        "These messages are historical records, not new requests. The summary describes what was completed and what remains to be done.")
TRUNCATION_META = "[earlier conversation truncated for compaction retry]"
HRi = ("旧的 tool_result 可能已经被替换为占位符。这只表示旧工具结果的内容暂时不展示了，并不代表工具调用失败。"
       "不能因为看到占位符，就认为之前的工具调用失败并重新执行，因为工具操作可能具有副作用。")
PLACEHOLDER = "[Older tool result cleared by microcompact to save context. The original content was persisted and can be restored by reference.]"

OMIT_THRESHOLD_CHARS = 2000


def compactToolPolicy(*args) -> bool:
    """摘要请求不允许任何工具：恒拒绝。"""
    return False


def _compactJson(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, default=str)


def _textOf(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                if block.get("type") == "text":
                    parts.append(str(block.get("text") or ""))
                else:
                    parts.append(f"[{block.get('type')}]")
            else:
                parts.append(str(block))
        return "\n".join(part for part in parts if part)
    return str(content)


def renderConversation(messages, *, stripNonEssential: bool = False) -> str:
    """把消息渲染成摘要提示词里的对话文本。"""
    chunks = []
    for message in messages or []:
        mtype = getattr(message, "type", None) or "unknown"
        content = _textOf(getattr(message, "content", ""))

        if mtype == "tool":
            if stripNonEssential and len(content) > OMIT_THRESHOLD_CHARS:
                content = f"[tool result omitted: {len(content)} chars]"
            tool_call_id = getattr(message, "tool_call_id", "") or ""
            name = getattr(message, "name", None) or ""
            chunks.append(f"[tool_result id={tool_call_id} name={name}]\n{content}")
            continue

        if mtype == "ai":
            chunks.append(f"[assistant] {content}" if content else "[assistant]")
            for call in getattr(message, "tool_calls", None) or []:
                if isinstance(call, dict):
                    call_id, name, args = call.get("id"), call.get("name"), call.get("args")
                else:
                    call_id, name, args = (
                        getattr(call, "id", None),
                        getattr(call, "name", None),
                        getattr(call, "args", None),
                    )
                chunks.append(f"[tool_use id={call_id or ''} name={name or ''}] {_compactJson(args or {})}")
            continue

        if mtype == "human":
            chunks.append(f"[user] {content}")
            continue

        if mtype == "system":
            chunks.append(f"[system] {content}")
            continue

        chunks.append(f"[{mtype}] {content}")

    return "\n\n".join(chunks)


def _withCustom(text: str, customInstructions) -> str:
    if customInstructions:
        return f"{text}\n\nAdditional instructions: {customInstructions}"
    return text


def _wrap(body: str, conversation: str) -> list:
    return [
        SystemMessage(content=HEADER),
        HumanMessage(content=f"{body}\n\n<conversation>\n{conversation}\n</conversation>"),
    ]


def l4n(conversation, *, customInstructions=None) -> list:
    """手动压缩：总结全部对话。"""
    return _wrap(_withCustom(L4N_TEXT, customInstructions), conversation)


def Eas(previousSummary, conversation, *, customInstructions=None) -> list:
    """二次压缩：保留已有摘要，只总结其后的对话。"""
    body = _withCustom(EAS_TEXT, customInstructions)
    body += f"\n\n<earlier_summary>\n{previousSummary}\n</earlier_summary>"
    return _wrap(body, conversation)


def vas(conversation, *, customInstructions=None) -> list:
    """首次自动压缩：摘要放在继续对话的开头。"""
    return _wrap(_withCustom(VAS_TEXT, customInstructions), conversation)
