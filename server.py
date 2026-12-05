"""FastAPI 服务层：HTTP 接口 + 会话状态管理 + 跨域配置 + 前端页面

工作空间在这里装配：一个会话一个 Workspace Context，
由 WorkspaceManager 持有，工具通过 ToolContext 拿到副本。
"""
import json
import os
import threading
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Query, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import agent_logging
import compaction
import session_store
import token_management as tm
import workspace
from agent_loop import SYSTEM_PROMPT, TOOLS, TOOL_RUNTIME, app as agent, llm as agent_llm  # 导入即完成 load_dotenv + 编译图，仅一次
from tool_runtime import PERMISSION_MODES, configureAutoClassifier, getAutoClassifier
from tool_runtime.approval import ApprovalBroker, ApprovalError
from tool_runtime.rule_store import RULE_SOURCES, RuleFileError, RuleStore, cliRulesFromEnv

MODEL_NAME = "deepseek:deepseek-flash"  # 与 agent_loop.py 的 init_chat_model 参数保持一致
WEB_DIR = Path(__file__).resolve().parent / "web"

# 会话级工作空间管理器：lifespan 里创建，进程内唯一
WORKSPACE: workspace.WorkspaceManager | None = None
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
    global WORKSPACE, RULE_STORE, APPROVALS
    agent_logging.startup(model=MODEL_NAME)
    WORKSPACE = workspace.WorkspaceManager(**workspace.defaultsFromEnv(WEB_DIR.parent))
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
        TOOL_RUNTIME.workspace_manager = None
        TOOL_RUNTIME.rule_store = None
        TOOL_RUNTIME.dispatcher.approval = None
        from agent_loop import (
            setShellNotificationProvider,
            setSubagentNotificationProvider,
            setWorkspacePromptProvider,
        )

        setWorkspacePromptProvider(None)
        setShellNotificationProvider(None)
        setSubagentNotificationProvider(None)
        WORKSPACE = None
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
    # 先取消挂起的审批：/chat 可能正持有会话锁等裁决，先放行它才能拿到锁
    if APPROVALS is not None:
        APPROVALS.clear_session(session_id)
    with _locks[session_id]:
        session_store.clear_session(session_id)  # 删 JSON 文件
        agent.checkpointer.delete_thread(session_id)  # 清内存 checkpoint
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
}


def _workspace_manager() -> workspace.WorkspaceManager:
    if WORKSPACE is None:
        raise HTTPException(status_code=503, detail={"error_code": "workspace_unavailable", "message": "Workspace 未初始化"})
    return WORKSPACE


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
        "bypass_allowed": workspace.bypassAllowed(),
        "trust_statuses": list(workspace.TRUST_STATUSES),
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
            "Workspace 边界与权限是应用层强制；当前平台没有可用的文件系统沙箱。",
            "项目级配置只在 trust=trusted 时采纳，且只能收紧限制。",
            "追加目录必须显式授权，不能通过它绕过敏感路径。",
            "项目层与 localSettings 只收 ask/deny；allow 一律忽略。",
        ],
    }


@api.get("/workspace/{session_id}")
def workspace_detail(session_id: str):
    _ensure_restored(session_id)
    return _workspace_payload(session_id)


@api.post("/workspace/{session_id}/directories")
def workspace_add_directory(session_id: str, req: AddDirectoryRequest):
    _ensure_restored(session_id)
    manager = _workspace_manager()
    try:
        manager.add_directory(session_id, req.path, source=(req.source or "user"))
    except workspace.WorkspaceError as error:
        _raise_workspace_error(error)
    return _workspace_payload(session_id)


@api.delete("/workspace/{session_id}/directories")
def workspace_remove_directory(session_id: str, path: str = Query(min_length=1)):
    _ensure_restored(session_id)
    manager = _workspace_manager()
    try:
        manager.remove_directory(session_id, path)
    except workspace.WorkspaceError as error:
        _raise_workspace_error(error)
    return _workspace_payload(session_id)


@api.post("/workspace/{session_id}/cwd")
def workspace_set_cwd(session_id: str, req: CwdRequest):
    _ensure_restored(session_id)
    manager = _workspace_manager()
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
    try:
        manager.set_trust(session_id, req.status)
    except workspace.WorkspaceError as error:
        _raise_workspace_error(error)
    try:
        _reload_rules(session_id, strict=True)  # 信任状态决定项目配置是否被采纳
    except RuleFileError as error:
        _raise_rule_file_error(error)
    return _workspace_payload(session_id)


@api.get("/workspace/{session_id}/audit")
def workspace_audit(session_id: str, limit: int = Query(default=50, ge=1, le=500)):
    _ensure_restored(session_id)
    return {"session_id": session_id, "events": workspace.readWorkspaceAudit(session_id, limit)}


# ========== 前端页面 ==========
@api.get("/", include_in_schema=False)
def index_page():
    return FileResponse(WEB_DIR / "index.html")


api.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
