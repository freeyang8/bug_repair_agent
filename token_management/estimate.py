"""本地 Token 估算：按 UTF-8 字节数 / bytes-per-token 粗粒度推算。

只用于"够不够用"的相对判断，不与 API Usage 混算。规范里的压缩名（Fb/kM/nie/Tf/dIn）
原样保留，另导出语义别名。
"""
from __future__ import annotations

import json
import math

from .models import DEFAULT_BYTES_PER_TOKEN, resolveModel

# 非文本块的固定开销估值
IMAGE_TOKENS = 1600
NON_TEXT_BLOCK_TOKENS = 2000

_TOOL_USE_TYPE = "tool_use"
_TOOL_RESULT_TYPES = ("tool_result", "json")
_IMAGE_TYPES = ("image", "image_url")
_DOCUMENT_TYPES = ("document", "pdf", "attachment")
_TEXT_FIELDS = ("text", "content")


def bytesPerTokenForModel(model) -> int:
    """claude 系 4（偏中文/代码），空模型 4，其余 3。"""
    if model is None or not str(model).strip():
        return DEFAULT_BYTES_PER_TOKEN
    name = str(model).strip().lower()
    if "claude" in name:
        return 4
    info = resolveModel(name)
    if info is not None:
        return info.bytes_per_token
    return 3


Fb = bytesPerTokenForModel


def kM(text, bytesPerToken: int = 3) -> int:
    """ceil(utf8_bytes / bytesPerToken)；空串 → 0。"""
    if text is None:
        return 0
    payload = text if isinstance(text, str) else str(text)
    if not payload:
        return 0
    bpt = int(bytesPerToken or 1)
    if bpt <= 0:
        bpt = 1
    return int(math.ceil(len(payload.encode("utf-8")) / bpt))


def _compactJson(value) -> str:
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, default=str
    )


def _estimateBlock(block, bytesPerToken: int) -> int:
    if block is None:
        return 0
    if isinstance(block, str):
        return kM(block, bytesPerToken)
    if not isinstance(block, dict):
        return kM(str(block), bytesPerToken)

    block_type = block.get("type")
    if block_type == "text":
        return kM(block.get("text") or "", bytesPerToken)
    if block_type == _TOOL_USE_TYPE:
        return kM(block.get("name") or "", bytesPerToken) + nie(
            block.get("input") if block.get("input") is not None else {}, bytesPerToken
        )
    if block_type in _TOOL_RESULT_TYPES:
        content = block.get("content")
        if content is None:
            content = block.get("output")
        return nie(content, bytesPerToken)
    if block_type in _IMAGE_TYPES:
        return IMAGE_TOKENS
    if block_type in _DOCUMENT_TYPES:
        for field in _TEXT_FIELDS:
            value = block.get(field)
            if isinstance(value, str) and value:
                return kM(value, bytesPerToken)
        return NON_TEXT_BLOCK_TOKENS
    # queued_command / 未知块：按紧凑 JSON 估算
    return kM(_compactJson(block), bytesPerToken)


def nie(content, bytesPerToken: int = 3) -> int:
    """内容块级估算：str / 块列表 / dict / 其他。"""
    if content is None:
        return 0
    if isinstance(content, str):
        return kM(content, bytesPerToken)
    if isinstance(content, (list, tuple)):
        return sum(_estimateBlock(block, bytesPerToken) for block in content)
    if isinstance(content, dict):
        return kM(_compactJson(content), bytesPerToken)
    return kM(str(content), bytesPerToken)


def _messageType(message):
    value = getattr(message, "type", None)
    if value:
        return value
    if isinstance(message, dict):
        return message.get("type")
    return None


def _toolCalls(message):
    calls = getattr(message, "tool_calls", None)
    if calls is None and isinstance(message, dict):
        calls = message.get("tool_calls")
    return calls or []


def _estimateMessage(message, bytesPerToken: int) -> int:
    mtype = _messageType(message)
    content = getattr(message, "content", None)
    if content is None and isinstance(message, dict):
        content = message.get("content")
    if mtype == "ai":
        total = nie(content, bytesPerToken)
        for call in _toolCalls(message):
            if isinstance(call, dict):
                name = call.get("name") or ""
                args = call.get("args")
                if args is None:
                    args = call.get("input")
            else:
                name = getattr(call, "name", "") or ""
                args = getattr(call, "args", None)
            total += kM(name, bytesPerToken) + nie(args if args is not None else {}, bytesPerToken)
        return total
    if mtype in ("human", "system", "tool"):
        return nie(content, bytesPerToken)
    payload = message
    if hasattr(message, "model_dump"):
        try:
            payload = message.model_dump()
        except Exception:
            payload = str(message)
    elif not isinstance(message, (dict, list, str)):
        payload = str(message)
    return kM(_compactJson(payload), bytesPerToken)


def Tf(messages, bytesPerToken: int = 3) -> int:
    """逐条消息估算（可加性：整体 == 逐条相加）。"""
    if not messages:
        return 0
    return sum(_estimateMessage(message, bytesPerToken) for message in messages)


def dIn(messages, bytesPerToken: int = 3, anchor=None):
    """锚点之后新增消息的估算，返回 (tokens, 消息条数)。"""
    sequence = list(messages or [])
    resolved = anchor
    if resolved is None:
        # 延迟 import：estimate 在依赖链里位于 usage 之前
        try:
            from .usage import findLastUsageAnchor
        except ImportError:  # 任务 3 之前 usage 还不存在
            findLastUsageAnchor = None
        if findLastUsageAnchor is not None:
            resolved = findLastUsageAnchor(sequence)
    if resolved is None:
        return Tf(sequence, bytesPerToken), len(sequence)
    start = int(resolved.message_index) + 1
    if start < 0:
        start = 0
    tail = sequence[start:]
    return Tf(tail, bytesPerToken), len(tail)


# 语义别名（规范名保持不变）
estimateText = kM
estimateContent = nie
estimateMessages = Tf
estimateNewMessages = dIn
