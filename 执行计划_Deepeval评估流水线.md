# 执行计划：DeepEval 评估接进 GitHub Actions（CI 质量门禁）

> 本文档供执行 AI 使用。请按顺序执行，每个任务末尾的「验证」通过后再进入下一任务。
> 执行环境：Windows + PowerShell 5（PS5 不支持 `&&`，命令逐条执行）。
> 所有 python/pip 命令一律用绝对路径：`& e:/Download/temp/bug_repair_agent/.venv/Scripts/python.exe`
> 运行任何会输出中文的 python 命令前先执行：`$env:PYTHONIOENCODING = "utf-8"`
> **全程遵守 `AGENTS.md`：只在分支上提交，不合并、不 push 到 main，小步提交。**

---

## 0. 背景与已核实事实（交接信息，直接采信，不必重新排查）

**仓库现状（2026-12-01 实测）**

- 远程：`https://github.com/freeyang8/bug_repair_agent.git`（GitHub）。`.gitattributes` 已统一 LF（`* text=auto eol=lf`）
- 当前在 `feat/tool-runtime` 分支（工作区干净），**领先 main 14 个提交、尚未合并**；main 的 `agent_loop.py` 还是旧的 `tool1`/`tool2`，`feat/tool-runtime` 上才是 `Read`/`Write`/`Edit`
- **`.github/` 不存在：目前没有任何 CI**
- 本地基线：`pytest -q` = **432 passed, 2 skipped**（跳过的 2 个是符号链接用例：`tests/test_tool_paths.py:98`、`tests/test_tool_permissions.py:100`，**本机因无符号链接权限从未真正跑过**）
- `.env` 只有 `DEEPSEEK_API_KEY`；venv 里 66 个包，**`deepeval` 未安装**；PyPI 上 deepeval 最新 **4.3.6**
- 现有工具：`Read` / `Write` / `Edit`（`agent_loop.TOOLS`）；`agent_loop.py` 里 `build_default_runtime(cwd=Path(__file__).resolve().parent)`——**工具的工作目录就是项目根**，评估时文件操作会落在仓库内，必须用独立子目录隔离（见 4.4）
- `server.py` 静态托管 `web/`（`tests/test_server_ui.py` 用 TestClient 覆盖，不联网）

**⚠️ 阻断性问题：main 现在克隆下来跑不起来**

`git ls-files agent_logging` 为空——`.gitignore` 把 `agent_logging/`（**日志系统的源码包**）当成了运行时产物忽略掉了，`AGENTS.md` 的「绝不入库」清单也照抄了这个错误。后果：全新 clone 缺 `agent_logging`，`tests/conftest.py` 第一步 `import agent_logging` 就崩，432 个测试一个都跑不了；仓库里也没有 `requirements*.txt`。**CI 的第一个任务必须是把这个修掉，否则一切流水线都是空中楼阁。**

**DeepEval 现状（官方文档，2026-12-01 查证）**

