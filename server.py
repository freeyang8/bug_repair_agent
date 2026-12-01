"""FastAPI 服务层：HTTP 接口 + 会话状态管理 + 跨域配置 + 前端页面"""
import json
import threading
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import agent_logging
import compaction
import session_store
import token_management as tm
from agent_loop import SYSTEM_PROMPT, TOOLS, app as agent, llm as agent_llm  # 导入即完成 load_dotenv + 编译图，仅一次

MODEL_NAME = "deepseek:deepseek-flash"  # 与 agent_loop.py 的 init_chat_model 参数保持一致
WEB_DIR = Path(__file__).resolve().parent / "web"


@asynccontextmanager
async def lifespan(_: FastAPI):
    """进程启动挂 Sink，退出时把三层日志尽量完整落盘。"""
    agent_logging.startup(model=MODEL_NAME)
    # Token 统计：注册上下文来源与精确计数通道（本地估算零成本，精确计数按需触发）
    tm.configureTokenManagement(
        model_requested=MODEL_NAME.split(":", 1)[-1],  # "deepseek-flash"
        messages_provider=lambda sid: agent.get_state(_config(sid)).values.get("messages", []),
        system_prompt=SYSTEM_PROMPT,
        tools=TOOLS,
    )
    tm.configureExactCounter(openai_client=agent_llm.root_client)
    # 上下文压缩：注入图访问器、摘要模型与投影落盘
    compaction.configureCompaction(
        agent=agent,
        config_for=_config,
        llm=agent_llm,                     # 摘要用同一个模型；调用时不绑定工具
        persist=session_store.save_messages,
        model=MODEL_NAME.split(":", 1)[-1],
    )
    yield
    agent_logging.shutdownFlush()


api = FastAPI(title="ReAct Agent API", lifespan=lifespan)

# ========== 跨域配置 ==========
api.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],       # 开发期全放开；上线改为前端域名白名单
    allow_methods=["*"],
    allow_headers=["*"],
    allow_credentials=False,   # 与 allow_origins=["*"] 组合时必须为 False（CORS 规范限制）
)

# ========== 会话状态管理 ==========
_restored: set[str] = set()  # 已从 JSON 恢复过的 session（避免重复恢复）
_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)


def _config(session_id: str) -> dict:
    return {"configurable": {"thread_id": session_id}}


def _ensure_restored(session_id: str) -> None:
    """进程重启后首次遇到该会话：从 JSON 恢复历史（update_state 不触发 LLM 调用）。"""
    if session_id in _restored:
        return
    _restored.add(session_id)
    agent_logging.recordSessionMetadata(session_id, {"model": MODEL_NAME})
    try:
        msgs = session_store.load_messages(session_id)
    except Exception as e:
        agent_logging.logError(e, source="session_store")  # 只记录，仍然向上抛（行为不变）
        raise
    if msgs:
        agent.update_state(_config(session_id), {"messages": msgs})
        agent_logging.recordSessionEvent(session_id, "restored", message_count=len(msgs))
    else:
        agent_logging.recordSessionEvent(session_id, "started")


class ChatRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=64)
    message: str = Field(min_length=1)


