"""精确 Token 计数：Provider 分派 + 降级链 + 差分计数。

优先走 Anthropic 兼容端点的 CountTokens（免费）；失败才降级到 OpenAI 兼容的
max_tokens=1 请求（**计费**，必须记进成本账本 kind="count_tokens"）。

两种格式的模板开销不同（同一句话 Anthropic 36 / OpenAI 10），所以精确模式
一律用差分计数，且不与 API Usage 锚点混算。
"""
from __future__ import annotations

import hashlib
import json
import os
import threading

from langchain_core.messages import HumanMessage

from agent_logging import logForDebugging

# CountTokens 前要剥掉的键（保留 id / tool_use_id 用于配对）
STRIP_KEYS = (
    "caller",
    "tool_reference",
    "eager_input_streaming",
    "cache_control",
    "signature",
    "thinking",
    "redacted_thinking",
)

DEFAULT_ANTHROPIC_BASE_URL = "https://api.deepseek.com/anthropic"
ANTHROPIC_VERSION = "2023-06-01"
METHODS = ("auto", "count_tokens", "fallback")
DEFAULT_TIMEOUT_S = 10.0
DEFAULT_MAX_RETRIES = 1
GLOBAL_COST_SESSION = "__count_tokens__"

_lock = threading.RLock()
_STATS = {"requests": 0, "cache_hits": 0, "failures": 0, "by_method": {}}
_cache: dict[str, int] = {}
_config = {
    "provider": "deepseek",
    "anthropic_base_url": None,
    "api_key": None,
    "anthropic_client": None,
    "openai_client": None,
    "bedrock_client": None,
    "count_extra": None,
}
_runtime = {"anthropic_client": None, "last_method": None, "session_id": None}


# ---------------------------------------------------------------- 小工具

def _compactJson(value) -> str:
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, default=str
    )


def _bump(key: str, count: int = 1) -> None:
    with _lock:
        _STATS[key] = _STATS.get(key, 0) + count


def _markMethod(method: str) -> None:
    with _lock:
        _STATS["by_method"][method] = _STATS["by_method"].get(method, 0) + 1
        _runtime["last_method"] = method


