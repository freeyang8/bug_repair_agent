"""FastAPI 服务层：HTTP 接口 + 会话状态管理 + 跨域配置 + 前端页面

工作空间在这里装配：一个会话一个 Workspace Context，
由 WorkspaceManager 持有，工具通过 ToolContext 拿到副本。
"""
import json
import os
import threading
import time
import uuid
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import agent_logging
import compaction
import session_runtime
import session_store
import token_management as tm
import workspace
from workspace import headers as session_headers
from agent_loop import SYSTEM_PROMPT, TOOLS, TOOL_RUNTIME, app as agent, llm as agent_llm  # 导入即完成 load_dotenv + 编译图，仅一次
from tool_runtime import PERMISSION_MODES, configureAutoClassifier, getAutoClassifier
from tool_runtime.approval import ApprovalBroker, ApprovalError
from tool_runtime.rule_store import RULE_SOURCES, RuleFileError, RuleStore, cliRulesFromEnv

MODEL_NAME = "deepseek:deepseek-flash"  # 与 agent_loop.py 的 init_chat_model 参数保持一致
WEB_DIR = Path(__file__).resolve().parent / "web"

# 会话级工作空间管理器：lifespan 里创建，进程内唯一
WORKSPACE: workspace.WorkspaceManager | None = None
# 持久化 Workspace 注册表：项目分组与会话归属
WORKSPACES: workspace.WorkspaceRegistry | None = None
# 五层权限规则：user / project / local / cli / session
RULE_STORE: RuleStore | None = None
# 审批通道：ask 的唯一去处；超时即拒绝
APPROVALS: ApprovalBroker | None = None


def _workspace_prompt() -> str:
    """系统提示里的 Workspace 段落：按当前 turn 的 session 现取。"""
    manager = WORKSPACE
    session_id = agent_logging.currentContext().session_id
    if manager is None or not session_id:
        return ""
    return manager.prompt_block(str(session_id))


@asynccontextmanager
async def lifespan(_: FastAPI):
    """进程启动挂 Sink，退出时把三层日志尽量完整落盘。"""
    global WORKSPACE, WORKSPACES, RULE_STORE, APPROVALS
    agent_logging.startup(model=MODEL_NAME)
    defaults = workspace.defaultsFromEnv(WEB_DIR.parent)
    manager = workspace.WorkspaceManager(**defaults)
    registry = workspace.WorkspaceRegistry(
        header_provider=manager.header_for_registry,
        session_lister=manager.list_registry_sessions,
        activity_provider=lambda sid: ["turn"] if _locks[sid].locked() else [],
    )
    manager.attach_registry(registry)
    registry.initialize(default_directory=defaults["cwd"])
    WORKSPACE = manager
    WORKSPACES = registry
    TOOL_RUNTIME.workspace_manager = WORKSPACE
    # 规则文件坏 JSON 时这里直接抛错（startup 失败），不静默清空 deny 规则
    RULE_STORE = RuleStore(manager=TOOL_RUNTIME.permissions, cli_rules=cliRulesFromEnv())
    TOOL_RUNTIME.rule_store = RULE_STORE
    RULE_STORE.reload()
    APPROVALS = ApprovalBroker(
        store=RULE_STORE,
        timeout_ms=int(os.environ.get("APPROVAL_TIMEOUT_MS") or 300_000),
    )
    TOOL_RUNTIME.dispatcher.approval = APPROVALS.decide_request
    # auto 模式：服务端有模型就默认开；不可用时 fail-closed（拒绝，不是放行）
    configureAutoClassifier(llm=agent_llm)
    _install_workspace_prompt()
    _install_cancel_provider()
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
    try:
        yield
    finally:
        # 先清后台进程，再刷日志：避免 sweep 产生的日志落在 flush 之后
        shell = getattr(TOOL_RUNTIME, "shell", None)
        if shell is not None:
            try:
                shell.sweep()
            except Exception as e:  # noqa: BLE001
                agent_logging.logError(e, source="shell")
        agent_logging.shutdownFlush()
        agent_logging.shutdownLangfuse()
        TOOL_RUNTIME.workspace_manager = None
        TOOL_RUNTIME.rule_store = None
        TOOL_RUNTIME.dispatcher.approval = None
        from agent_loop import (
            setCancelProvider,
            setShellNotificationProvider,
            setSubagentNotificationProvider,
            setWorkspacePromptProvider,
        )

        setWorkspacePromptProvider(None)
        setShellNotificationProvider(None)
        setSubagentNotificationProvider(None)
        setCancelProvider(None)
        WORKSPACE = None
        WORKSPACES = None
        RULE_STORE = None
        APPROVALS = None
        configureAutoClassifier()


def _shell_notifications() -> list[dict]:
    """后台任务完成通知：取走即清空（一次对话里只出现一次）。"""
    shell = getattr(TOOL_RUNTIME, "shell", None)
    session_id = agent_logging.currentContext().session_id
    if shell is None or not session_id:
        return []
    return shell.notifications(str(session_id))


def _subagent_notifications() -> list[dict]:
    """后台子代理完成通知：取走即清空（一次对话里只出现一次）。"""
    from subagent_runtime import getSubagentTaskRegistry

    session_id = agent_logging.currentContext().session_id
    if not session_id:
        return []
    return getSubagentTaskRegistry().notifications(str(session_id))


def _install_workspace_prompt() -> None:
    """把工作空间说明与后台任务通知接到 agent_loop 的系统提示上（每次调用重新取值）。"""
    from agent_loop import (
        setShellNotificationProvider,
        setSubagentNotificationProvider,
        setWorkspacePromptProvider,
    )

    setWorkspacePromptProvider(_workspace_prompt)
    setShellNotificationProvider(_shell_notifications)
    setSubagentNotificationProvider(_subagent_notifications)


