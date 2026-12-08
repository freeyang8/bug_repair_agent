# bug_repair_agent

> 本地 Coding Agent：LangGraph 编排 15 类工具与 3 类子代理，6 档权限策略管控每一次工具调用，命令在沙箱内执行，CLI 与 Web 双入口。

[![Tests](https://github.com/freeyang8/bug_repair_agent/actions/workflows/tests.yml/badge.svg)](https://github.com/freeyang8/bug_repair_agent/actions/workflows/tests.yml)
[![Python](https://img.shields.io/badge/python-3.12-blue)](https://www.python.org/downloads/)

<p align="center">
  <img src="docs/images/ui-chat.png" width="820" alt="Web 界面">
</p>

<p align="center">
  <img src="docs/images/ui-cost-panel.png" width="820" alt="上下文与成本面板">
</p>

## ✨ 功能特性

- **15 类内置工具** — Bash / Read / Write / Edit / Glob / Grep / NotebookEdit / Task / TaskCreate / TaskGet / TaskList / TaskOutput / TaskStop / TaskUpdate / TodoWrite，全部走同一条调度流水线
- **七段工具调度** — 解析 → Schema 校验 → 输入校验 → 权限 → Hook → 执行 → 结果映射 → Transcript，权限、审计、截断在一处收口，新增工具自动继承
- **6 档权限模式** — `default` / `acceptEdits` / `plan` / `dontAsk` / `auto` / `bypassPermissions`，配合 `Bash(pytest:*)` 这类规则语法做细粒度放行
- **3 类子代理** — `explore`（只读检索）、`plan`（只读出计划）、`general-purpose`（全工具、可嵌套），各自独立 transcript 与消息序列，嵌套深度上限 2
- **沙箱执行** — 基于 `@anthropic-ai/sandbox-runtime`，Windows 后端叠加 WFP 出口围栏、受限写令牌与显式 NTFS ACL，支持 `off` / `available` / `required` 三档
- **上下文自动压缩** — 窗口预留 13k 余量触发压缩，microcompact + 摘要（上限 4096 token），长程任务不会撞窗口
- **Token 双账本** — 上下文占用与计费分开核算（14 类分类 + API Usage 锚点），本地估算值从不进入成本账本
- **三层日志 + 可选链路追踪** — Transcript / Debug Log / Error Log 落本地；配置 Langfuse 密钥后每轮对话生成可聚合的 trace

## 🚀 快速开始

### 前置要求

- **Python 3.12**
- **DeepSeek API Key** — [获取地址](https://platform.deepseek.com/)
- **Node.js 18+**（可选）— 仅沙箱功能需要，不装则沙箱不可用，其余功能正常

### 第 1 步 · 安装依赖

```bash
git clone https://github.com/freeyang8/bug_repair_agent.git
cd bug_repair_agent
```

```bash
# Windows
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

```bash
# macOS / Linux
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 第 2 步 · 配置密钥

```bash
# Windows
copy .env.example .env
```

```bash
# macOS / Linux
cp .env.example .env
```

编辑 `.env`，填入你的密钥：

```dotenv
DEEPSEEK_API_KEY=sk-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx

# 以下为可选：配置后开启 Langfuse 链路追踪
# LANGFUSE_PUBLIC_KEY=pk-lf-xxx
# LANGFUSE_SECRET_KEY=sk-lf-xxx
# LANGFUSE_BASE_URL=https://us.cloud.langfuse.com
```

### 第 3 步 · 启动

```bash
python run.py
```

打开 <http://127.0.0.1:8000> 即可对话。

```bash
# 换端口 / 指定工作目录 / 只允许工作区内读写
python run.py --port 8123 --cwd /path/to/your/repo --restricted
```

### 验证安装

按第 2 步配好 `.env` 后，直接跑：

```bash
.venv\Scripts\python.exe -m pytest -q
```

没有真实 Key 时，用 dummy 也能跑完整套件：

```bash
# PowerShell
$env:DEEPSEEK_API_KEY="dummy"; .venv\Scripts\python.exe -m pytest -q
```

```bash
# Git Bash / macOS / Linux
DEEPSEEK_API_KEY=dummy .venv/Scripts/python.exe -m pytest -q
```

预期输出：`1095 passed, 9 skipped`（9 条为符号链接相关用例，环境不支持时跳过）。

### 可选 · 启用沙箱

```bash
mkdir .sandbox-runtime && cd .sandbox-runtime
npm init -y
npm install @anthropic-ai/sandbox-runtime
```

装好后 `python run.py` 会自动探测，`GET /workspace/capabilities` 里能看到 `sandbox.available` 变为 `true`。

## 📖 使用

### 命令行常用参数

```bash
python run.py --help
```

| 参数 | 说明 |
|---|---|
| `--cwd PATH` | 初始工作目录（默认项目根目录） |
| `--add-dir PATH` | 追加工作目录，可重复 |
| `--restricted` | 只允许工作目录内读写 |
| `--permission-mode MODE` | 权限模式，默认 `acceptEdits` |
| `--allow 'Bash(pytest:*)'` | 允许规则，可重复 |
| `--ask 'Bash(git push:*)'` | 询问规则，可重复 |
| `--deny 'Bash(rm:*)'` | 拒绝规则，可重复 |
| `--trust trusted` | 只有 trusted 才采纳项目级配置与 Hooks |

### 权限模式

| 模式 | 行为 |
|---|---|
| `default` | 按规则逐项询问 |
| `acceptEdits` | 文件编辑自动放行，命令仍按规则 |
| `plan` | 只读，任何写入都拒绝 |
| `dontAsk` | 不询问，未明确允许的一律拒绝 |
| `auto` | 由分类器判断，拿不准时 fail-closed |
| `bypassPermissions` | 全部放行（需额外开关） |

## 🏗 架构

```
FastAPI (39 个 REST 接口) ── Web UI / CLI
        │
   LangGraph StateGraph ── 主代理（唯一持有状态与 checkpointer）
        │                        │
        │                        └── Task 工具 → 3 类子代理（独立上下文）
        │
   ToolDispatcher ── 七段流水线（权限 / Hook / 审计 / 截断）
        │
   Shell Runtime ── 进程树管理 + sandbox-runtime
```

| 模块 | 职责 |
|---|---|
| `agent_graph.py` | LangGraph 图定义、节点与路由 |
| `agent_loop.py` | 模型初始化、系统提示、装配 |
| `tool_runtime/` | 工具注册、调度、权限、Hook、审批 |
| `shell_runtime/` | 进程管理、输出管线、沙箱策略 |
| `subagent_runtime/` | 子代理类型注册、执行器、后台任务 |
| `compaction/` | 上下文压缩（边界、摘要、微压缩） |
| `token_management/` | Token 估算、上下文分类账本、成本 |
| `agent_logging/` | 三层日志、脱敏、遥测、Langfuse |
| `workspace/` | 工作区边界、文件状态、敏感路径 |
| `web/` | 原生 HTML/CSS/JS 前端（无框架、无构建） |

## 📁 项目结构

```
bug_repair_agent/
├── server.py              # FastAPI 应用与 39 个接口
├── run.py                 # CLI 入口（参数解析 + 启动 uvicorn）
├── agent_graph.py         # LangGraph 图
├── agent_loop.py          # 模型与工具装配
├── tool_runtime/          # 工具运行时
├── shell_runtime/         # Shell 与沙箱
├── subagent_runtime/      # 子代理
├── compaction/            # 上下文压缩
├── token_management/      # Token 与成本
├── agent_logging/         # 日志与遥测
├── workspace/             # 工作区
├── web/                   # 前端
├── evaluation/            # DeepEval 场景 + SWE-bench 适配
├── tests/                 # 1095 条用例
├── scripts/               # 契约检查、指标对比、评估脚本
└── docs/openapi.json      # 接口契约快照
```

## 📊 评估

能力验证用 SWE-bench_Lite 十例批次（seaborn / flask / pylint 三仓库），判分交给官方 harness：

| 批次 | resolved | empty patch |
|---|---|---|
| 子代理派发（无重试） | 2/10 | 8 |
| 子代理派发 + 失败重试 | **8/10** | **0** |

另有 6 条 DeepEval 场景（`GEval` + `ToolCorrectnessMetric`，裁判温度 0）守工具调用正确性。

## ⚠️ 已知限制

- **Windows 沙箱仍是 alpha** — 机制为 WFP 出口围栏 + 受限写令牌 + NTFS ACL，只在 NTFS 卷上成立；且沙箱只包裹 Bash 子进程，主进程与 Read/Write/Edit 不在沙箱内
- **单机运行** — 会话存 JSON 文件，无数据库，并发上限受文件锁限制
- **无覆盖率门禁** — `pytest-cov` 已装但未接入 CI 阈值
- **未声明许可证** — 仓库暂无 LICENSE 文件，默认保留所有权利

## 🤝 参与贡献

一个任务 = 一个分支 = 一次 PR，`main` 上永远保持测试全绿。提交前请确认：

```bash
.venv\Scripts\python.exe -m pytest -q
.venv\Scripts\python.exe scripts/api_contract.py
```