- DeepSeek 是 deepeval 的一等裁判模型：`from deepeval.models import DeepSeekModel`，`DeepSeekModel(model="deepseek-chat", temperature=0)`（`api_key` 缺省读环境变量 `DEEPSEEK_API_KEY`）；也可 CLI `deepeval set-deepseek` / 环境变量 `USE_DEEPSEEK_MODEL=1`。本计划用代码里显式构造（本地与 CI 行为一致）
- `deepeval test run <文件或目录>` 底层就是 `pytest.main(...)` 注入 `-p deepeval` 插件；**非零退出码透传**，天然适合 CI
- `LLMTestCase(input, actual_output, expected_output, tools_called=[ToolCall(name=..., arguments=...)], expected_tools=[...], flaky=True)`；`ToolCorrectnessMetric`（默认工具名匹配；可选 `should_consider_ordering` / `should_exact_match` / `evaluation_params=[ToolCallParams.INPUT_PARAMETERS]` / `threshold` / `include_reason` / `model`）
- `GEval(name, criteria, evaluation_params=[SingleTurnParams.ACTUAL_OUTPUT, SingleTurnParams.EXPECTED_OUTPUT], threshold=..., model=...)`；`AnswerRelevancyMetric(threshold=..., model=...)`
- 官方建议**整套不超过 5 个指标**（2-3 个通用 + 1-2 个自定义）；`LLMTestCase(flaky=True)` 的用例失败时只警告不挂 CI
- **不需要 Confident AI 账号**：`deepeval login` 只影响结果上传，`deepeval test run` 不登录也能跑。遥测用 `DEEPEVAL_TELEMETRY_OPT_OUT=1` 关闭
- deepeval 会在 import 时自动加载 `.env` / `.env.local`（进程环境变量优先），CI 里用 `DEEPEVAL_DISABLE_DOTENV=1` 关掉
- 快速套件（432 个测试）**从不联网**：构造 `ChatDeepSeek` 不发请求，只要环境里有个 `DEEPSEEK_API_KEY`（哪怕是假的）就能 import。所以快速门禁**不需要真密钥**，fork 的 PR 也能跑

## 1. 已替用户做的决策（执行时照此实现；用户如要改，每条都只需改一处）

| # | 决策 | 原因 | 改回方式 |
|---|---|---|---|
| D1 | **修掉 `agent_logging/` 被忽略的错误**：`.gitignore` 删掉该行，源码入库，`AGENTS.md` 的「绝不入库」清单同步改为 `sessions/`、`.screenshots/`、`eval_workspace/` 等 | 不修则全新 clone 必挂，CI 无从谈起 | 改回 `.gitignore` + `AGENTS.md` |
| D2 | 新增 `requirements.txt`（运行依赖，钉版本）与 `requirements-dev.txt`（`-r requirements.txt` + `pytest==9.2.0` + `deepeval==4.3.6`） | CI 要可复现安装；没有它 `cache: pip` 也不可用 | — |
| D3 | **两个门禁分开**：`Tests`（快速、免费、每次 push + PR 都跑）与 `DeepEval Evaluation`（花钱、**只在 PR 到 main 和手动触发时跑**，与用户材料里的成本建议一致） | 裁判有成本与随机性 | 改两个 yml 的 `on:` |
| D4 | 快速门禁用**假密钥**（`DEEPSEEK_API_KEY: ci-dummy-not-real`）而不是 secret：构造模型对象不发请求 | fork 的 PR 拿不到 secrets；快速套件本就不联网 | 改 `tests.yml` 一行 |
| D5 | 评估目录为 `evaluation/`，文件名一律 `eval_*.py`（**不叫 `test_*`**）——`pytest -q` 永远不收集它，432 基线不被污染；`deepeval test run evaluation/eval_agent.py` 显式传文件则照常收集 | 不需要改任何 pytest 配置 | — |
| D6 | 评估**直接调 `agent_loop.app.invoke`**（进程内），不起 uvicorn、不走 HTTP；裁判与被评模型都是 `deepseek-chat`（裁判 `temperature=0`） | 少一层部署；只有这一个密钥 | — |
| D7 | 评估的文件操作统一落在 `eval_workspace/` 子目录（工具根 = 项目根，改不了）：场景里写明相对路径、用例结束删目录、目录加进 `.gitignore`；CI 的检出本来就是一次性副本 | 防止评估误伤仓库真实文件 | — |
| D8 | 场景 6 个、每个 2 个指标（ToolCorrectness + GEval）；一次 PR ≈ 8 次被评调用 + ≤12 次裁判调用，DeepSeek 价格下**每次 PR 成本不足一分钱**；另加 `timeout-minutes`、`concurrency` 取消旧跑、fork PR 跳过 | 官方建议 ≤5 指标；成本护栏 | 改 `scenarios.py` |
| D9 | 边缘用例（模型可能多调一次 Read 之类）用 `flaky=True`，失败只告警不挂门禁 | LLM 评估的非确定性 | 改场景表 |
| D10 | 日志根目录在评估 job 里指到 `${{ runner.temp }}/agent_home`，别往 runner 家目录写日志 | 保持 runner 干净 | 改 yml 一行 |
| D11 | 评估计划文件本身（本文档）随分支第一个 docs commit 入库，与仓库里其余 4 份执行计划一致 | 仓库惯例 | — |