def _install_cancel_provider() -> None:
    """把"当前会话是否要求停止"接到图节点；取消检查只看本会话的运行态。"""
    from agent_loop import setCancelProvider

    def _cancel_requested() -> bool:
        session_id = agent_logging.currentContext().session_id
        if not session_id:
            return False
        return session_runtime.RUNS.cancelRequested(str(session_id))

    setCancelProvider(_cancel_requested)


def _reload_rules(session_id: str, *, strict: bool = False) -> dict:
    """按会话的 cwd / 信任状态重读五层规则。规则文件坏 JSON 只在显式入口报错。"""
    store, manager = RULE_STORE, WORKSPACE
    if store is None or manager is None:
        return {}
    try:
        return store.reload(manager.context_for(session_id), session_id=session_id)
    except RuleFileError as exc:
        if strict:
            raise
        agent_logging.logError(exc, source="permission")
        return {}


def _raise_rule_file_error(error: RuleFileError):
    raise HTTPException(
        status_code=400,
        detail={
            "error_code": "rule_file_error",
            "message": str(error),
            "path": error.path,
        },
    )



api = FastAPI(title="ReAct Agent API", lifespan=lifespan)


@api.exception_handler(RequestValidationError)
async def validation_exception_handler(_request: Request, exc: RequestValidationError):
    """把 FastAPI 默认的数组错误压成前端可解析的统一结构。

    前端 api() 只认 detail.message / detail.error_code；默认 422 是数组，
    会退化成 "HTTP 422"，用户看不到具体缺了哪个字段。
    """
    return JSONResponse(
        status_code=422,
        content={
            "detail": {
                "error_code": "validation_error",
                "message": "Request validation failed.",
                "errors": jsonable_encoder(exc.errors()),
            }
        },
    )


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
    cfg = {"configurable": {"thread_id": session_id}}
    raw = (os.environ.get("BUG_REPAIR_AGENT_MAX_TURNS") or "100").strip()
    try:
        max_turns = max(0, int(raw))
    except ValueError:
        max_turns = 100
    if max_turns:
        # 每个 turn 至少 thought + tools 两步；给 Stop hook 重入留余量
        cfg["recursion_limit"] = max(25, max_turns * 2 + 10)
    return cfg


def _transcriptToolResultIds(session_id: str) -> set[str]:
    """transcript 里已经出现过的 tool_result：用于区分"分派过"与"没开始"。"""
    ids: set[str] = set()
    try:
        for entry in agent_logging.readTranscript(session_id):
            if entry.get("type") != "tool_result":
                continue
            message = entry.get("message") or {}
            tool_call_id = message.get("tool_call_id")
            if tool_call_id:
                ids.add(str(tool_call_id))
    except Exception as e:  # noqa: BLE001 - 读不到 transcript 不影响恢复
        agent_logging.logError(e, source="agent")
    return ids


def _ensure_restored(session_id: str) -> None:
    """进程重启后首次遇到该会话：从 JSON 恢复历史（update_state 不触发 LLM 调用）。"""
    if session_id in _restored:
        return
    _restored.add(session_id)
    agent_logging.recordSessionMetadata(session_id, {"model": MODEL_NAME})
    # 工作空间也随会话一起恢复：cwd / 追加目录 / restricted / 信任状态
    if WORKSPACE is not None:
        try:
            WORKSPACE.context_for(session_id)
            _reload_rules(session_id)
        except Exception as e:  # noqa: BLE001 - 工作空间/规则损坏不能挡住对话
            agent_logging.logError(e, source="workspace")
    try:
        msgs = session_store.load_messages(session_id)
    except Exception as e:
        agent_logging.logError(e, source="session_store")  # 只记录，仍然向上抛（行为不变）
        raise
    if msgs:
        # 崩溃/强制关闭可能在 tool_call 之后、tool_result 之前留下不完整尾部。
        # 只在内存里补齐，让历史对模型合法；下次真正保存时再落盘。
        repaired_msgs, repaired = session_runtime.repairDanglingToolCalls(
            msgs, dispatched_ids=_transcriptToolResultIds(session_id)
        )
        if repaired:
            agent_logging.recordSessionEvent(
                session_id,
                "interrupted_recovery",
                repaired=len(repaired),
                tool_calls=[call["name"] for call in repaired],
            )
        agent.update_state(_config(session_id), {"messages": repaired_msgs})
        agent_logging.recordSessionEvent(session_id, "restored", message_count=len(repaired_msgs))
    else:
        agent_logging.recordSessionEvent(session_id, "started")


class ChatRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=64)
    message: str = Field(min_length=1)


class CreateSessionRequest(BaseModel):
    workspace_id: str | None = None
    cwd: str | None = None


def _replyText(messages) -> str:
    """最后一条助手回复；中断时可能停在工具结果上，此时返回空字符串。"""
    for message in reversed(list(messages or [])):
        if getattr(message, "type", None) != "ai":
            continue
        content = getattr(message, "content", "")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                str(item.get("text") or "")
                for item in content
                if isinstance(item, dict) and item.get("type") == "text"
            )
        return str(content or "")
    return ""


def _turnPayload(message: str | None) -> dict:
    """普通消息带一条 user；续跑用空消息，让图从现有历史继续。"""
    if message is None:
        return {"messages": []}
    return {"messages": [("user", message)]}


