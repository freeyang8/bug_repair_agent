# 执行计划：HTTP 接口 + 会话状态管理（JSON 持久化）+ 跨域配置

> 本文档供执行 AI 使用。请按顺序执行，每个任务末尾的「验证」通过后再进入下一任务。
> 执行环境：Windows + PowerShell 5（注意：PS5 不支持 `&&`，命令请逐条执行）。

---

## 0. 背景与已核实事实（交接信息，直接采信，不必重新排查）

- 项目根目录：`e:\Download\temp\bug_repair_agent`
- 虚拟环境已就绪，Python 3.12。所有 python/pip 命令一律用绝对路径：
  `& e:/Download/temp/bug_repair_agent/.venv/Scripts/python.exe`
- 已安装（版本已核实）：langchain 1.5.0、langchain-core 1.8.1、langgraph 1.2.22、langchain-deepseek 1.2.0、langchain-openai 1.8.0、openai 3.51.0、python-dotenv、requests、pyyaml
- 尚未安装：fastapi、uvicorn
- `.env` 已存在且含 `DEEPSEEK_API_KEY`（格式为 `KEY = "sk-..."`，带空格和引号，python-dotenv 可正常解析；**不要改动、不要输出该文件内容**）
- `agent_loop.py` 现状：最小 ReAct 图（thought → tools → thought 循环）已可单次 invoke 跑通；`builder.compile()` 无 checkpointer；模块顶层第 60 行有 `print(app.get_graph().draw_mermaid())`（import 时会打印，需移位）；第 1 行 `import os` 未使用
- 用户明确要求：**会话记录以 JSON 文件保存**（不用 SQLite）
- langgraph 1.2.22 没有官方 JSON checkpointer，也没有 `REMOVE_ALL_MESSAGES` 常量（已核实源码）。因此本方案采用：**InMemorySaver 作运行时状态 + 每轮请求后导出 JSON + 进程重启后按需恢复**；清空会话用逐条 `RemoveMessage`
- 已核实本版本可用 API：`langgraph.checkpoint.memory.InMemorySaver`、`CompiledStateGraph.get_state/update_state`、`langchain_core.messages.RemoveMessage`

## 1. 验收标准（全部实测通过才算完成）

- [ ] `POST /chat` 同一 session_id 连续两轮，第二轮能记住第一轮的信息（记忆生效）
- [ ] 每轮对话后 `sessions/{session_id}.json` 生成且为合法 JSON
- [ ] **重启服务进程后**，同一 session_id 再问，记忆仍在（JSON 恢复生效）
- [ ] `GET /history/{session_id}` 返回该会话全部消息
- [ ] `DELETE /session/{session_id}` 后该会话重新开始（history 为空、JSON 文件删除）
- [ ] 带任意 `Origin` 头的请求，响应含 `Access-Control-Allow-Origin`
- [ ] `agent_loop.py` 直接 `python` 运行仍可本地单次测试（不破坏原功能）

## 2. 硬性约束

- **不得改动**图的拓扑结构、工具定义、SYSTEM_PROMPT（thought/tools/条件边一律不动）
- 只做本计划列出的修改；不顺手重构、不加无关功能
- 单 worker 运行（InMemorySaver 不跨进程共享）

---

## P0 任务 1：安装依赖

```powershell
& e:/Download/temp/bug_repair_agent/.venv/Scripts/python.exe -m pip install fastapi "uvicorn[standard]"
```

验证：

```powershell
& e:/Download/temp/bug_repair_agent/.venv/Scripts/python.exe -m pip show fastapi
& e:/Download/temp/bug_repair_agent/.venv/Scripts/python.exe -m pip show uvicorn
```

## P0 任务 2：修改 agent_loop.py（仅 3 处）

1. 删除第 1 行 `import os`（未使用）
2. 在 import 区（`from langchain.chat_models import init_chat_model` 附近）新增：

```python
from langgraph.checkpoint.memory import InMemorySaver
```

3. 第 59 行 `app = builder.compile()` 改为：

```python
app = builder.compile(checkpointer=InMemorySaver())
```

4. 把第 60 行 `print(app.get_graph().draw_mermaid())` 从模块顶层移入 `if __name__ == "__main__":` 块首行（避免 server.py import 时打印 Mermaid 文本）

注意：`if __name__ == "__main__":` 里的单次 invoke 测试**保留**，用于本地验证图本身仍能跑通。

## P0 任务 3：新建 session_store.py（完整代码，原样创建）

```python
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
```

验证（序列化往返自检，cwd 为项目根目录）：

```powershell
& e:/Download/temp/bug_repair_agent/.venv/Scripts/python.exe -c "from langchain_core.messages import HumanMessage, ToolMessage; import session_store; session_store.save_messages('selftest', [HumanMessage(content='hi'), ToolMessage(content='ok', tool_call_id='x')]); back = session_store.load_messages('selftest'); assert [m.content for m in back] == ['hi', 'ok'], back; print('round-trip OK')"
```

**若往返自检失败**（`model_dump()` 字段与构造器不兼容导致报错）：改用最小字段集序列化——保存时只取 `type/content/id/name/tool_call_id/tool_calls`，恢复时只传这些字段。先报告差异再改。