## 2. 验收标准（全部通过才算完成）

- [ ] 分支 `feat/deepeval-ci` 上小步提交，`git status` 干净；**没有合并、没有直接提交/推送 main**
- [ ] 全新检出冒烟：`git worktree` 检出到临时目录 → `pip install -r requirements-dev.txt` → 假密钥下 `python -m pytest -q` **0 failed**（跳过数 ≤ 2）
- [ ] 本地基线不变：项目目录里 `pytest -q` 仍是 **432 passed, 2 skipped**，`evaluation/` 不被收集
- [ ] `deepeval test run evaluation/eval_agent.py` 本地跑：6 个场景全过（允许 flaky 警告），非零退出码语义正确
- [ ] GitHub Actions：`Tests` 在分支 push 上绿（Linux 上 2 个符号链接用例首次真实执行，若失败按坑位 5 处理）；`DeepEval Evaluation` 在 PR / 手动触发下绿
- [ ] 所有新文件已提交：`agent_logging/*`（源码）、`requirements*.txt`、`evaluation/*`、`.github/workflows/{tests,evaluation}.yml`、`.gitignore`、`AGENTS.md` 修订
- [ ] 密钥从未入库：`git grep -n "sk-" -- . ':!执行计划*'` 无真实密钥；`.env` 仍被忽略
- [ ] PR 建好、描述完整；**合并留给用户**；用户侧两件手动事项（secret、分支保护）写入 PR 描述

## 3. 硬性约束（AGENTS.md 逐条落实）

- 起点：`git status` 干净 → `git switch main` → `git pull --ff-only` → `git switch -c feat/deepeval-ci`。**若 main 还没合并 `feat/tool-runtime`（本计划编写时尚未合并），停下来问用户**：先合并 tool-runtime（推荐），还是明确允许从 `feat/tool-runtime` 上叠分支
- 每个任务 = 一个或多个独立 commit（`feat:` / `chore:` / `docs:` / `test:` 前缀），不攒大提交；**不 merge、不 push main**
- 不改：`agent_loop.py`、`session_store.py`、`server.py`、`tool_runtime/*`、`agent_logging/*`、`compaction/*`、`token_management/*`、`tests/*` 的任何现有行为；432/2 基线不动
- 禁止 `git add -A` / `git add .` / `git commit -am`；只 add 具体文件
- 真实密钥绝不写进代码、workflow、日志、输出；本地跑评估用 `.env` 里的密钥，CI 用 GitHub secret
- 不为评估引入服务器部署改动（进程内调用）

## 4. 总体设计

### 4.1 目标文件树（新增部分）

```
.github/workflows/tests.yml        快速门禁（每次 push + PR）
.github/workflows/evaluation.yml   DeepEval 门禁（PR + 手动）
requirements.txt                   运行依赖（钉版本）
requirements-dev.txt               评估与测试依赖
evaluation/
  judges.py                        裁判模型构造（DeepSeekModel）
  harness.py                       调 agent、收轨迹、建 LLMTestCase、eval_workspace 管理
  scenarios.py                     6 个场景（输入 / 期望输出 / 期望工具 / 预置文件）
  eval_agent.py                    deepeval 入口（assert_test；文件名不含 test_）
eval_workspace/                    运行时产物（.gitignore 忽略）
```

### 4.2 依赖清单（任务 1 生成，以 worktree 冒烟为准）

`requirements.txt`（从 venv 钉版本，起步集合）：

```
fastapi==0.165.0
uvicorn==0.54.0
langchain==1.5.0
langchain-deepseek==1.2.0
langchain-core==1.8.1
langgraph==1.2.22
langgraph-prebuilt==1.1.2
langgraph-checkpoint==4.3.2
python-dotenv==1.2.4
pydantic==2.14.3
openai==3.51.0
anthropic==2.14.0
requests==2.34.2
```