def _runTurn(
    session_id: str,
    message: str | None,
    *,
    x_trace_id: str | None = None,
    resumed: bool = False,
) -> dict:
    """一次 turn 的唯一执行入口：/chat 与 /resume 共用同一套边界处理。"""
    context_ledger = None
    compaction_info = None
    with _locks[session_id]:  # 同一会话串行执行，防状态互相覆盖
        # 有效工作目录失效且原始项目也缺失时，每个 turn 都拒绝（包括纯聊天）
        if WORKSPACE is not None:
            try:
                WORKSPACE.ensure_working_directory(session_id)
                _reload_rules(session_id)
            except workspace.WorkspaceError as error:
                _raise_workspace_error(error)
        # 每轮开始前：微压缩 → 重算 Token → 阈值处置（阻断 → 422，不调用模型）
        try:
            compaction_info = compaction.beforeTurn(session_id)
        except compaction.BlockedError:
            raise
        except Exception as e:  # noqa: BLE001 - 压缩失败不阻断对话
            agent_logging.logError(e, source="compaction")
            compaction_info = None

        started = time.perf_counter()
        ctx = agent_logging.startTurn(session_id, trace_id=x_trace_id)
        run = session_runtime.RUNS.begin(session_id, ctx.turn_id)
        progress = session_runtime.ProgressCallbackHandler(session_runtime.RUNS, session_id)
        with (
            agent_logging.turnScope(ctx),
            agent_logging.chatTrace(ctx, message or "", model=MODEL_NAME) as trace,
        ):
            try:
                if message is not None:
                    agent_logging.recordUserInput(session_id, message)
                elif resumed:
                    agent_logging.recordSessionEvent(
                        session_id, "turn_resumed", turn_id=ctx.turn_id
                    )
                cfg = _config(session_id)
                cfg.update(agent_logging.buildRunConfig(ctx))
                cfg["callbacks"].extend([tm.UsageAnchorHandler(session_id), progress])
                result = agent.invoke(_turnPayload(message), cfg)
                messages = result["messages"]
                cancelled = bool(
                    session_runtime.RUNS.cancelRequested(session_id)
                    or result.get("cancelled")
                )
                session_store.save_messages(session_id, messages)  # 每轮落盘
                agent_logging.recordCheckpoint(
                    session_id,
                    "session_store",
                    f"sessions/{session_id}.json",
                    len(messages),
                )
                # 估算模式：只读消息 + 锚点，不发任何请求。失败不影响回复
                try:
                    context_ledger = tm.collectContextData(session_id, messages)
                    agent_logging.logForDebugging(
                        f"context usage total={context_ledger['total_tokens']} "
                        f"messages={context_ledger['messages_tokens']} "
                        f"fixed={context_ledger['fixed']} "
                        f"estimated={context_ledger['is_total_estimated']}",
                        {"level": "info", "category": "context"},
                        session_id=session_id,
                        turn_id=ctx.turn_id,
                    )
                except Exception as e:  # noqa: BLE001 - Token 统计失败不影响对话
                    context_ledger = None
                    agent_logging.logError(e, source="token_context")
            except Exception as e:
                duration_ms = int((time.perf_counter() - started) * 1000)
                session_runtime.RUNS.finish(session_id, "error", error=str(e))
                # 只记录，仍然向上抛 → 500（与改造前一致）
                agent_logging.recordTurnAborted(ctx, e, duration_ms=duration_ms)
                raise
            duration_ms = int((time.perf_counter() - started) * 1000)
            if cancelled:
                agent_logging.recordSessionEvent(
                    session_id,
                    "turn_interrupted",
                    turn_id=ctx.turn_id,
                    duration_ms=duration_ms,
                    message_count=len(messages),
                )
                session_runtime.RUNS.finish(session_id, "cancelled")
                agent_logging.recordTurnEnd(
                    ctx,
                    duration_ms=duration_ms,
                    message_count=len(messages),
                    outcome="aborted",
                    error_code="TURN_ABORTED",
                )
            else:
                session_runtime.RUNS.finish(session_id, "completed")
                trace.complete(_replyText(messages))
                agent_logging.recordTurnEnd(
                    ctx,
                    duration_ms=duration_ms,
                    message_count=len(messages),
                )
        return {
            "ctx": ctx,
            "run": run,
            "messages": messages,
            "reply": _replyText(messages),
            "context_ledger": context_ledger,
            "compaction_info": compaction_info,
            "cancelled": cancelled,
        }


def _applyTurnHeaders(response: Response, turn: dict) -> None:
    ctx = turn["ctx"]
    context_ledger = turn["context_ledger"]
    compaction_info = turn["compaction_info"]
    response.headers["X-Trace-Id"] = ctx.trace_id or ""
    response.headers["X-Turn-Id"] = ctx.turn_id or ""
    response.headers["X-Turn-Status"] = "cancelled" if turn["cancelled"] else "completed"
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


@api.post("/chat")
def chat(
    req: ChatRequest,
    response: Response,
    x_trace_id: str | None = Header(default=None, alias="X-Trace-Id"),
):
    _ensure_restored(req.session_id)
    try:
        turn = _runTurn(req.session_id, req.message, x_trace_id=x_trace_id)
    except compaction.BlockedError as e:
        raise HTTPException(
            status_code=422,
            detail={
                "error_code": e.code,
                "message": e.message,
                "hint": "POST /compact/{session_id} 后重试",
            },
        )
    _applyTurnHeaders(response, turn)
    return {"session_id": req.session_id, "reply": turn["reply"]}


def _resumeInfo(session_id: str) -> dict:
    """判断会话是否有"没跑完"的轮次可以续跑。

    只看运行态状态是不够的：用户可能在模型已经输出完整回答后才点停止，
    此时历史尾部是完整 assistant 消息，再发一次"无输入续跑"既没有意义，
    也会让 thinking 模式因为缺少 reasoning_content 拒绝请求。
    因此统一以落盘消息的尾部形态为准；运行态只用于区分"正在运行"。
    """
    snapshot = session_runtime.RUNS.snapshot(session_id)
    if snapshot is not None and snapshot["running"]:
        return {"allowed": False, "reason": "running", "session_id": session_id}
    try:
        messages = session_store.load_messages(session_id) or []
    except Exception:
        messages = []
    if session_runtime.lastMessageNeedsResume(messages):
        reason = snapshot["status"] if snapshot is not None else "interrupted"
        return {"allowed": True, "reason": reason, "session_id": session_id}
    return {"allowed": False, "reason": "idle", "session_id": session_id}