## P0 任务 4：新建 server.py（完整代码，原样创建）

```python
"""FastAPI 服务层：HTTP 接口 + 会话状态管理 + 跨域配置"""
import threading
from collections import defaultdict

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

import session_store
from agent_loop import app as agent  # 导入即完成 load_dotenv + 编译图，仅一次

api = FastAPI(title="ReAct Agent API")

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
    msgs = session_store.load_messages(session_id)
    if msgs:
        agent.update_state(_config(session_id), {"messages": msgs})


class ChatRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=64)
    message: str = Field(min_length=1)


@api.post("/chat")
def chat(req: ChatRequest):
    _ensure_restored(req.session_id)
    with _locks[req.session_id]:  # 同一会话串行执行，防状态互相覆盖
        result = agent.invoke(
            {"messages": [("user", req.message)]},
            _config(req.session_id),
        )
    messages = result["messages"]
    session_store.save_messages(req.session_id, messages)  # 每轮落盘
    return {"session_id": req.session_id, "reply": messages[-1].content}


@api.get("/history/{session_id}")
def history(session_id: str):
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
    return {"session_id": session_id, "cleared": True}
```

## P0 任务 5：启动与逐项验证

启动（专用终端，cwd 必须是项目根目录；不要用 `--reload` 验证持久化场景）：

```powershell
cd e:\Download\temp\bug_repair_agent
& .venv\Scripts\python.exe -m uvicorn server:api --host 127.0.0.1 --port 8000
```

另开一个终端做验证。**中文 body 必须转 UTF-8 字节**（PowerShell 直接传字符串会乱码）：

```powershell
# ① 记忆验证（第一轮）
$b = [System.Text.Encoding]::UTF8.GetBytes('{"session_id":"t1","message":"我叫小明，请记住我的名字"}')
Invoke-RestMethod -Uri http://127.0.0.1:8000/chat -Method Post -ContentType "application/json; charset=utf-8" -Body $b

# ② 记忆验证（第二轮，回答必须包含"小明"）
$b = [System.Text.Encoding]::UTF8.GetBytes('{"session_id":"t1","message":"我叫什么名字？"}')
Invoke-RestMethod -Uri http://127.0.0.1:8000/chat -Method Post -ContentType "application/json; charset=utf-8" -Body $b

# ③ JSON 落盘验证（文件存在且为合法 JSON）
Get-Content e:\Download\temp\bug_repair_agent\sessions\t1.json -Raw

# ④ history 验证
Invoke-RestMethod -Uri http://127.0.0.1:8000/history/t1

# ⑤ 持久化验证：Ctrl+C 停掉服务 → 重新启动 → 再问一次
$b = [System.Text.Encoding]::UTF8.GetBytes('{"session_id":"t1","message":"我叫什么名字？"}')
Invoke-RestMethod -Uri http://127.0.0.1:8000/chat -Method Post -ContentType "application/json; charset=utf-8" -Body $b

# ⑥ 重置验证
Invoke-RestMethod -Uri http://127.0.0.1:8000/session/t1 -Method Delete
Invoke-RestMethod -Uri http://127.0.0.1:8000/history/t1   # messages 应为空

# ⑦ CORS 验证（预检请求，响应头应含 Access-Control-Allow-Origin: *）
Invoke-WebRequest -Uri http://127.0.0.1:8000/chat -Method Options -Headers @{ "Origin"="http://localhost:5500"; "Access-Control-Request-Method"="POST" } | Select-Object -ExpandProperty Headers
```

本地脚本仍可用（图本身未被破坏）：

```powershell
& e:/Download/temp/bug_repair_agent/.venv/Scripts/python.exe e:/Download/temp/bug_repair_agent/agent_loop.py
```

## 收尾：.gitignore（项目尚无，建议创建）

```gitignore
.venv/
.env
sessions/
__pycache__/
```

---

## 已知坑位（执行 AI 必读）

1. PowerShell 5 不支持 `&&`；`Invoke-RestMethod` 传中文必须 `[System.Text.Encoding]::UTF8.GetBytes()`，否则后端收到乱码
2. `--reload` / 多 worker 会让 InMemorySaver 失忆，但本方案的 JSON 恢复机制会自动兜底（重启后首次请求即恢复）；验收测试请用单 worker、无 reload
3. 同一 session 并发请求已用 per-session 锁串行化；跨 session 天然并发安全
4. `recursion_limit` 默认 25（单次 invoke 内的节点跳转上限）；模型反复调工具可能触发 `GraphRecursionError`，属预期行为，不是本计划的 bug
5. `.env` 中密钥绝对不能写入任何代码、日志或 git；验证输出里若出现 `sk-` 开头字符串视为泄漏，立即提醒用户
6. 前端只需保存 `session_id`（UUID 即可），每轮只发新消息，历史由服务端托管；不要让前端回传全量历史（会丢 tool_calls/ToolMessage 结构导致模型答非所问）

## 后续阶段（本次不做，除非用户追加要求）

- P1：SSE 流式输出（`app.astream(..., stream_mode="messages")` + EventSource）
- P1：工具执行前人工审批（`interrupt_before=["tools"]`，依赖已就绪的 checkpointer）
- P2：上下文裁剪（用户日志明确「暂不考虑」）