@api.post("/chat")
def chat(
    req: ChatRequest,
    response: Response,
    x_trace_id: str | None = Header(default=None, alias="X-Trace-Id"),
):
    _ensure_restored(req.session_id)
    context_ledger = None
    compaction_info = None
    try:
        with _locks[req.session_id]:  # 同一会话串行执行，防状态互相覆盖
            # 每轮开始前：微压缩 → 重算 Token → 阈值处置（阻断 → 422，不调用模型）
            try:
                compaction_info = compaction.beforeTurn(req.session_id)
            except compaction.BlockedError:
                raise
            except Exception as e:  # noqa: BLE001 - 压缩失败不阻断对话
                agent_logging.logError(e, source="compaction")
                compaction_info = None

            started = time.perf_counter()
            ctx = agent_logging.startTurn(req.session_id, trace_id=x_trace_id)
            with agent_logging.turnScope(ctx):
                try:
                    agent_logging.recordUserInput(req.session_id, req.message)
                    cfg = _config(req.session_id)
                    cfg.update(agent_logging.buildRunConfig(ctx))
                    cfg["callbacks"].append(tm.UsageAnchorHandler(req.session_id))
                    result = agent.invoke(
                        {"messages": [("user", req.message)]},
                        cfg,
                    )
                    messages = result["messages"]
                    session_store.save_messages(req.session_id, messages)  # 每轮落盘
                    agent_logging.recordCheckpoint(
                        req.session_id,
                        "session_store",
                        f"sessions/{req.session_id}.json",
                        len(messages),
                    )
                    # 估算模式：只读消息 + 锚点，不发任何请求。失败不影响回复
                    try:
                        context_ledger = tm.collectContextData(req.session_id, messages)
                        agent_logging.logForDebugging(
                            f"context usage total={context_ledger['total_tokens']} "
                            f"messages={context_ledger['messages_tokens']} "
                            f"fixed={context_ledger['fixed']} "
                            f"estimated={context_ledger['is_total_estimated']}",
                            {"level": "info", "category": "context"},
                            session_id=req.session_id,
                            turn_id=ctx.turn_id,
                        )
                    except Exception as e:  # noqa: BLE001 - Token 统计失败不影响对话
                        context_ledger = None
                        agent_logging.logError(e, source="token_context")
                except Exception as e:
                    # 只记录，仍然向上抛 → 500（与改造前一致）
                    agent_logging.recordTurnAborted(
                        ctx, e, duration_ms=int((time.perf_counter() - started) * 1000)
                    )
                    raise
                agent_logging.recordTurnEnd(
                    ctx,
                    duration_ms=int((time.perf_counter() - started) * 1000),
                    message_count=len(messages),
                )
    except compaction.BlockedError as e:
        raise HTTPException(
            status_code=422,
            detail={
                "error_code": e.code,
                "message": e.message,
                "hint": "POST /compact/{session_id} 后重试",
            },
        )

    response.headers["X-Trace-Id"] = ctx.trace_id or ""
    response.headers["X-Turn-Id"] = ctx.turn_id or ""
    if context_ledger is not None:
        usage = tm.buildContextUsage(context_ledger)
        response.headers["X-Context-Tokens"] = str(usage["total_tokens"])
        percent = usage["percentage"]
        response.headers["X-Context-Percent"] = "unknown" if percent is None else str(percent)
        response.headers["X-Context-Estimated"] = (
            "true" if usage["is_total_estimated"] else "false"
        )
    if compaction_info is not None:
        response.headers["X-Context-Warning"] = (
            "warn" if compaction_info.get("level") == "warn" else "none"
        )
        applied = compaction_info.get("compaction")
        if applied:
            response.headers["X-Compaction"] = applied["trigger"]
            response.headers["X-Compaction-Pre-Tokens"] = str(applied["preTokens"])
            response.headers["X-Compaction-Post-Tokens"] = str(applied["postTokens"])
        else:
            response.headers["X-Compaction"] = "none"
        if compaction_info.get("microcompact"):
            response.headers["X-Microcompact"] = "cleared"
    return {"session_id": req.session_id, "reply": messages[-1].content}


@api.get("/history/{session_id}")
def history(session_id: str):
    agent_logging.logForDebugging(
        "history requested", {"category": "session"}, session_id=session_id
    )
    _ensure_restored(session_id)
    msgs = agent.get_state(_config(session_id)).values.get("messages", [])
    return {
        "session_id": session_id,
        "messages": [{"role": m.type, "content": m.content} for m in msgs],
    }


@api.delete("/session/{session_id}")
def reset(session_id: str):
    with _locks[session_id]:
        session_store.clear_session(session_id)  # 删 JSON 文件
        agent.checkpointer.delete_thread(session_id)  # 清内存 checkpoint
        _restored.discard(session_id)
    # Transcript 是 append-only 的长期事实记录，不随会话重置删除，只追加一条事件
    agent_logging.recordSessionEvent(session_id, "reset")
    # 成本账本是计费审计数据，与 Transcript 一样长期保留：这里不删 <home>/cost/<sid>.json
    return {"session_id": session_id, "cleared": True}