@api.post("/chat/{session_id}/stop")
def stop_chat(session_id: str):
    """请求停止当前轮：只发信号，不删内容；等 /chat 返回后前端刷新历史。"""
    result = session_runtime.RUNS.requestStop(session_id)
    if APPROVALS is not None:
        # /chat 可能正卡在审批等待：先放行它，取消检查才能走到下一节点
        APPROVALS.clear_session(session_id)
    if result["found"]:
        agent_logging.recordSessionEvent(session_id, "stop_requested")
    return {
        "session_id": session_id,
        "stopped": bool(result["found"]),
        "status": result["status"],
    }


@api.get("/chat/{session_id}/progress")
def chat_progress(session_id: str):
    """当前/最近一轮的进度快照。刻意不拿会话锁：/chat 正持有时也能查。"""
    snapshot = session_runtime.RUNS.snapshot(session_id)
    can_resume = _resumeInfo(session_id)["allowed"] if snapshot is None or not snapshot["running"] else False
    if snapshot is None:
        snapshot = {
            "session_id": session_id,
            "turn_id": "",
            "status": "idle",
            "running": False,
            "stopping": False,
            "phase": "idle",
            "activity": "",
            "step": 0,
            "error": None,
            "started_at": None,
            "finished_at": None,
            "elapsed_ms": 0,
            "events": [],
        }
    snapshot["can_resume"] = bool(can_resume)
    return snapshot


@api.post("/chat/{session_id}/resume")
def resume_chat(
    session_id: str,
    response: Response,
    x_trace_id: str | None = Header(default=None, alias="X-Trace-Id"),
):
    """续跑：不追加新的用户消息，让图从已持久化的历史继续。"""
    info = _resumeInfo(session_id)
    if not info["allowed"]:
        code = "session_running" if info["reason"] == "running" else "not_resumable"
        raise HTTPException(
            status_code=409,
            detail={
                "error_code": code,
                "message": "Session is running." if code == "session_running" else "Nothing to resume.",
            },
        )
    _ensure_restored(session_id)
    try:
        turn = _runTurn(session_id, None, x_trace_id=x_trace_id, resumed=True)
    except compaction.BlockedError as e:
        raise HTTPException(
            status_code=422,
            detail={
                "error_code": e.code,
                "message": e.message,
                "hint": "POST /compact/{session_id} 后重试",
            },
        )
    _applyTurnHeaders(response, turn)
    return {
        "session_id": session_id,
        "reply": turn["reply"],
        "resumed": True,
        "cancelled": turn["cancelled"],
    }


def _historyMessage(message) -> dict:
    """给前端的单条消息。

    正文之外必须带上工具调用与结果来源的工具名：模型在调用工具的那一轮正文为空，
    只给正文的话，界面上每一步都是空白气泡加一串无名的"工具返回"。
    """
    item = {"role": message.type, "content": message.content}
    calls = getattr(message, "tool_calls", None) or []
    if calls:
        item["tool_calls"] = [
            {"id": call.get("id"), "name": call.get("name"), "args": call.get("args")}
            for call in calls
        ]
    call_id = getattr(message, "tool_call_id", None)
    if call_id:
        item["tool_call_id"] = call_id
    name = getattr(message, "name", None)
    if name:
        item["name"] = name
    return item


@api.get("/history/{session_id}")
def history(session_id: str):
    agent_logging.logForDebugging(
        "history requested", {"category": "session"}, session_id=session_id
    )
    _ensure_restored(session_id)
    msgs = agent.get_state(_config(session_id)).values.get("messages", [])
    return {
        "session_id": session_id,
        "messages": [_historyMessage(m) for m in msgs],
    }


@api.delete("/session/{session_id}")
def reset(session_id: str):
    # 先请求停止并取消挂起的审批：/chat 可能正持有会话锁等裁决，先放行它才能拿到锁
    session_runtime.RUNS.requestStop(session_id)
    if APPROVALS is not None:
        APPROVALS.clear_session(session_id)
    with _locks[session_id]:
        session_store.clear_session(session_id)  # 删 JSON 文件
        agent.checkpointer.delete_thread(session_id)  # 清内存 checkpoint
        session_runtime.RUNS.reset(session_id)
        _restored.discard(session_id)
        if WORKSPACE is not None:
            WORKSPACE.reset(session_id)  # 工作空间回到启动默认值，并落一条审计
        if RULE_STORE is not None:
            RULE_STORE.clearSession(session_id)  # session 层规则随会话一起清掉
        classifier = getAutoClassifier()
        if hasattr(classifier, "clearSession"):
            classifier.clearSession(session_id)
        shell = getattr(TOOL_RUNTIME, "shell", None)
        if shell is not None:
            shell.sweep(session_id)  # 该会话的后台任务随会话一起清掉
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


def _materializedSessionIds() -> set[str]:
    """真正产生过对话的会话：文件必须是列表型会话 JSON。

    点"新会话"只会创建 header/workspace 身份；没有发过消息就没有 `<sid>.json`。
    工作区计数必须以这个集合为准，否则反复点新会话会把数字越堆越大。
    """
    directory = session_store.SESSIONS_DIR
    ids: set[str] = set()
    if not directory.exists():
        return ids
    for path in directory.glob("*.json"):
        name = path.name
        if name.endswith(".workspace.json") or name.endswith(".header.json"):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(data, list):
            ids.add(path.stem)
    return ids


def _workspaceIndex() -> tuple[dict[str, dict], dict[str, int], set[str]]:
    """session_id -> workspace 描述 / pin 顺序 / 归档集合。"""
    registry = WORKSPACES
    by_session: dict[str, dict] = {}
    pin_order: dict[str, int] = {}
    archived: set[str] = set()
    if registry is None:
        return by_session, pin_order, archived
    for workspace in registry.describe():
        for session_id in workspace["session_ids"]:
            by_session[session_id] = workspace
    for index, session_id in enumerate(registry.pinned_session_ids):
        pin_order[session_id] = index
    archived = set(registry.archived_session_ids)
    return by_session, pin_order, archived