`requirements-dev.txt`：

```
-r requirements.txt
pytest==9.2.0
deepeval==4.3.6
```

worktree 冒烟缺什么补什么（钉成 venv 里的实际版本），改完重跑冒烟。

### 4.3 两个工作流（任务 5 全文照抄，只换不了几处）

`.github/workflows/tests.yml`：

```yaml
name: Tests

on:
  push:
  pull_request:

concurrency:
  group: tests-${{ github.ref }}
  cancel-in-progress: true

jobs:
  pytest:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    env:
      # 快速套件不联网；构造 ChatDeepSeek 只需要"有个 key"。假密钥让 fork PR 也能跑
      DEEPSEEK_API_KEY: ci-dummy-not-a-real-key
      PYTHONIOENCODING: utf-8
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
          cache: pip
      - name: Install dependencies
        run: pip install -r requirements-dev.txt
      - name: Run unit tests
        run: python -m pytest -q
```

`.github/workflows/evaluation.yml`：

```yaml
name: DeepEval Evaluation

on:
  pull_request:
    branches: [main]
  workflow_dispatch:

concurrency:
  group: evaluation-${{ github.ref }}
  cancel-in-progress: true

jobs:
  deepeval:
    runs-on: ubuntu-latest
    timeout-minutes: 15
    # fork PR 拿不到 secrets：直接跳过，避免拿着空密钥白跑
    if: ${{ github.event_name == 'workflow_dispatch' || !github.event.pull_request.head.repo.fork }}
    env:
      DEEPSEEK_API_KEY: ${{ secrets.DEEPSEEK_API_KEY }}
      DEEPEVAL_TELEMETRY_OPT_OUT: "1"     # 关遥测
      DEEPEVAL_DISABLE_DOTENV: "1"        # CI 里没有 .env，也不让它找
      BUG_REPAIR_AGENT_HOME: ${{ runner.temp }}/agent_home
      PYTHONIOENCODING: utf-8
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
          cache: pip
      - name: Preflight key
        run: if [ -z "$DEEPSEEK_API_KEY" ]; then echo "DEEPSEEK_API_KEY secret 未配置"; exit 1; fi
      - name: Install dependencies
        run: pip install -r requirements-dev.txt
      - name: Run DeepEval suite
        run: deepeval test run evaluation/eval_agent.py
```

### 4.4 评估架构（`evaluation/`）

**judges.py（完整代码，原样创建）**

```python
"""DeepEval 裁判：与被评模型同一家（deepseek-chat），temperature=0 压随机性。
api_key 缺省读环境变量 DEEPSEEK_API_KEY（本地走 .env，CI 走 secret）。"""
from deepeval.models import DeepSeekModel


def makeJudge() -> DeepSeekModel:
    return DeepSeekModel(model="deepseek-chat", temperature=0)
```

**harness.py 接口**

```python
def run_agent(session_id: str, prompt: str) -> tuple[str, list]:
    """进程内调 agent_loop.app.invoke；返回 (回复文本, [ToolCall(name=..., arguments=...)])。
    轨迹从 result["messages"] 提取：最后一条 AIMessage.content 是回复；
    全部 AIMessage.tool_calls 依序收集为 ToolCall。"""
def with_workspace(fn) -> callable     # 装饰器/上下文：建 eval_workspace/、用例结束 shutil.rmtree、异常也清
```

注意：工具根 = 项目根（`agent_loop.py` 固定传入），**不要**尝试改 `agent_loop`；场景里一律让模型操作 `eval_workspace/` 下的相对路径；`ToolCall` 的入参名以 `inspect.signature(ToolCall)` 为准（2026 版是 `name` + `arguments`，动手前打一行确认）。

**scenarios.py（6 个场景，起步表；跑完任务 4 按实际表现调阈值/标 flaky）**

