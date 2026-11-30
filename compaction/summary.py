"""摘要请求与重试：一次模型调用、解析 <summary>、Prompt Too Long 截断重试。"""
from __future__ import annotations

import math
import re

from . import access
from .config import COMPACT_SUMMARY_MAX_TOKENS, bee, compactionApiAttemptsLeft
from .errors import ERROR_MESSAGES, CompactionError, abortIfRequested
from .prompts import TRUNCATION_META, compactToolPolicy, renderConversation


def _4n(*, kind, summaryRequest, forkContextMessages, context) -> dict:
    """组装摘要请求参数（规范 §4.5 的八个键，一个不多）。"""
    return {
        "promptMessages": summaryRequest,
        "cacheSafeParams": {**(context or {}), "forkContextMessages": forkContextMessages},
        "canUseTool": compactToolPolicy,
        "querySource": "compact",
        "forkLabel": "reactive-compact",
        "maxTurns": 1,
        "compactionRequestKind": kind,
        "skipTranscript": True,
        "skipCacheWrite": True,
    }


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
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
        return "\n".join(parts)
    return str(content)


def _recordSummaryUsage(session, response) -> None:
    """摘要调用是真实付费请求：进成本账本 kind="compact"，但不更新 Token 锚点。"""
    if not session:
        return
    usage = getattr(response, "usage_metadata", None)
    if not usage:
        return
    try:
        import token_management as tm

        metadata = getattr(response, "response_metadata", None) or {}
        tm.recordCostState(
            str(session), usage, kind="compact", model=metadata.get("model_name")
        )
    except Exception:
        try:
            from agent_logging import logForDebugging

            logForDebugging("compact summary usage record failed", {"level": "warn", "category": "compaction"})
        except Exception:
            pass


def _summaryExtraBody() -> dict:
    """DeepSeek 思考模式会吃掉 max_tokens 预算，摘要请求显式关掉。"""
    try:
        model = str(access.model() or "").lower()
    except Exception:
        return {}
    if "deepseek" in model and "claude" not in model:
        return {"thinking": {"type": "disabled"}}
    return {}


def RM(params, *, session=None):
    """执行一次摘要模型调用：不绑定工具、不写 transcript。"""
    if params.get("maxTurns") != 1:
        raise ValueError("maxTurns must be 1 for compaction requests")
    messages = params["promptMessages"]
    kwargs = {"max_tokens": COMPACT_SUMMARY_MAX_TOKENS}
    extra_body = _summaryExtraBody()
    if extra_body:
        kwargs["extra_body"] = extra_body
    try:
        response = access.llm().invoke(messages, **kwargs)
    except TypeError:
        if "extra_body" not in kwargs:
            raise
        kwargs.pop("extra_body")
        response = access.llm().invoke(messages, **kwargs)

    callback = params.get("onResponseLength")
    if callback is not None:
        try:
            callback(len(_textOf(getattr(response, "content", ""))))
        except Exception:
            pass
    _recordSummaryUsage(session, response)
    return response


def AWe(texts):
    """从后往前找第一条带 <summary> 的文本。"""
    for text in reversed(list(texts or [])):
        value = _textOf(text)
        if value and "<summary>" in value:
            return value
    return None


def mOi(text) -> str:
    """去掉 <analysis>，把 <summary> 规范化为 "Summary:\\n..."。"""
    payload = _textOf(text)
    cleaned = re.sub(r"<analysis>.*?</analysis>", "", payload, flags=re.S | re.I)
    match = re.search(r"<summary>(.*?)</summary>", cleaned, flags=re.S | re.I)
    if match:
        body = match.group(1).strip()
    else:
        # 输出被 max_tokens 截断时可能没有闭合标签：取 <summary> 之后的全部内容
        index = cleaned.lower().find("<summary>")
        body = cleaned[index + len("<summary>"):].strip() if index >= 0 else ""
    return f"Summary:\n{body}"


def isPromptTooLong(exc) -> bool:
    name = type(exc).__name__.lower()
    if "badrequest" in name or "contextlength" in name:
        return True
    if getattr(exc, "code", None) == "context_length_exceeded":
        return True
    text = str(exc).lower()
    return any(
        keyword in text
        for keyword in ("context length", "too long", "maximum context", "exceeds", "token")
    )


def _groups(messages) -> list[list]:
    groups: list[list] = []
    for message in messages:
        if getattr(message, "type", None) == "human" or not groups:
            groups.append([message])
        else:
            groups[-1].append(message)
    return groups


def Whe(messages, attempt):
    """按 HumanMessage 分组，丢掉前 floor(groups*0.2)*attempt 组；至少保留 2 组。"""
    sequence = list(messages or [])
    attempt = int(attempt or 0)
    if attempt <= 0 or not sequence:
        return sequence, False
    groups = _groups(sequence)
    if len(groups) <= 2:
        return sequence, False
    drop = int(math.floor(len(groups) * 0.20)) * attempt
    drop = min(drop, len(groups) - 2)
    if drop <= 0:
        return sequence, False
    kept = [message for group in groups[drop:] for message in group]
    return kept, True


def A9n(messages, attempt):
    """截断；若截断后首条是 AI 消息，补一条"更早内容已截断"的说明。"""
    truncated, did_truncate = Whe(messages, attempt)
    if not did_truncate:
        return list(messages)
    result = list(truncated)
    if result and getattr(result[0], "type", None) == "ai":
        first = result[0]
        text = _textOf(getattr(first, "content", ""))
        result[0] = first.model_copy(update={"content": f"{TRUNCATION_META}\n\n{text}".rstrip()})
    return result


def runSummaryLoop(
    session,
    messages,
    *,
    template,
    attemptFn=A9n,
    signal=None,
    strip_non_essential=False,
    onResponseLength=None,
    kind="full",
    context=None,
):
    """返回 (summary, attempts)。Prompt Too Long 最多重试 bee 次。"""
    for truncation_retry in range(bee + 1):
        abortIfRequested(signal)
        if truncation_retry:
            current = attemptFn(messages, truncation_retry)
        else:
            current = list(messages)
        prompt_messages = template(
            renderConversation(current, stripNonEssential=strip_non_essential)
        )
        prompt_too_long = False

        for api_attempt in range(compactionApiAttemptsLeft):
            abortIfRequested(signal)
            params = _4n(
                kind=kind,
                summaryRequest=prompt_messages,
                forkContextMessages=current,
                context=context,
            )
            if onResponseLength is not None:
                params["onResponseLength"] = onResponseLength
            try:
                response = RM(params, session=session)
            except CompactionError:
                raise
            except Exception as exc:  # noqa: BLE001
                if isPromptTooLong(exc):
                    prompt_too_long = True
                    break
                raise CompactionError(
                    "interrupted", ERROR_MESSAGES["interrupted"]
                ) from exc

            abortIfRequested(signal)
            chosen = AWe([getattr(response, "content", "")])
            if chosen is None or getattr(response, "tool_calls", None):
                continue  # 无效响应：再请求一次
            summary = mOi(chosen)
            if not summary.replace("Summary:", "").strip():
                raise CompactionError("empty_summary", ERROR_MESSAGES["empty_summary"])
            return summary, truncation_retry + api_attempt

        if not prompt_too_long:
            raise CompactionError("no_summary_block", ERROR_MESSAGES["no_summary_block"])

    raise CompactionError("conversation_too_long", ERROR_MESSAGES["conversation_too_long"])