@api.post("/sessions")
def create_session(req: CreateSessionRequest):
    """创建会话身份：workspace_id 与 cwd 互斥，默认落在部署默认目录。"""
    if req.workspace_id and req.cwd:
        raise HTTPException(
            status_code=400,
            detail={
                "error_code": "invalid_request",
                "message": "workspace_id and cwd are mutually exclusive.",
            },
        )
    registry = WORKSPACES
    target = None
    workspace_id = (req.workspace_id or "").strip()
    if workspace_id:
        if registry is None:
            raise HTTPException(status_code=503, detail={"error_code": "registry_unavailable"})
        record = registry.get(workspace_id)
        if record is None:
            raise HTTPException(
                status_code=404,
                detail={"error_code": "workspace_not_found", "message": "Unknown workspace."},
            )
        target = Path(record.path)
    elif req.cwd:
        requested = str(req.cwd).strip()
        if not Path(requested).is_absolute():
            raise HTTPException(
                status_code=400,
                detail={"error_code": "invalid_path", "message": "cwd must be an absolute path."},
            )
        target = workspace.expand_path(requested)
        if not target.is_dir():
            raise HTTPException(
                status_code=404,
                detail={"error_code": "not_found", "message": f"Directory does not exist: {target}"},
            )
    session_id = uuid.uuid4().hex
    if target is not None:
        session_headers.ensure(session_id, target)
    manager = _workspace_manager()
    ctx = manager.context_for(session_id)
    if workspace_id:
        try:
            ctx = manager.bind_session(session_id, workspace_id)
        except workspace.WorkspaceError as error:
            _raise_workspace_error(error)
    agent_logging.recordSessionEvent(session_id, "started")
    return {
        "session_id": session_id,
        "workspace_id": ctx.workspace_id,
        "workspace_title": (
            registry.get(ctx.workspace_id).title
            if registry is not None and ctx.workspace_id and registry.get(ctx.workspace_id)
            else ""
        ),
        "cwd": str(ctx.cwd),
        "original_cwd": str(ctx.original_cwd),
    }


@api.get("/sessions")
def list_sessions(
    workspace_id: str | None = Query(default=None),
    include_archived: bool = Query(default=False),
):
    directory = session_store.SESSIONS_DIR
    by_session, pin_order, archived = _workspaceIndex()
    items: list[dict] = []
    if directory.exists():
        for path in directory.glob("*.json"):
            summary = _sessionSummary(path)
            if summary is None:
                continue
            sid = summary["session_id"]
            workspace = by_session.get(sid)
            summary["workspace_id"] = workspace["id"] if workspace else ""
            summary["workspace_title"] = workspace["title"] if workspace else ""
            summary["workspace_path"] = workspace["path"] if workspace else ""
            summary["workspace_status"] = workspace["status"] if workspace else "ungrouped"
            summary["pinned"] = sid in pin_order
            summary["archived"] = sid in archived
            if not include_archived and summary["archived"]:
                continue
            if workspace_id is not None and summary["workspace_id"] != workspace_id:
                continue
            items.append(summary)
    pinned = sorted(
        [item for item in items if item["pinned"]],
        key=lambda item: pin_order.get(item["session_id"], 10**9),
    )
    unpinned = sorted(
        [item for item in items if not item["pinned"]],
        key=lambda item: item["updated_at"],
        reverse=True,
    )
    return {"sessions": [*pinned, *unpinned]}


# ========== 审批通道 ==========
class ApprovalDecisionRequest(BaseModel):
    decision: str = Field(min_length=1)


_APPROVAL_HTTP = {
    "approval_not_found": 404,
    "approval_already_decided": 409,
    "approval_expired": 409,
    "invalid_decision": 400,
    "approval_not_allowed": 400,
}


def _approval_broker() -> ApprovalBroker:
    if APPROVALS is None:
        raise HTTPException(
            status_code=503,
            detail={"error_code": "approval_unavailable", "message": "审批通道未初始化"},
        )
    return APPROVALS


@api.get("/approvals/{session_id}/pending")
def approvals_pending(session_id: str):
    """挂起的审批。前端在 /chat 未返回期间轮询这个接口。

    刻意不拿 `_locks[session_id]`：/chat 正持有它，拿锁即死锁。
    """
    return {"session_id": session_id, "approvals": _approval_broker().pending(session_id)}


@api.post("/approvals/{session_id}/{approval_id}/decide")
def approvals_decide(session_id: str, approval_id: str, req: ApprovalDecisionRequest):
    try:
        return _approval_broker().decide(session_id, approval_id, req.decision)
    except ApprovalError as error:
        raise HTTPException(
            status_code=_APPROVAL_HTTP.get(error.code, 400),
            detail={"error_code": error.code, "message": error.message},
        )


# ========== 工作空间 ==========
class AddDirectoryRequest(BaseModel):
    path: str = Field(min_length=1)
    source: str | None = None  # user / session / cli


class CwdRequest(BaseModel):
    path: str = Field(min_length=1)


class WorkspacePermissionsRequest(BaseModel):
    restricted: bool | None = None
    mode: str | None = None
    blockWritesOutsideWorkingDirectories: bool | None = None
    blockFileToolReadsOutsideWorkingDirectories: bool | None = None


class TrustRequest(BaseModel):
    status: str = Field(min_length=1)


class WorkspaceCreateRequest(BaseModel):
    path: str = Field(min_length=1)
    title: str | None = None


class WorkspaceRenameRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)


class WorkspaceOrderRequest(BaseModel):
    before_id: str | None = None


class WorkspaceSessionRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=64)