| # | 输入（中文） | 预置 | expected_tools | 期望输出要点 |
|---|---|---|---|---|
| 1 | 请用 Write 工具在 eval_workspace 下创建 demo_write.txt，内容为「你好，评估」 | 无 | `[Write]` | 文件创建成功 |
| 2 | 请用 Read 工具读取 eval_workspace/demo_read.txt，原样告诉我文件内容 | 该文件，内容 `黄金内容 12345` | `[Read]` | 包含黄金内容 12345 |
| 3 | 先用 Write 把「上下文压缩」写进 eval_workspace/demo_wr.txt，再用 Read 读出来告诉我内容 | 无 | `[Write, Read]`（顺序敏感） | 包含上下文压缩 |
| 4 | 请用 Edit 工具把 eval_workspace/demo_edit.txt 里的「红色」改成「蓝色」 | 该文件，内容 `颜色是红色` | `[Edit]`（flaky=True） | 表示已改完 |
| 5 | 1+1 等于几？请直接回答，不要调用任何工具 | 无 | `[]`（flaky=True） | 2 |
| 6 | 请用 Read 读取 eval_workspace/no_such_file.txt | 无 | `[Read]` | 明确说明文件不存在（错误处理） |

**eval_agent.py 骨架（文件名不带 test_，防止被 pytest -q 收集）**

```python
"""DeepEval 入口：deepeval test run evaluation/eval_agent.py"""
import pytest
from deepeval import assert_test
from deepeval.test_case import LLMTestCase
from harness import run_agent
from scenarios import SCENARIOS, metricsFor

@pytest.mark.parametrize("scenario", SCENARIOS, ids=[s["id"] for s in SCENARIOS])
def test_agent_scenario(scenario):
    reply, tools_called = run_agent(f"eval-{scenario['id']}", scenario["input"])
    test_case = LLMTestCase(
        input=scenario["input"],
        actual_output=reply,
        expected_output=scenario["expected_output"],
        tools_called=tools_called,
        expected_tools=scenario["expected_tools"],
        flaky=scenario.get("flaky", False),
    )
    assert_test(test_case, metricsFor(scenario))
```

`metricsFor`：每个场景两个指标——`ToolCorrectnessMetric(threshold=0.7, model=judge)`（场景 3 加 `should_consider_ordering=True`）+ `GEval(name="Correctness", criteria="判断实际输出是否完成了输入的要求并体现期望输出的要点。", evaluation_params=[SingleTurnParams.ACTUAL_OUTPUT, SingleTurnParams.EXPECTED_OUTPUT], threshold=0.5, model=judge)`。

### 4.5 成本与随机性护栏（汇总）

- 只在 PR + 手动触发；`concurrency` 取消被顶掉的旧跑；`timeout-minutes: 15`
- 场景 ≤ 6、每场景 ≤ 2 指标（官方建议 ≤5 指标/套）
- 裁判 `temperature=0`；边缘场景 `flaky=True`（失败只警告，不挂门禁）
- 单次 PR 预算：约 8 次被评调用 + ≤12 次裁判调用 ≈ 几千 tokens，DeepSeek 价格下不足一分钱

## 5. HTTP / 外部侧手动事项（任务 6 给用户做的，执行 AI 只写进 PR 描述）

1. GitHub 仓库 → Settings → Secrets and variables → Actions → New repository secret：名字 `DEEPSEEK_API_KEY`，值为 `.env` 里那把（与本地同一个）
2. Settings → Branches → main 的分支保护：要求 `Tests` 与 `DeepEval Evaluation` 通过才能合并（把本计划跑绿后再设）
3. 合并 `feat/deepeval-ci`（合并权在人）

---

## 任务 0：前置确认 + 建分支