# ========== 上下文占用与成本 ==========
@api.get("/context/{session_id}")
def context_usage(session_id: str):
    """估算模式：本地估算 + API Usage 锚点，零成本。"""
    _ensure_restored(session_id)
    return tm.buildContextUsage(tm.collectContextData(session_id))


@api.post("/context/{session_id}/count")
def context_usage_exact(session_id: str):
    """精确模式：差分计数。CountTokens 免费；降级到 max_tokens=1 才计费。"""
    _ensure_restored(session_id)
    return tm.buildContextUsage(tm.collectContextData(session_id, exact=True))


@api.get("/cost/{session_id}")
def cost_session(session_id: str):
    return tm.ownCostLedger(session_id).snapshot()


@api.get("/cost")
def cost_all():
    return tm.globalCostLedger()


# ========== 上下文压缩 ==========
class CompactRequest(BaseModel):
    customInstructions: str | None = None
    mode: str | None = None          # "messages" | "messages_and_replies" | "off"


@api.post("/compact/{session_id}")
def compact_manual(session_id: str, req: CompactRequest | None = None):
    """手动全量压缩：一次摘要模型调用。"""
    _ensure_restored(session_id)
    options = {
        "isAutoCompact": False,
        "trigger": "manual",
        "customInstructions": (req.customInstructions if req else None) or "",
        "mode": (req.mode if req else None),
    }
    with _locks[session_id]:
        try:
            return compaction.O_s(session_id, options)
        except compaction.CompactionError as e:
            raise HTTPException(
                status_code=500,
                detail={"error_code": e.code, "message": e.message},
            )


@api.get("/compact/{session_id}")
def compact_status(session_id: str):
    """阈值、当前 Token、level、上次压缩信息、是否有占位符。"""
    _ensure_restored(session_id)  # 进程重启后先把投影读回来，否则状态是空的
    return compaction.status(session_id)


@api.post("/compact/{session_id}/hint")
def compact_hint(session_id: str):
    """标记：下一轮微压缩的触发原因是 context_hint。"""
    _ensure_restored(session_id)
    compaction.hint(session_id)
    return {"session_id": session_id, "hinted": True}


@api.post("/compact/{session_id}/restore/{tool_use_id}")
def compact_restore(session_id: str, tool_use_id: str):
    """按引用恢复被微压缩的 tool_result。"""
    _ensure_restored(session_id)
    with _locks[session_id]:
        ok = compaction.restoreToolResult(session_id, tool_use_id)
    return {"session_id": session_id, "tool_use_id": tool_use_id, "restored": ok}


# ========== 会话列表（侧边栏） ==========
def _sessionSummary(path: Path) -> dict | None:
    """从会话 JSON 里取标题/条数/更新时间（只读，不碰 session_store 的写路径）。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        stat = path.stat()
    except Exception:
        return None
    if not isinstance(data, list):
        return None

    title = ""
    message_count = 0
    for item in data:
        if not isinstance(item, dict):
            continue
        if item.get("type") in ("human", "ai"):
            message_count += 1
        if item.get("type") == "human" and not title:
            content = item.get("content")
            if isinstance(content, str):
                title = content
            elif isinstance(content, list):
                title = " ".join(
                    str(block.get("text") or "") for block in content if isinstance(block, dict)
                )
    title = " ".join(title.split()) or "未命名会话"
    return {
        "session_id": path.stem,
        "title": title if len(title) <= 40 else title[:40] + "…",
        "message_count": message_count,
        "updated_at": datetime.fromtimestamp(stat.st_mtime)
        .astimezone()
        .isoformat(timespec="seconds"),
    }


@api.get("/sessions")
def list_sessions():
    directory = session_store.SESSIONS_DIR
    items: list[dict] = []
    if directory.exists():
        for path in directory.glob("*.json"):
            summary = _sessionSummary(path)
            if summary is not None:
                items.append(summary)
    items.sort(key=lambda item: item["updated_at"], reverse=True)
    return {"sessions": items}


# ========== 前端页面 ==========
@api.get("/", include_in_schema=False)
def index_page():
    return FileResponse(WEB_DIR / "index.html")


api.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