class ArchiveSessionRequest(BaseModel):
    stop_activity: bool = False


class SandboxModeRequest(BaseModel):
    mode: str = Field(min_length=1)


class WritableRootRequest(BaseModel):
    path: str = Field(min_length=1)


_WORKSPACE_HTTP = {
    "not_authorized": 403,
    "sensitive_path": 403,
    "duplicate_directory": 409,
    "directory_already_covered": 409,
    "cannot_remove_cwd": 409,
    "directory_not_found": 404,
    "not_found": 404,
    "not_a_directory": 400,
    "invalid_path": 400,
    "invalid_permission_mode": 400,
    "bypass_not_allowed": 403,
    "invalid_trust_status": 400,
    "workspace_not_found": 404,
    "session_not_found": 404,
    "session_active": 409,
    "session_archived": 409,
    "workspace_cwd_mismatch": 409,
    "invalid_session_cwd": 400,
    "invalid_sandbox_mode": 400,
    "registry_corrupt": 500,
    "registry_unavailable": 503,
    "working_directory_unavailable": 409,
    "permission_denied": 403,
    "not_readable": 403,
    "outside_browse_roots": 403,
    "workspace_file_outside": 403,
    "not_text": 415,
    "too_large": 413,
    "not_a_regular_file": 400,
    "search_failed": 400,
    "workspace_file_unsupported": 400,
}


def _workspace_manager() -> workspace.WorkspaceManager:
    if WORKSPACE is None:
        raise HTTPException(status_code=503, detail={"error_code": "workspace_unavailable", "message": "Workspace 未初始化"})
    return WORKSPACE


def _registry() -> workspace.WorkspaceRegistry:
    if WORKSPACES is None:
        raise HTTPException(
            status_code=503,
            detail={"error_code": "registry_unavailable", "message": "Workspace registry 未初始化"},
        )
    return WORKSPACES


def _raise_workspace_error(error: workspace.WorkspaceError):
    raise HTTPException(
        status_code=_WORKSPACE_HTTP.get(error.code, 400), detail=error.to_dict()
    )


def _workspace_payload(session_id: str) -> dict:
    manager = _workspace_manager()
    data = manager.describe(session_id)
    data["sandbox"] = workspace.sandboxCapabilities().to_dict()
    if RULE_STORE is not None:
        data["rules"] = RULE_STORE.describe(session_id)
        data["rule_stats"] = RULE_STORE.stats()
    return data


@api.get("/workspace/capabilities")
def workspace_capabilities():
    """平台能力说明：不虚构 OS Sandbox。"""
    caps = workspace.sandboxCapabilities()
    shell = getattr(TOOL_RUNTIME, "shell", None)
    return {
        "sandbox": caps.to_dict(),
        "shell": shell.capabilities() if shell is not None else {"enabled": False},
        "permission_modes": list(PERMISSION_MODES),
        "sandbox_modes": list(workspace.SANDBOX_MODES),
        "bypass_allowed": workspace.bypassAllowed(),
        "trust_statuses": list(workspace.TRUST_STATUSES),
        "browse_roots": [str(item) for item in workspace.browseRoots()],
        "sensitive_patterns": list(workspace.DEFAULT_SENSITIVE_PATTERNS),
        "project_settings_path": workspace.PROJECT_SETTINGS_PATH,
        "local_settings_path": workspace.LOCAL_SETTINGS_PATH,
        "rule_sources": list(RULE_SOURCES),
        "rule_syntax": [
            "Bash(npm test)            精确匹配命令",
            "Bash(npm test:*)          前缀匹配",
            "Read(//src/**)            相对工作根",
            "Edit(~/.config/app.json)  相对 home",
            "Read(C:/work/app/**)      绝对路径",
            "Write                     该工具全部",
        ],
        "user_rules_path": str(RULE_STORE.user_path) if RULE_STORE is not None else "",
        "notes": [
            "Workspace 边界与权限是应用层强制；文件工具在当前进程内读写，没有 OS 文件系统沙箱。",
            "Bash 子进程在 Windows 上经 srt-win 沙箱；Linux / macOS 后端未实现。",
            "有效工作目录只能由 Host 接口切换；Bash 的 cd 不会持久化，也不会移动写边界。",
            "项目级配置只在 trust=trusted 时采纳，且只能收紧限制。",
            "追加目录与额外写根必须显式授权，不能绕过敏感路径。",
            "工作区文件视图只读，列表/搜索锚定有效工作目录，拒绝路径穿越与符号链接逃逸。",
        ],
    }


@api.get("/workspaces")
def list_workspaces():
    registry = _registry()
    materialized = _materializedSessionIds()
    archived = set(registry.archived_session_ids)
    workspaces = []
    for workspace in registry.describe():
        # 只把有对话内容的会话计入工作区；空身份（新会话未发送）不占数量
        session_ids = [
            session_id
            for session_id in workspace["session_ids"]
            if session_id in materialized and session_id not in archived
        ]
        workspaces.append({**workspace, "session_ids": session_ids})
    return {
        "workspaces": workspaces,
        "archived_session_ids": list(registry.archived_session_ids),
        "pinned_session_ids": list(registry.pinned_session_ids),
        "default_workspace_id": registry.stateSnapshot()["defaultWorkspaceId"],
    }


@api.post("/workspaces")
def create_workspace(req: WorkspaceCreateRequest):
    registry = _registry()
    try:
        record = registry.create(req.path, req.title)
    except workspace.WorkspaceError as error:
        _raise_workspace_error(error)
    workspace_id = registry.id_for_path(record.path)
    return {
        "id": workspace_id,
        "path": record.path,
        "title": record.title,
        "session_ids": list(record.session_ids),
        "status": registry.status(workspace_id),
    }