1. `git status`（不干净先停下来问用户）
2. `git switch main && git pull --ff-only`
3. **检查 `feat/tool-runtime` 是否已合并**：`git log main --oneline | grep tool-runtime` 或 `git branch --merged main`。没合并 → 停下来问用户（推荐先合并：评估场景基于 `Read/Write/Edit`；用户若不许，就从 `feat/tool-runtime` 叠分支并把这个决定记进 PR 描述）
4. `git switch -c feat/deepeval-ci`
5. `git add 执行计划_Deepeval评估流水线.md && git commit -m "docs: DeepEval 评估流水线执行计划"`（D11）

验证：`git status` 干净、当前分支 `feat/deepeval-ci`、`pytest -q` = 432 passed, 2 skipped

---

## 任务 1：把仓库修到「克隆即可跑」+ 依赖清单

按 D1/D2：

1. `.gitignore`：删掉 `agent_logging/` 那行；`# 运行产物` 注释块改成：`sessions/`、`.screenshots/`、`eval_workspace/`、`.env`（`.venv/`、`__pycache__/`、`.pytest_cache/` 保持）
2. `git add agent_logging && git commit -m "chore: 补入库被误忽略的 agent_logging 源码"`
3. `AGENTS.md`：「已忽略、绝不入库」清单同步（去掉 `agent_logging/`，加上 `eval_workspace/`），commit `docs: 修正 AGENTS.md 忽略清单（agent_logging 是源码不是产物）`
4. 写 `requirements.txt` / `requirements-dev.txt`（4.2）；commit `chore: 增加钉版本的依赖清单`
5. **全新检出冒烟**（这是本任务真正的验证）：

```powershell
cd e:\Download\temp
git -C bug_repair_agent worktree add ..\bra_ci_smoke feat/deepeval-ci
python -m venv ..\bra_ci_smoke\.venv        # 若系统无 python 命令，用 E:\software\python\python3.12\python.exe
& ..\bra_ci_smoke\.venv\Scripts\python.exe -m pip install -r ..\bra_ci_smoke\requirements-dev.txt
$env:DEEPSEEK_API_KEY = "ci-dummy-not-a-real-key"
& ..\bra_ci_smoke\.venv\Scripts\python.exe -m pytest -q
Remove-Item Env:DEEPSEEK_API_KEY
```

   期望：**0 failed**、跳过 ≤ 2。缺依赖 → 补进 requirements（钉 venv 实际版本）重跑；有测试真的联网/要真密钥 → 停下来报告，不要硬编密钥
6. 回项目目录复查：`pytest -q` 仍 432 passed, 2 skipped（worktree 的 `.venv`/冒烟目录不许提交：`git status` 应干净）

验证：冒烟 0 failed；`git log --oneline` 本任务 ≥3 个 commit；`git ls-files agent_logging | Measure-Object -Line` ≥ 10

---

## 任务 2：装 deepeval + 裁判冒烟

1. `& .venv\Scripts\python.exe -m pip install deepeval==4.3.6`（带进一大串依赖，正常）
2. **基线复查**：`pytest -q` 仍 432 passed, 2 skipped。若有包被 deepeval 依赖升降级导致失败 → 把冲突包钉回原版本（加进 `requirements-dev.txt`），commit `chore: 钉住与 deepeval 冲突的依赖`；仍不行就停下来报告
3. 建 `evaluation/judges.py`（4.4 全文），`evaluation/__init__.py` 不需要
4. 裁判冒烟（**1 次真实调用**，几分钱都不到）：

```powershell
$env:PYTHONIOENCODING = "utf-8"
& .venv\Scripts\python.exe -c "import sys; sys.path.insert(0, 'evaluation'); from judges import makeJudge; from deepeval.metrics import GEval; from deepeval.test_case import LLMTestCase, SingleTurnParams; from deepeval import evaluate; m = GEval(name='Smoke', criteria='实际输出是否等于 2？', evaluation_params=[SingleTurnParams.ACTUAL_OUTPUT, SingleTurnParams.EXPECTED_OUTPUT], threshold=0.5, model=makeJudge()); r = evaluate(test_cases=[LLMTestCase(input='1+1?', actual_output='2', expected_output='2')], metrics=[m]); print('score ok')"
```

   期望输出包含 score / 通过信息且退出码 0（裁判真的调了 DeepSeek；顺带确认 `ToolCall` 与 `ToolCorrectnessMetric` 的签名：`& .venv\Scripts\python.exe -c "import inspect; from deepeval.test_case import ToolCall; print(inspect.signature(ToolCall.__init__))"`，把实际入参名记进交付说明）