def _envFloat(name: str, fallback: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    return float(fallback)


def _envInt(name: str, fallback: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            pass
    return max(0, int(fallback))


def resolveMethod() -> str:
    raw = (os.environ.get("TOKEN_EXACT_METHOD") or "auto").strip().lower()
    return raw if raw in METHODS else "auto"


# ---------------------------------------------------------------- 数据清理

def Can(payload):
    """递归剥掉 STRIP_KEYS，返回新对象，不改入参。"""
    if isinstance(payload, dict):
        return {
            key: Can(value)
            for key, value in payload.items()
            if key not in STRIP_KEYS
        }
    if isinstance(payload, (list, tuple)):
        return [Can(item) for item in payload]
    return payload


# ---------------------------------------------------------------- 消息转换

def _msgType(message):
    value = getattr(message, "type", None)
    if value:
        return value
    if isinstance(message, dict):
        return message.get("type")
    return None


def _msgContent(message):
    if isinstance(message, dict):
        return message.get("content")
    return getattr(message, "content", None)


def _toolCalls(message):
    calls = getattr(message, "tool_calls", None)
    if calls is None and isinstance(message, dict):
        calls = message.get("tool_calls")
    return calls or []


def _toolCallId(message):
    if isinstance(message, dict):
        return message.get("tool_call_id")
    return getattr(message, "tool_call_id", None)


def _blockTexts(content) -> list[dict]:
    """把 langchain 的 content 统一成 Anthropic 的 content block 列表。"""
    if content is None or content == "":
        return [{"type": "text", "text": ""}]
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, (list, tuple)):
        blocks = []
        for item in content:
            if isinstance(item, dict):
                blocks.append(dict(item))
            else:
                blocks.append({"type": "text", "text": str(item)})
        return blocks or [{"type": "text", "text": ""}]
    return [{"type": "text", "text": str(content)}]


def toAnthropicMessages(messages) -> tuple[str | None, list[dict]]:
    """langchain 消息 → (system 字符串, Anthropic messages)。

    SystemMessage 抽成 system；AIMessage.tool_calls → tool_use；
    连续的 ToolMessage 合并进**一条** user 消息的 tool_result 块。
    """
    system_parts: list[str] = []
    converted: list[dict] = []

    for message in messages or []:
        mtype = _msgType(message)
        content = _msgContent(message)

        if mtype == "system":
            text = content if isinstance(content, str) else _compactJson(content)
            if text:
                system_parts.append(text)
            continue

        if mtype == "tool":
            block = {
                "type": "tool_result",
                "tool_use_id": _toolCallId(message) or "",
                "content": content if content is not None else "",
            }
            last = converted[-1] if converted else None
            if (
                last is not None
                and last["role"] == "user"
                and all(
                    isinstance(item, dict) and item.get("type") == "tool_result"
                    for item in last["content"]
                )
            ):
                last["content"].append(block)
            else:
                converted.append({"role": "user", "content": [block]})
            continue

        if mtype == "ai":
            blocks = _blockTexts(content)
            # 纯空文本的 ai 消息不留空 text 块
            if len(blocks) == 1 and blocks[0].get("text") == "":
                blocks = []
            for call in _toolCalls(message):
                if isinstance(call, dict):
                    name = call.get("name")
                    args = call.get("args")
                    call_id = call.get("id")
                else:
                    name = getattr(call, "name", None)
                    args = getattr(call, "args", None)
                    call_id = getattr(call, "id", None)
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": call_id or "",
                        "name": name or "",
                        "input": args if args is not None else {},
                    }
                )
            converted.append({"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]})
            continue

        # human / 其他
        converted.append({"role": "user", "content": _blockTexts(content)})

    system = "\n\n".join(system_parts) if system_parts else None
    return system, converted


def _anthropicToolFromOpenAI(tool: dict) -> dict:
    function = tool.get("function") if isinstance(tool.get("function"), dict) else tool
    return {
        "name": function.get("name") or "",
        "description": function.get("description") or "",
        "input_schema": function.get("parameters")
        or function.get("input_schema")
        or {"type": "object", "properties": {}},
    }


def toAnthropicTools(tools) -> list[dict] | None:
    """OpenAI 工具 JSON（或 langchain tool）→ Anthropic 工具。"""
    if not tools:
        return None
    converted = []
    for tool in tools:
        if isinstance(tool, dict):
            if "input_schema" in tool:
                converted.append(
                    {
                        "name": tool.get("name") or "",
                        "description": tool.get("description") or "",
                        "input_schema": tool.get("input_schema")
                        or {"type": "object", "properties": {}},
                    }
                )
            else:
                converted.append(_anthropicToolFromOpenAI(tool))
            continue
        try:
            from langchain_core.utils.function_calling import convert_to_openai_tool

            converted.append(_anthropicToolFromOpenAI(convert_to_openai_tool(tool)))
        except Exception:
            continue
    return converted or None


def _openaiContent(content):
    if isinstance(content, str) or content is None:
        return content if content is not None else ""
    if isinstance(content, (list, tuple)):
        blocks = []
        for item in content:
            if isinstance(item, dict):
                blocks.append(dict(item))
            else:
                blocks.append({"type": "text", "text": str(item)})
        return blocks
    return str(content)


def toOpenAIMessages(messages) -> list[dict]:
    """langchain 消息 → OpenAI chat.completions 消息。"""
    converted = []
    for message in messages or []:
        mtype = _msgType(message)
        content = _openaiContent(_msgContent(message))
        if mtype == "system":
            converted.append({"role": "system", "content": content})
        elif mtype == "ai":
            entry = {"role": "assistant", "content": content}
            calls = []
            for call in _toolCalls(message):
                if isinstance(call, dict):
                    calls.append(
                        {
                            "id": call.get("id") or "",
                            "type": "function",
                            "function": {
                                "name": call.get("name") or "",
                                "arguments": _compactJson(call.get("args") or {}),
                            },
                        }
                    )
            if calls:
                entry["tool_calls"] = calls
            # DeepSeek 思考模式下必须把 reasoning_content 原样带回，否则 400
            extra = getattr(message, "additional_kwargs", None)
            if isinstance(message, dict):
                extra = message.get("additional_kwargs")
            reasoning = (extra or {}).get("reasoning_content") if isinstance(extra, dict) else None
            if reasoning:
                entry["reasoning_content"] = reasoning
            converted.append(entry)
        elif mtype == "tool":
            converted.append(
                {
                    "role": "tool",
                    "tool_call_id": _toolCallId(message) or "",
                    "content": content,
                }
            )
        else:
            converted.append({"role": "user", "content": content})
    return converted


def toOpenAITools(tools) -> list[dict] | None:
    if not tools:
        return None
    converted = []
    for tool in tools:
        if isinstance(tool, dict):
            if "function" in tool:
                converted.append(tool)
            elif "input_schema" in tool:
                converted.append(
                    {
                        "type": "function",
                        "function": {
                            "name": tool.get("name") or "",
                            "description": tool.get("description") or "",
                            "parameters": tool.get("input_schema")
                            or {"type": "object", "properties": {}},
                        },
                    }
                )
            else:
                converted.append({"type": "function", "function": tool})
            continue
        try:
            from langchain_core.utils.function_calling import convert_to_openai_tool

            converted.append(convert_to_openai_tool(tool))
        except Exception:
            continue
    return converted or None


# ---------------------------------------------------------------- 配置

def configureExactCounter(
    *,
    provider=None,
    anthropic_base_url=None,
    api_key=None,
    anthropic_client=None,
    openai_client=None,
    bedrock_client=None,
    count_extra=None,
    session_id=None,
) -> None:
    """注入 provider / client / 请求附加体。不在 import 时读环境变量。"""
    with _lock:
        if provider is not None:
            _config["provider"] = str(provider)
        if anthropic_base_url is not None:
            _config["anthropic_base_url"] = anthropic_base_url
        if api_key is not None:
            _config["api_key"] = api_key
        if anthropic_client is not None:
            _config["anthropic_client"] = anthropic_client
        if openai_client is not None:
            _config["openai_client"] = openai_client
        if bedrock_client is not None:
            _config["bedrock_client"] = bedrock_client
        if count_extra is not None:
            _config["count_extra"] = count_extra
        if session_id is not None:
            _runtime["session_id"] = str(session_id)
        _runtime["anthropic_client"] = None  # 换 client / 参数后重建


def setCountSession(session_id) -> None:
    """计费降级请求要落到具体会话账本上。"""
    with _lock:
        _runtime["session_id"] = str(session_id) if session_id is not None else None


def _resolveProvider() -> str:
    return str(_config.get("provider") or "deepseek").strip().lower()


def _baseUrlFor(provider: str):
    configured = _config.get("anthropic_base_url")
    if configured:
        return configured
    if provider == "deepseek":
        return DEFAULT_ANTHROPIC_BASE_URL
    return None


def _apiKey() -> str | None:
    key = _config.get("api_key")
    if key:
        return str(key)
    openai_client = _config.get("openai_client")
    return getattr(openai_client, "api_key", None) if openai_client is not None else None


def _getAnthropicClient(timeout_s: float, max_retries: int):
    injected = _config.get("anthropic_client")
    if injected is not None:
        return injected
    with _lock:
        cached = _runtime.get("anthropic_client")
        if cached is not None:
            return cached
    api_key = _apiKey()
    if not api_key:
        return None
    try:
        import anthropic
    except ImportError:
        return None
    base_url = _baseUrlFor(_resolveProvider())
    kwargs = {"api_key": api_key, "timeout": float(timeout_s), "max_retries": int(max_retries)}
    if base_url:
        kwargs["base_url"] = base_url
    try:
        client = anthropic.Anthropic(**kwargs)
    except Exception:
        return None
    with _lock:
        _runtime["anthropic_client"] = client
    return client


def _countExtraFor(model) -> dict:
    configured = _config.get("count_extra")
    if configured:
        return dict(configured)
    provider = _resolveProvider()
    name = str(model or "").lower()
    if provider == "deepseek" and not name.startswith("claude"):
        # DeepSeek 默认开思考模式：带 assistant 消息必须禁用，否则 400
        return {"thinking": {"type": "disabled"}}
    return {}


def _extractInputTokens(result) -> int:
    value = getattr(result, "input_tokens", None)
    if value is None and isinstance(result, dict):
        value = result.get("input_tokens")
    if value is None:
        raise RuntimeError("count_tokens 返回里没有 input_tokens")
    return int(value)


def _field(payload, key, default=None):
    """兼容 SDK 对象与普通字典（测试替身返回 dict）。"""
    if payload is None:
        return default
    if isinstance(payload, dict):
        value = payload.get(key, default)
    else:
        value = getattr(payload, key, default)
    return default if value is None else value


# ---------------------------------------------------------------- 三条 Provider 分支

def _recordCountRequest(model, usage=None) -> None:
    """每次精确计数请求都进账本 kind="count_tokens"；免费的 CountTokens 记 0 tokens。"""
    try:
        from .cost import recordCostState

        recordCostState(
            _runtime.get("session_id") or GLOBAL_COST_SESSION,
            usage
            or {
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read": 0,
                "cache_creation": 0,
                "input_uncached": 0,
                "model": model,
            },
            kind="count_tokens",
            model=model,
        )
    except Exception as e:  # noqa: BLE001 - 记账失败不影响计数结果
        logForDebugging(
            f"count_tokens cost record failed: {e}", {"level": "warn", "category": "token"}
        )


def _countViaAnthropic(model, messages, tools, *, system, timeout_s, max_retries):
    if not model:
        return None
    client = _getAnthropicClient(timeout_s, max_retries)
    if client is None:
        return None
    system_text, anthropic_messages = toAnthropicMessages(messages)
    if not anthropic_messages:
        return None
    payload = {
        "model": model,
        "messages": Can(anthropic_messages),
    }
    system_value = system if system is not None else system_text
    if system_value:
        payload["system"] = str(system_value)
    tools_value = toAnthropicTools(tools)
    if tools_value:
        payload["tools"] = Can(tools_value)
    payload.update(_countExtraFor(model))

    counter = getattr(getattr(getattr(client, "beta", None), "messages", None), "count_tokens", None)
    if callable(counter):
        _bump("requests")
        result = counter(**payload)
        _markMethod("count_tokens")
        value = _extractInputTokens(result)
        _recordCountRequest(model)
        return value

    # SDK 没有 count_tokens → 直连 HTTP 兜底（同一份 CountTokens 接口）
    value = _countViaHTTP(payload, timeout_s=timeout_s, max_retries=max_retries)
    _markMethod("http")
    if value is not None:
        _recordCountRequest(model)
    return value


def _countViaHTTP(payload, *, timeout_s, max_retries):
    api_key = _apiKey()
    base_url = _baseUrlFor(_resolveProvider())
    if not api_key or not base_url:
        return None
    import requests

    url = base_url.rstrip("/") + "/v1/messages/count_tokens"
    headers = {
        "x-api-key": str(api_key),
        "anthropic-version": ANTHROPIC_VERSION,
        "content-type": "application/json",
    }
    body = json.loads(_compactJson(payload))
    attempts = max(0, int(max_retries)) + 1
    last_error = None
    for attempt in range(attempts):
        _bump("requests")
        try:
            resp = requests.post(url, json=body, headers=headers, timeout=float(timeout_s))
            resp.raise_for_status()
            data = resp.json()
            return int(data["input_tokens"])
        except Exception as e:  # noqa: BLE001 - 逐次重试，最后统一返回 None
            last_error = e
            logForDebugging(
                f"count_tokens http attempt {attempt + 1}/{attempts} failed: {e}",
                {"level": "warn", "category": "token"},
            )
    if last_error is not None:
        raise last_error
    return None


def _countViaOpenAI(model, messages, tools, *, system, timeout_s, max_retries):
    client = _config.get("openai_client")
    if client is None or not model:
        return None
    try:
        client = client.with_options(timeout=float(timeout_s), max_retries=int(max_retries))
    except Exception:
        pass
    kwargs = {
        "model": model,
        "messages": toOpenAIMessages(messages),
        "max_tokens": 1,
    }
    if system:
        kwargs["messages"] = [{"role": "system", "content": str(system)}] + kwargs["messages"]
    tools_value = toOpenAITools(tools)
    if tools_value:
        kwargs["tools"] = tools_value
    # 计数不需要思考：带上 thinking=disabled，避免思考模式要求回传 reasoning_content
    provider = _resolveProvider()
    if provider == "deepseek" and not str(model).lower().startswith("claude"):
        kwargs["extra_body"] = {"thinking": {"type": "disabled"}}

    _bump("requests")
    response = client.chat.completions.create(**kwargs)
    _markMethod("fallback")

    usage = getattr(response, "usage", None)
    prompt_tokens = int(_field(usage, "prompt_tokens", 0) or 0)
    completion_tokens = int(_field(usage, "completion_tokens", 0) or 0)
    cache_hit = _field(usage, "prompt_cache_hit_tokens", 0) or 0
    details = _field(usage, "prompt_tokens_details", None)
    if not cache_hit and details is not None:
        cache_hit = _field(details, "cached_tokens", 0) or 0
    cache_hit = int(cache_hit or 0)
    response_model = getattr(response, "model", None) or model

    # 降级计数会产生真实费用：Usage 记进成本账本（不是被计数内容的 token）
    _recordCountRequest(
        response_model,
        {
            "input_tokens": prompt_tokens,
            "output_tokens": completion_tokens,
            "cache_read": cache_hit,
            "cache_creation": 0,
            "input_uncached": max(0, prompt_tokens - cache_hit),
            "model": response_model,
        },
    )

    # OpenAI 格式下 prompt_tokens 已是总量（命中 + 未命中），直接取用
    return prompt_tokens


def _countViaBedrock(model, messages, tools, *, system, timeout_s, max_retries):
    client = _config.get("bedrock_client")
    if client is None or not model:
        return None
    system_text, anthropic_messages = toAnthropicMessages(messages)
    body = {"messages": Can(anthropic_messages)}
    system_value = system if system is not None else system_text
    if system_value:
        body["system"] = str(system_value)
    tools_value = toAnthropicTools(tools)
    if tools_value:
        body["tools"] = Can(tools_value)
    _bump("requests")
    result = client.count_tokens(modelId=model, input=body)
    _markMethod("count_tokens")
    if isinstance(result, dict):
        return int(result.get("inputTokens"))
    return int(getattr(result, "inputTokens"))


# ---------------------------------------------------------------- 分派

def _safeCount(fn, *args, **kwargs):
    """单条链路异常不外抛：降级链要靠它继续往下走。"""
    try:
        return fn(*args, **kwargs)
    except Exception as e:  # noqa: BLE001
        logForDebugging(
            f"count_tokens branch {fn.__name__} failed: {e}",
            {"level": "warn", "category": "token"},
        )
        return None


def GFr(model, messages, tools=None, *, system=None, timeout_s=10.0, max_retries=1):
    """按 provider 分派；单条链路失败返回 None（由 qFr 兜异常）。"""
    provider = _resolveProvider()
    name = str(model or "").strip().lower()
    call = _safeCount

    if provider == "bedrock":
        return call(
            _countViaBedrock,
            model,
            messages,
            tools,
            system=system,
            timeout_s=timeout_s,
            max_retries=max_retries,
        )
    if provider == "anthropic" or name.startswith("claude"):
        return call(
            _countViaAnthropic,
            model,
            messages,
            tools,
            system=system,
            timeout_s=timeout_s,
            max_retries=max_retries,
        )
    if provider == "openai":
        return call(
            _countViaOpenAI,
            model,
            messages,
            tools,
            system=system,
            timeout_s=timeout_s,
            max_retries=max_retries,
        )

    method = resolveMethod()
    if method != "fallback":
        value = call(
            _countViaAnthropic,
            model,
            messages,
            tools,
            system=system,
            timeout_s=timeout_s,
            max_retries=max_retries,
        )
        if value is not None:
            return value
    if method == "count_tokens":
        return None
    return call(
        _countViaOpenAI,
        model,
        messages,
        tools,
        system=system,
        timeout_s=timeout_s,
        max_retries=max_retries,
    )


def qFr(model, messages, tools=None, *, system=None, timeout_s=10, max_retries=1) -> int | None:
    """精确计数总入口：超时/重试可被环境变量覆盖，失败返回 None 且不抛异常。"""
    effective_timeout = _envFloat("TOKEN_EXACT_TIMEOUT_S", timeout_s or DEFAULT_TIMEOUT_S)
    effective_retries = _envInt("TOKEN_EXACT_MAX_RETRIES", max_retries)
    with _lock:
        _runtime["last_method"] = None
    try:
        value = GFr(
            model,
            messages,
            tools,
            system=system,
            timeout_s=effective_timeout,
            max_retries=effective_retries,
        )
    except Exception as e:  # noqa: BLE001 - 精确计数失败不能影响主流程
        value = None
        logForDebugging(
            f"count_tokens failed: {e}", {"level": "warn", "category": "token"}
        )
    if value is None:
        _bump("failures")
        logForDebugging(
            "count_tokens unavailable, fallback to local estimate",
            {"level": "warn", "category": "token"},
        )
    return value


# ---------------------------------------------------------------- 差分计数

def _countCached(model, messages, tools=None, system=None) -> int | None:
    signature = _compactJson(
        {
            "model": str(model or ""),
            "messages": toOpenAIMessages(messages),
            "system": system,
            "tools": toOpenAITools(tools),
        }
    )
    key = hashlib.sha256(signature.encode("utf-8")).hexdigest()
    with _lock:
        if key in _cache:
            _STATS["cache_hits"] += 1
            return _cache[key]
    value = qFr(model, messages, tools, system=system)
    if value is not None:
        with _lock:
            _cache[key] = value
    return value


def _asText(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        parts = []
        for item in value:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    return str(value)


def _normalizePayload(name: str, value) -> dict:
    if isinstance(value, dict) and "kind" in value and "value" in value:
        return {"kind": str(value["kind"]), "value": value.get("value")}
    if name == "system_prompt":
        return {"kind": "system", "value": _asText(value)}
    if name.endswith("_tools"):
        return {"kind": "tools", "value": list(value or [])}
    return {"kind": "text", "value": _asText(value)}


def _isEmptyPayload(spec: dict) -> bool:
    if spec["kind"] == "tools":
        return not spec["value"]
    return not str(spec["value"] or "").strip()


def differentialCount(model, messages, tools=None, *, system=None, categories: dict) -> dict:
    """差分计数：baseline → 各非空固定类别 → 全量。结果按请求体 sha256 缓存。"""
    with _lock:
        start_requests = _STATS["requests"]

    failed: list[str] = []
    baseline = _countCached(model, [HumanMessage(content="")])
    if baseline is None:
        failed.append("baseline")

    specs = [(name, _normalizePayload(name, value)) for name, value in (categories or {}).items()]
    computed: dict[str, int | None] = {}
    for name, spec in specs:
        if _isEmptyPayload(spec):
            computed[name] = 0
            continue
        if spec["kind"] == "system":
            value = _countCached(model, [HumanMessage(content="")], None, spec["value"])
        elif spec["kind"] == "tools":
            value = _countCached(model, [HumanMessage(content="")], spec["value"], None)
        else:
            value = _countCached(model, [HumanMessage(content=spec["value"])])
        if value is None or baseline is None:
            computed[name] = None
            failed.append(name)
        else:
            computed[name] = max(0, value - baseline)

    if baseline is not None and computed.get("system_prompt") is not None:
        # 聊天模板开销并入 system_prompt，保证各类别相加 == total
        computed["system_prompt"] = computed["system_prompt"] + baseline

    text_parts = [str(spec["value"]) for _, spec in specs if spec["kind"] == "text" and not _isEmptyPayload(spec)]
    all_tools = []
    for _, spec in specs:
        if spec["kind"] == "tools":
            all_tools.extend(spec["value"])
    system_text = None
    for name, spec in specs:
        if spec["kind"] == "system" and not _isEmptyPayload(spec):
            system_text = str(spec["value"])
    full_system = system if system is not None else system_text

    full_messages = list(messages or [])
    if text_parts:
        full_messages = [HumanMessage(content="\n\n".join(text_parts))] + full_messages
    total = _countCached(model, full_messages, all_tools or None, full_system)
    if total is None:
        failed.append("total")

    messages_tokens = None
    if total is not None and not any(value is None for value in computed.values()):
        messages_tokens = max(0, total - sum(int(value or 0) for value in computed.values()))

    with _lock:
        requests_made = _STATS["requests"] - start_requests
        method = _runtime.get("last_method")

    return {
        "baseline": baseline,
        "categories": computed,
        "messages": messages_tokens,
        "total": total,
        "requests": requests_made,
        "failed": failed,
        "method": method,
    }


# ---------------------------------------------------------------- 统计

def getCountStats() -> dict:
    with _lock:
        return {
            "requests": _STATS["requests"],
            "cache_hits": _STATS["cache_hits"],
            "failures": _STATS["failures"],
            "by_method": dict(_STATS["by_method"]),
        }


def _resetCountForTests() -> None:
    with _lock:
        _STATS["requests"] = 0
        _STATS["cache_hits"] = 0
        _STATS["failures"] = 0
        _STATS["by_method"].clear()
        _cache.clear()
        _config.update(
            {
                "provider": "deepseek",
                "anthropic_base_url": None,
                "api_key": None,
                "anthropic_client": None,
                "openai_client": None,
                "bedrock_client": None,
                "count_extra": None,
            }
        )
        _runtime.update({"anthropic_client": None, "last_method": None, "session_id": None})


# 语义别名（规范名保持不变）
stripForCount = Can
dispatchCountTokens = GFr
countTokensExact = qFr