@api.patch("/workspaces/{workspace_id}")
def rename_workspace(workspace_id: str, req: WorkspaceRenameRequest):
    registry = _registry()
    try:
        record = registry.rename(workspace_id, req.title)
    except workspace.WorkspaceError as error:
        _raise_workspace_error(error)
    return {
        "id": workspace_id,
        "path": record.path,
        "title": record.title,
        "status": registry.status(workspace_id),
    }


@api.delete("/workspaces/{workspace_id}")
def delete_workspace(workspace_id: str):
    registry = _registry()
    deleted = registry.delete(workspace_id)
    if not deleted:
        raise HTTPException(
            status_code=404,
            detail={"error_code": "workspace_not_found", "message": "Unknown workspace."},
        )
    return {"deleted": True, "id": workspace_id}


@api.post("/workspaces/{workspace_id}/insert-before")
def reorder_workspace(workspace_id: str, req: WorkspaceOrderRequest):
    registry = _registry()
    try:
        order = registry.insert_before(workspace_id, req.before_id)
    except workspace.WorkspaceError as error:
        _raise_workspace_error(error)
    return {"workspace_ids": order}


@api.post("/workspaces/{workspace_id}/sessions")
def attach_workspace_session(workspace_id: str, req: WorkspaceSessionRequest):
    _ensure_restored(req.session_id)
    manager = _workspace_manager()
    with _locks[req.session_id]:
        try:
            ctx = manager.bind_session(req.session_id, workspace_id)
        except workspace.WorkspaceError as error:
            _raise_workspace_error(error)
        return {
            "session_id": req.session_id,
            "workspace_id": ctx.workspace_id,
            "cwd": str(ctx.cwd),
            "original_cwd": str(ctx.original_cwd),
        }


@api.post("/sessions/{session_id}/archive")
def archive_session(session_id: str, req: ArchiveSessionRequest | None = None):
    registry = _registry()
    try:
        registry.archive_session(session_id, stop_activity=bool(req and req.stop_activity))
    except workspace.WorkspaceError as error:
        _raise_workspace_error(error)
    return {"session_id": session_id, "archived": True}


@api.post("/sessions/{session_id}/unarchive")
def unarchive_session(session_id: str):
    registry = _registry()
    try:
        registry.unarchive_session(session_id)
    except workspace.WorkspaceError as error:
        _raise_workspace_error(error)
    return {"session_id": session_id, "archived": False}


@api.post("/sessions/{session_id}/pin")
def pin_session(session_id: str):
    registry = _registry()
    try:
        registry.pin_session(session_id)
    except workspace.WorkspaceError as error:
        _raise_workspace_error(error)
    return {"session_id": session_id, "pinned": True}


@api.delete("/sessions/{session_id}/pin")
def unpin_session(session_id: str):
    registry = _registry()
    try:
        registry.unpin_session(session_id)
    except workspace.WorkspaceError as error:
        _raise_workspace_error(error)
    return {"session_id": session_id, "pinned": False}


@api.get("/workspace/{session_id}")
def workspace_detail(session_id: str):
    _ensure_restored(session_id)
    return _workspace_payload(session_id)


@api.post("/workspace/{session_id}/directories")
def workspace_add_directory(session_id: str, req: AddDirectoryRequest):
    _ensure_restored(session_id)
    manager = _workspace_manager()
    with _locks[session_id]:
        try:
            manager.add_directory(session_id, req.path, source=(req.source or "user"))
        except workspace.WorkspaceError as error:
            _raise_workspace_error(error)
        return _workspace_payload(session_id)


@api.delete("/workspace/{session_id}/directories")
def workspace_remove_directory(session_id: str, path: str = Query(min_length=1)):
    _ensure_restored(session_id)
    manager = _workspace_manager()
    with _locks[session_id]:
        try:
            manager.remove_directory(session_id, path)
        except workspace.WorkspaceError as error:
            _raise_workspace_error(error)
        return _workspace_payload(session_id)


@api.post("/workspace/{session_id}/cwd")
def workspace_set_cwd(session_id: str, req: CwdRequest):
    _ensure_restored(session_id)
    manager = _workspace_manager()
    with _locks[session_id]:
        try:
            preview = manager.preview_cwd(session_id, req.path)
        except workspace.WorkspaceError as error:
            _raise_workspace_error(error)
        # 目标项目规则文件损坏时必须在 cwd 落盘前拒绝
        if RULE_STORE is not None:
            try:
                RULE_STORE.validate(preview, session_id=session_id)
            except RuleFileError as error:
                _raise_rule_file_error(error)
        try:
            manager.set_cwd(session_id, req.path)
        except workspace.WorkspaceError as error:
            _raise_workspace_error(error)
        try:
            _reload_rules(session_id, strict=True)  # 新目录的项目规则随 cwd 一起切换
        except RuleFileError as error:
            _raise_rule_file_error(error)
        return _workspace_payload(session_id)


@api.post("/workspace/{session_id}/permissions")
def workspace_permissions(session_id: str, req: WorkspacePermissionsRequest):
    _ensure_restored(session_id)
    manager = _workspace_manager()
    with _locks[session_id]:
        try:
            manager.update_permissions(
                session_id,
                restricted=req.restricted,
                mode=req.mode,
                block_writes_outside=req.blockWritesOutsideWorkingDirectories,
                block_reads_outside=req.blockFileToolReadsOutsideWorkingDirectories,
            )
        except workspace.WorkspaceError as error:
            _raise_workspace_error(error)
        return _workspace_payload(session_id)


@api.post("/workspace/{session_id}/trust")
def workspace_trust(session_id: str, req: TrustRequest):
    _ensure_restored(session_id)
    manager = _workspace_manager()
    with _locks[session_id]:
        try:
            manager.set_trust(session_id, req.status)
        except workspace.WorkspaceError as error:
            _raise_workspace_error(error)
        try:
            _reload_rules(session_id, strict=True)  # 信任状态决定项目配置是否被采纳
        except RuleFileError as error:
            _raise_rule_file_error(error)
        return _workspace_payload(session_id)