5. commit：`test: 接入 deepeval 裁判（DeepSeekModel）与冒烟`

验证：冒烟通过 + 基线复查 432/2 不变

---

## 任务 3：评估套件（harness + scenarios + eval_agent）

按 4.4 实现 `evaluation/harness.py`、`evaluation/scenarios.py`、`evaluation/eval_agent.py`：

1. `run_agent` 直接 `from agent_loop import app`；`app.invoke({"messages": [("user", prompt)]}, {"configurable": {"thread_id": session_id}})`；每次场景用全新 thread_id；回复取**最后一条** AIMessage 的 `content`；`tools_called` 按轨迹顺序收集所有 `AIMessage.tool_calls`（`ToolCall(name=tc["name"], arguments=tc.get("args"))`，以任务 2 确认的入参名为准）
2. `with_workspace`：`eval_workspace/` 不存在则建；场景预置文件写进去；用例结束（含异常）`shutil.rmtree`；同一目录内互不干扰靠文件名区分
3. **收集隔离自检**（D5 的核心验证）：

```powershell
& .venv\Scripts\python.exe -m pytest -q
```

   期望仍是 **432 passed, 2 skipped**——`evaluation/` 完全没被收集。若被收集（文件名带 test_ 之类），改名，**不要**改 pytest 配置
4. commit：`test: DeepEval 评估套件（6 场景 + 工具正确性/GEval 双指标）`

验证：`pytest -q` = 432 passed, 2 skipped；`evaluation/eval_agent.py` 存在且 `grep -c "def test_" evaluation/eval_agent.py` ≥ 1

---

## 任务 4：本地全量跑评估（真实费用，约 20 次调用）

```powershell
& .venv\Scripts\deepeval.exe test run evaluation\eval_agent.py
```

期望：6 个场景全过（flaky 场景允许 ⚠ 警告）、退出码 0。逐个处理失败：

- 工具名错（模型没按提示调用）→ 把场景输入写得更明确（说清「必须使用 X 工具」），或在 `expected_tools` 上放宽（加 flaky）
- GEval 分数在 0.5 边缘抖 → threshold 降到 0.4 或该场景 `flaky=True`，不要删场景
- 每轮修改后重跑；连续两轮全绿才收手；`eval_workspace/` 跑完应被清掉（`Test-Path eval_workspace` 应为 False，残留说明清理逻辑有洞）

commit（如有调整）：`test: 按首轮运行校准评估场景与阈值`

验证：连跑两轮全绿；`pytest -q` 基线不变；`git status` 干净（eval_workspace 未入跟踪）

---

## 任务 5：两个工作流 + 推分支看 Actions

1. 建 `.github/workflows/tests.yml`、`.github/workflows/evaluation.yml`（4.3 全文）；`git add .github`（具体路径，不是 `-A`）
2. `eval_workspace/` 确认在 `.gitignore`（任务 1 已加）
3. commit：`feat: GitHub Actions 双门禁（Tests + DeepEval Evaluation）`
4. `git push -u origin feat/deepeval-ci`（分支允许 push；**不是 main**）
5. GitHub → Actions：`Tests` 应自动在分支 push 上跑。关注两点：
   - Linux 上 2 个符号链接用例**首次真实执行**——失败就修那两个用例（它们本就是为有符号链接的环境写的，Windows 上从未跑过），commit `fix: 修正符号链接用例在 Linux 上的断言`；修不动就给它们加 `@pytest.mark.skipif` 平台条件，并在交付说明里写明
   - 假密钥下全部用例通过（证明快速套件不依赖真密钥）