@api.post("/workspace/{session_id}/sandbox")
def workspace_sandbox(session_id: str, req: SandboxModeRequest):
    _ensure_restored(session_id)
    manager = _workspace_manager()
    with _locks[session_id]:
        try:
            manager.update_sandbox(session_id, req.mode)
        except workspace.WorkspaceError as error:
            _raise_workspace_error(error)
        return _workspace_payload(session_id)


@api.post("/workspace/{session_id}/writable-roots")
def workspace_add_writable_root(session_id: str, req: WritableRootRequest):
    _ensure_restored(session_id)
    manager = _workspace_manager()
    with _locks[session_id]:
        try:
            manager.add_writable_root(session_id, req.path)
        except workspace.WorkspaceError as error:
            _raise_workspace_error(error)
        return _workspace_payload(session_id)


@api.delete("/workspace/{session_id}/writable-roots")
def workspace_remove_writable_root(session_id: str, path: str = Query(min_length=1)):
    _ensure_restored(session_id)
    manager = _workspace_manager()
    with _locks[session_id]:
        try:
            manager.remove_writable_root(session_id, path)
        except workspace.WorkspaceError as error:
            _raise_workspace_error(error)
        return _workspace_payload(session_id)


# ========== 工作区文件视图（只读） ==========
@api.get("/workspace/{session_id}/files")
def workspace_files(
    request: Request,
    session_id: str,
    path: str | None = Query(default=None, max_length=4096),
    limit: int = Query(default=workspace.MAX_LIST_ENTRIES, ge=1, le=10000),
):
    _requireLocalRequest(request)
    _ensure_restored(session_id)
    manager = _workspace_manager()
    try:
        return workspace.listDirectory(manager, session_id, path, limit=limit)
    except workspace.WorkspaceError as error:
        _raise_workspace_error(error)


@api.get("/workspace/{session_id}/files/tree")
def workspace_files_tree(
    request: Request,
    session_id: str,
    depth: int = Query(default=2, ge=0, le=8),
    limit: int = Query(default=2000, ge=1, le=10000),
):
    _requireLocalRequest(request)
    _ensure_restored(session_id)
    manager = _workspace_manager()
    try:
        return workspace.workspaceTree(manager, session_id, depth=depth, limit=limit)
    except workspace.WorkspaceError as error:
        _raise_workspace_error(error)


@api.get("/workspace/{session_id}/files/read")
def workspace_files_read(
    request: Request,
    session_id: str,
    path: str = Query(min_length=1, max_length=4096),
    offset: int = Query(default=1, ge=1),
    limit: int = Query(default=2000, ge=1, le=10000),
):
    _requireLocalRequest(request)
    _ensure_restored(session_id)
    manager = _workspace_manager()
    try:
        return workspace.readText(manager, session_id, path, offset=offset, limit=limit)
    except workspace.WorkspaceError as error:
        _raise_workspace_error(error)


@api.get("/workspace/{session_id}/files/stat")
def workspace_files_stat(
    request: Request,
    session_id: str,
    path: str = Query(min_length=1, max_length=4096),
):
    _requireLocalRequest(request)
    _ensure_restored(session_id)
    manager = _workspace_manager()
    try:
        return workspace.statFile(manager, session_id, path)
    except workspace.WorkspaceError as error:
        _raise_workspace_error(error)


@api.get("/workspace/{session_id}/files/search")
def workspace_files_search(
    request: Request,
    session_id: str,
    query: str = Query(min_length=1, max_length=500),
    include: str | None = Query(default=None, max_length=200),
    limit: int = Query(default=workspace.MAX_SEARCH_RESULTS, ge=1, le=1000),
    case_sensitive: bool = Query(default=False),
):
    _requireLocalRequest(request)
    _ensure_restored(session_id)
    manager = _workspace_manager()
    try:
        return workspace.search(
            manager,
            session_id,
            query,
            include=include,
            limit=limit,
            case_sensitive=case_sensitive,
        )
    except workspace.WorkspaceError as error:
        _raise_workspace_error(error)


@api.get("/workspace/{session_id}/files/download")
def workspace_files_download(
    request: Request,
    session_id: str,
    path: str = Query(min_length=1, max_length=4096),
):
    _requireLocalRequest(request)
    _ensure_restored(session_id)
    manager = _workspace_manager()
    try:
        target = workspace.downloadTarget(manager, session_id, path)
    except workspace.WorkspaceError as error:
        _raise_workspace_error(error)
    return FileResponse(target, filename=target.name, media_type="application/octet-stream")


def _requireLocalRequest(request: Request) -> None:
    host = (request.client.host if request.client else "") or ""
    if host in ("127.0.0.1", "::1", "localhost", "testclient"):
        return
    raise HTTPException(
        status_code=403,
        detail={"error_code": "local_only", "message": "Directory browsing is local-only."},
    )


@api.get("/fs/list")
def fs_list(
    request: Request,
    path: str | None = Query(default=None, max_length=4096),
):
    """Host 目录选择器：只列目录，只允许本地前端调用。"""
    _requireLocalRequest(request)
    registry = WORKSPACES
    extra = [item["path"] for item in registry.describe()] if registry is not None else []
    try:
        return workspace.directoryListing(path, extra_roots=extra)
    except workspace.WorkspaceError as error:
        _raise_workspace_error(error)


@api.get("/workspace/{session_id}/audit")
def workspace_audit(session_id: str, limit: int = Query(default=50, ge=1, le=500)):
    _ensure_restored(session_id)
    return {"session_id": session_id, "events": workspace.readWorkspaceAudit(session_id, limit)}


# ========== 前端页面 ==========
@api.get("/", include_in_schema=False)
def index_page():
    return FileResponse(WEB_DIR / "index.html")


api.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