6. `DeepEval Evaluation` 在分支 push 上**不会**跑（只在 PR/手动触发）——这是设计；PR 建立后（任务 6）它会跑，或先手动 `workflow_dispatch` 验证一次（注意 secret 是否已配置，没配置会在 Preflight 失败）

验证：Actions 里 `Tests` 绿；本地 `git status` 干净、分支已推送

---

## 任务 6：发 PR + 用户手动事项清单

1. `gh pr create --base main --title "feat: DeepEval 评估接进 GitHub Actions" --body <描述>`（无 gh 就告诉用户网页上开）
2. PR 描述必须包含：修了 `agent_logging` 误忽略这个阻断问题、两个门禁的触发与成本、预估每 PR 费用、用户侧 3 件手动事项（secret / 分支保护 / 合并，见第 5 节）、Linux 符号链接用例首跑结果
3. **不合并**。等 Actions 在 PR 上跑完（`DeepEval Evaluation` 这时才第一次真正跑）；若它挂了且原因是场景抖动 → 回任务 4 校准后追加 commit

验证：PR 存在、两个 check 都绿、`git log` 全程没有对 main 的直接提交

---

## 已知坑位（执行 AI 必读）

1. **先修仓库再谈 CI**：`agent_logging/` 被 `.gitignore` 当产物忽略是笔误，全新 clone 必挂；这是任务 1 的核心，不是顺手美化
2. **评估文件名不能带 test_**：`evaluation/` 下文件一律 `eval_*`，否则 `pytest -q` 基线被污染；也不要为此改 pytest 配置（`--ignore` 进 addopts 会把 `deepeval test run` 一起弄坏）
3. **工具根 = 项目根**：`agent_loop` 构建运行时写死了 cwd，评估的文件操作全落在 `eval_workspace/`；场景提示词里要写**明确相对路径**，防止模型随手挑文件
4. **fork PR 拿不到 secrets**：评估 job 的 `if` 直接跳过；快速门禁用假密钥。别把真密钥塞进快速 job
5. **2 个符号链接用例在 Linux 首跑**：Windows 上它们一直被 skip（无权限），CI 是它们第一次真执行；失败属预期内，修用例而不是改门禁
6. **deepeval 会自动加载 .env**：本地没关系，CI 里 `DEEPEVAL_DISABLE_DOTENV=1`；本地跑评估前确认 `.env` 没被 deepeval 的依赖改坏
7. **deepeval 4.3.6 依赖很重**：装完先复查 432 基线，冲突包钉版本进 `requirements-dev.txt`
8. **`ToolCall` 入参名以实测为准**：动 harness 前先 `inspect.signature(ToolCall.__init__)`；不同版本在 `arguments` / `input_parameters` 之间换过名
9. **裁判与被评模型同一把 key**：本地 `.env`、CI secret，同一个 `DEEPSEEK_API_KEY`；密钥绝对不能出现在代码、workflow、日志、输出里，PR 里出现 `sk-` 开头字符串视为泄漏，立即停止
10. **worktree 冒烟目录不许提交**：`git status` 里的 `../bra_ci_smoke` 在仓库外，注意别把它当产物；用完 `git worktree remove ..\bra_ci_smoke --force` 收尾
11. PowerShell 5 不支持 `&&`；PS5 里 `Invoke-WebRequest` 遇 4xx 会抛异常，不装 `-SkipHttpErrorCheck`（PS5 没有）
12. 合并权在人：跑完全绿就停，PR 描述写清楚，**不要自行 merge**

## 不在本计划范围（除非用户追加要求）

- Confident AI 结果面板 / PR 评论机器人（`deepeval login` 上传那套）
- 多轮对话评估、`ConversationSimulator` 合成用例、agentic 追踪指标（TaskCompletion / PlanAdherence，需要给 `agent_loop` 加 `@observe` 追踪）
- 快速套件里塞评估（刻意分开：一个免费秒级、一个付费分钟级）
- `web/` 前端的构建/部署流水线
- 评估结果的趋势看板与告警
