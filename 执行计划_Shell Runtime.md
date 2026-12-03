# 执行计划：Shell Runtime（Agent 的通用动作层）

> 本文档供执行 AI 使用。请按顺序执行，每个任务末尾的「验证」通过后再进入下一任务。
> 执行环境：Windows 11 + Python 3.12 + Git Bash；验证命令统一用 `./.venv/Scripts/python.exe -m pytest -q`。
> 分支纪律、禁止操作、提交信息规范见 `AGENTS.md`，本计划不再重复。

---

## 0. 背景与已核实事实（交接信息，直接采信，不必重新排查）

**项目现状**

- 项目根：`E:/Download/temp/bug_repair_agent`，`main` 干净，基线 `565 passed, 2 skipped`
- 全栈**同步**：`ToolDispatcher.execute` / `DispatcherTool._run` 同步，`_arun` 直接调 `_run`；`server.py` 全部是同步 `def` 端点 + per-session `threading.Lock`。**没有 asyncio**。
- Agent 侧**没有任何命令执行能力**：`subprocess` 只出现在 `scripts/` 与 `tests/` 里。注册表只有 `Read / Write / Edit`。
- `TOOL_RUNTIME.md` §6 明确把 Bash 列为"未实现"；`backgrounding` / `remote_execution` 字段已保留但全为 `never / false`。
- 审批通道未接：`build_default_runtime(approval=None)`，权限返回 `ask` 时抛 `PermissionRequired`（fail-closed，正确）。
- 沙箱不存在：`workspace/sandbox.py` 的 `NullSandbox`，`available=False`。**应用层权限是唯一防线**。
- 工作目录**不**用 `process.chdir()`：cwd 来自 `WorkspaceManager.context_for(sid)`，每会话独立；`set_cwd` 只校验目录存在，不校验是否在 roots 内。
- 敏感路径包含 `BUG_REPAIR_AGENT_HOME/**` 与 `SESSIONS_DIR/**`：**模型无法用 Read 读 `<home>/tool_results/...`**。所以"大结果落盘后让模型去 Read"这条路在本项目走不通。
- `agent_logging.redact.redact(text)`：按正则 + 环境变量名匹配 `(KEY|SECRET|TOKEN|PASSWORD|CREDENTIAL)` 做值遮罩。`agent_loop.py` 用 `load_dotenv(override=True)` 把 `DEEPSEEK_API_KEY` 载入了 `os.environ`。
- `recordWorkspaceAudit(session_id, event, **fields)`：字段 allowlist，`detail` 只接受 `str/int/float/bool/Path`，**传 dict 会被静默丢弃**。
- `pywin32==312` 已安装，但目前在 `requirements-dev.txt`；`psutil` **未安装**。
- CI：`.github/workflows/tests.yml` 是 OS 矩阵（含 ubuntu）。新测试必须跨平台。

**本机 shell 环境（已实测）**

- `shutil.which("bash")` 解析到 WorkBuddy 自带的 PortableGit：`E:\software\workbuddy\resources\vendor\PortableGit\usr\bin\bash.EXE`。这是便携路径，不能假设存在。
- GitHub windows-latest 上 `System32\bash.exe`（WSL 启动器）通常排在 Git 之前命中 `which`。

**参考实现（Claude Code 2.1.332 逆向文档）的要点，已消化进本计划**

- 前台超时 → 自动转后台（不杀），默认 120 s、上限 600 s
- 每次命令是新 shell，只有 cwd 持久；后台命令里的 `cd` 不影响会话 cwd
- `isConcurrencySafe = isReadOnly`；只读命令并行，写命令串行
- taskRegistry + TaskStop（别名 KillShell / KillBash）；所有权检查
- 权限 `allow / ask / deny` 规则，`ruleContentField: "command"`；allowlist 必须配合沙箱，否则可被管道/替换绕过
- 已知局限：硬崩溃留孤儿进程；无 CPU/内存配额；输出会截断

**现有测试里会被本计划改动的硬断言（只有这三处）**

- `tests/test_tool_discovery.py:112`：`exposure.names == ["Read", "Write", "Edit"]`
- `tests/test_tool_integration.py:141-143`：`TOOLS` 名称、`registry.names()`、`describe()["exposed"]`
- `ToolDefinition.observable_input()` 会把 `rule_content_field` 当路径展开；运行时没人调用它（只有一个 registry 测试用），Bash 的定义**不要**依赖这个方法。

---

## 1. 目标与非目标

**目标（完成后 Agent 能做到）**

1. 模型能在会话工作目录里跑任意 CLI（`git`、`pytest`、`npm`、`docker`、`gh`…），拿到退出码、stdout/stderr、耗时
2. 跑失败测试 → 修改 → 再跑测试 的验证闭环闭环
3. 长任务（dev server / watch / 构建）转后台，有 ID、有输出文件、可停止、完成后通知模型
4. 每条命令都经过：确定性分类 → 权限规则 → 人工审批（P2）→ PreToolUse Hook → 审计 → Transcript
5. 敏感信息不外泄：子进程环境变量脱敏、输出脱敏、审计不写输出内容
6. 优雅退出时清掉所有后台任务；**进程硬崩溃也不留孤儿**（Windows Job Object / POSIX 进程组）

**非目标（本计划刻意不做）**

- PowerShell 工具（另一套分类器语法，单独计划）
- OS 级沙箱（bwrap / sandbox-exec / AppContainer）；`dangerouslyDisableSandbox` 参数也不做——没有沙箱却放一个"关沙箱"的参数是撒谎
- CPU / 内存 / PID 硬配额
- 跨进程持久化的任务注册表
- 远程执行

---

## 2. 与参考实现的对照

### 2.1 照搬

| 机制 | 说明 |
|---|---|
| 超时常量 | `DEFAULT_TIMEOUT_MS=120000`，`MAX_TIMEOUT_MS=600000`，自动转后台阈值可配 |
| 每命令新 shell | `bash -c <command>`，只传 `cwd`，不持久化变量/函数 |
| `isReadOnly` 决定并发 | 直接复用 Dispatcher `execute_batch` 已有的并行逻辑 |
| taskRegistry + TaskStop | 内存注册表，所有权 = 会话匹配 |
| 输出截断 + 落盘 | 字符预算、超大结果落盘（路径见 D5） |
| `ruleContentField: "command"` | 规则匹配命令字符串而非路径 |
| Hook 接入 | PreToolUse deny / 改写输入，Dispatcher 已实现，Bash 零改动受益 |

### 2.2 改造（因为本项目的基础设施不同）

| 参考做法 | 本项目做法 | 原因 |
|---|---|---|
| 工具内维护会话 cwd | 命令末尾追加哨兵打印 `$PWD`，解析后调 `WorkspaceManager.set_cwd(sid, path)` | 本项目 cwd 的权威在 Workspace；复用其校验、持久化、`cwd_changed` 审计 |
| 大输出落盘后模型去 Read | 新增 `TaskOutput(task_id, offset, limit)` 工具，前台/后台任务统一用它翻页 | `<home>` 在敏感路径里，Read 会被拒 |
| `TaskStop` 接受 agent ID / teammate 名 | 只接受 `task_id`，所有权 = `task.session_id == context.session_id` | 本项目没有 teammate |
| 完成通知注入下一轮 | 下一次模型调用时在系统提示里追加"已完成的后台任务"块（走 `buildSystemPrompt()` 的 provider 模式） | LangGraph 没有 Claude Code 的 task-notification 消息类型 |
| allowlist 直接信任 | allow 规则只匹配**首个控制运算符之前**的前缀，剩余部分必须只读 | 无沙箱，前缀规则会被 `ls; rm -rf` 绕过 |
| 只读分类器 | 纯 Python 数据表，不用模型；只读命令里**像路径的参数**逐个过 `is_sensitive()` 与边界检查 | `cat .env` 是只读命令，但读的是敏感文件 |

### 2.3 参考实现的局限在本项目的处理

- "硬崩溃可能留孤儿进程"——本项目从第一天就用 Job Object（`KILL_ON_JOB_CLOSE`）/ `setsid` 进程组，Windows 上由内核兜底；POSIX 硬崩溃**不兜底**，诚实标注。
- "没有 CPU/内存/PID 配额"——不做，能力报告里如实写。

---

## 3. 架构

```text
                         tool_runtime/                     shell_runtime/（新，顶层包）
                    +------------------------------+     +------------------------------+
 模型 tool_call --> | ToolDispatcher              |     | classify.py  命令分类（纯函数）|
                    |  解析/校验/权限/Hook          |调用 | output.py    缓冲/解码/截断    |
                    |   |                         |---> | process.py   发现shell/启动/杀树|
                    | builtin/shell.py            |     | tasks.py     TaskRegistry     |
                    |  Bash / TaskOutput /        |     | manager.py   ShellRuntime       |
                    |  TaskStop                   |     | config.py    ShellConfig        |
                    |   |                         |     +------------------------------+
                    | permissions.py              | --> agent_logging.redact（脱敏）
                    |  + check_command()          | --> workspace.audit（经 PermissionManager）
                    | results.py（预算/落盘）      |
                    +------------------------------+
```

**依赖方向（必须无环）**：`tool_runtime` → `shell_runtime` → `agent_logging`。
`shell_runtime` **不** import `tool_runtime` / `workspace`。它只认识 `str command`、`Path cwd`、`dict env`；cwd 变更通过返回值报回去，由工具层调 `set_cwd`。

**一次 Bash 调用的生命周期**

```text
模型 tool_call Bash(command, timeout?, run_in_background?, description?)
  -> validateInput（非空、长度上限、timeout 夹到 [0, MAX]）
  -> classify(command) -> CommandAnalysis{read_only, segments, paths, reason, forbidden}
  -> checkPermissions -> PermissionManager.check_command
        deny 规则 -> 敏感路径参数 -> plan 模式 -> ask 规则 -> allow 规则 -> 模式 -> 只读放行 / ask
  -> approval（ask 时；P1 无审批通道 -> permission_required）
  -> PreToolUse Hook（可 deny / 改写 command；改写后重新分类判权）
  -> ShellRuntime.run()
        buildCommand（追加 cwd 哨兵）-> 脱敏 env -> spawn（Job / 进程组）
        -> 读线程抽 stdout/stderr 进 OutputBuffer
        -> 前台 wait(timeout) --超时--> 转后台，返回 backgroundTaskId
        -> 结束：exit_code / 脱敏落盘 / 截断成 head+tail
  -> 回写 cwd（前台命令且新 cwd 在 roots 内）
  -> PostToolUse -> ResultManager.finalize -> tool_result
  -> Transcript（命令经 redactDeep）+ 审计 command_access_decided
```

---

## 4. 关键设计决策

### D1 同步阻塞，不引入 asyncio

`subprocess.Popen` + 两个读取线程（stdout / stderr 各一个）持续抽到 `OutputBuffer`。前台命令在调用线程里 `proc.wait(timeout)`。原因：全栈同步，LangGraph `ToolNode` 同步调工具；引入 asyncio 要改 Dispatcher / agent_bridge / server 三层，不值。

### D2 进程树终止（本计划最重要的安全网）

| 平台 | 启动 | 优雅停止 | 强制停止 | 硬崩溃兜底 |
|---|---|---|---|---|
| Windows | `CREATE_NEW_PROCESS_GROUP` + `AssignProcessToJobObject` | `CTRL_BREAK_EVENT`，等 `KILL_GRACE_MS`（2 s） | `TerminateJobObject` | `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`：agent 一死，内核关句柄，整棵树消失 |
| POSIX | `start_new_session=True` | `os.killpg(SIGTERM)` | `os.killpg(SIGKILL)` | **不兜底**，只在 `sweep()` 里杀 |

```python
# pywin32 已在 .venv；P1 任务 1 把它从 requirements-dev.txt 移到 requirements.txt（带 win32 marker）
import win32job

def _attach_job(proc, name: str):
    job = win32job.CreateJobObject(None, name)
    info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
    info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
    win32job.AssignProcessToJobObject(job, int(proc._handle))   # CPython Popen 句柄，无需 psutil
    return job
```

- 不设 `BREAKAWAY_OK`：子进程留在 Job 内，`bash -> npm -> node -> ...` 任意深度一并终止。
- `AssignProcessToJobObject` 失败（极少数父 Job 禁止嵌套）→ 回退 `taskkill /T /F /PID`，能力报告 `treeKill="taskkill"`、`orphanProtection=False`。**不假装。**

### D3 命令包装：cwd 哨兵

```text
<command>
__rc=$?; printf '\n%s%s\n' '__BRA_CWD_<nonce>__' "$(__cwd_cmd)"
exit $__rc
```

- `nonce` 每任务随机，模型命令里不可能伪造。
- 读线程只从 **stdout** 剥掉最后一行以 `__BRA_CWD_<nonce>__` 开头的哨兵；剥不到（进程被杀）就当没有 cwd 变更。
- `__cwd_cmd`：Windows 为 `cd "$PWD" && pwd -W 2>/dev/null || pwd -P`（`pwd -W` 是 MSYS 的 Windows 路径输出；失败再退到 POSIX 路径 + `msysToWindows()` 换算）；POSIX 为 `pwd -P`。
- **只有前台命令**的哨兵生效；`run_in_background` / 超时转后台的命令不回写 cwd（对应参考实现的 `backgroundCwdHint`）。

### D4 分类器：确定性、数据表、可审计

```python
@dataclass(frozen=True)
class CommandAnalysis:
    segments: tuple[str, ...]   # 顶层按 ; && || | & 切分（引号与括号内不切）
    read_only: bool             # 所有 segment 只读，且无替换/重定向/换行/heredoc
    reason: str                 # 首个导致非只读的原因，写进审计
    paths: tuple[str, ...]      # 看起来像路径的参数（含 cwd 下存在的相对路径）
    forbidden: str | None        # command_substitution / redirect / newline / heredoc / background
```

`classify(command)` 是**纯函数、无上下文**（`is_read_only` 的签名只拿 payload，并发判定用它）；
路径级检查（敏感 / 边界 / `cd` 目标）在 `check_command()` 里拿 `cwd + roots` 做，两步分开。

**只读表（`_READ_ONLY`，数据驱动）**

| 组 | 命令 | 附加条件 |
|---|---|---|
| 目录/文件查看 | `ls dir pwd cat head tail wc nl cut tr uniq od file stat du df basename dirname which type` | 无 |
| 搜索 | `grep egrep fgrep rg` | 无 |
| JSON/文本 | `jq` | 无 |
| 排序 | `sort` | 禁 `-o` / `--output` |
| 查找 | `find` | 禁 `-delete -exec -execdir -ok -okdir -fprint -fprintf` |
| Git 只读 | `git status log diff show rev-parse rev-list ls-files show-ref describe blame cat-file whatchanged` | 无 |
| Git 带条件 | `git branch`（无位置参数）、`git tag`（无位置参数或 `-l`）、`git stash list`、`git remote -v` / `remote show`、`git config --get/--list/--get-all/--get-regexp` | 其余子命令一律非只读 |
| 目录切换 | `cd <path>` | 目标在 roots 内；否则整条命令非只读（在 `check_command` 里判） |

**结构级拒绝（任一出现即非只读，`forbidden` 记录原因）**：`$(...)`、反引号、`<` `>` `>>` `<<<` `<<`、真实换行 / `\r`、后台 `&`。

**明确不是只读**（参考实现也是 ask）：`python`、`pytest`、`npm`、`pip`、`make`、`docker`、`git commit/push/checkout/reset`、`sed -i`、`awk`（能写文件）、`tee`、`xargs`、`env`、`printenv`、`set`、`export`、`curl` / `wget`（网络）、`rm` / `mv` / `cp` / `touch` / `mkdir`。
`env` / `printenv` / `set` / `export` **永远不进只读表**——它们会把脱敏前的变量名结构打出来，是泄露入口。

**为什么 `python -m pytest` 不是只读**：pytest 写 `.pytest_cache`、跑 `conftest.py`（任意代码）、可能写覆盖率文件。它应当被"审批一次 / allow 规则"，而不是自动跑。

### D5 输出管线

```text
读线程 -> OutputBuffer（内存：head 64KB + tail 64KB 环形 + total_chars + 文件句柄）
       -> 结束时：文件写完 -> redact() 脱敏 -> 关闭
       -> formatResult()：
            stdout 先、stderr 后（非空时加 "[stderr]" 标签）
            <= OUTPUT_MAX_CHARS（默认 30k）原样；否则 head 60% + "[N chars truncated; call TaskOutput(...)]" + tail 40%
```

- 文件：`<home>/shell/<sid>/<task_id>.log`，硬上限 `OUTPUT_FILE_CAP`（默认 10 MB，超出截断并在文件尾注明）。**整文件写前过 `redact()`**——这是 `.env` 值泄露的第二道防线。
- 清理：去 ANSI（`\x1b\[[0-9;?]*[A-Za-z]`）、`\r\n -> \n`。
- 解码：UTF-8 严格优先，失败退到 `locale.getpreferredencoding(False)`（中文 Windows 是 cp936），最后 `errors="replace"`。
- `max_result_size_chars = OUTPUT_MAX_CHARS`，后续交给 `ResultManager`。`TaskOutput` 翻页读的是落盘文件（已脱敏）。

### D6 前台超时 → 后台，而不是杀

- 前台 `proc.wait(timeout)`；`TimeoutExpired` → 任务继续跑，启动 watcher 线程继续抽输出，**立即返回** `backgroundTaskId + outputPath + timedOutAfterMs`。
- `run_in_background=true`：直接走 watcher，立即返回。
- 注册表只保留每会话最近 50 个已结束任务；正在跑的永不淘汰。
- 后台任务**默认不限时**（dev server 可能要跑几小时）；随 `DELETE /session` 与进程退出一起清。这是 §8 待拍板项 (b)。

### D7 子进程环境变量脱敏 + 防挂起

```text
child_env = os.environ.copy()
         - 名字匹配 (KEY|SECRET|TOKEN|PASSWORD|CREDENTIAL) 的键   <- 复制 redact._SECRET_ENV_NAME 的正则
         - BUG_REPAIR_AGENT_*                                    <- 防止子进程写 agent 状态目录
         + PYTHONUTF8=1  PYTHONIOENCODING=utf-8                  <- pytest 中文不乱码
         + NO_COLOR=1  TERM=dumb                                 <- 少一点 ANSI
         + GIT_TERMINAL_PROMPT=0  GIT_PAGER=cat  PAGER=cat        <- git 不挂起、不开分页器
stdin = DEVNULL                                                 <- 命令等输入永远等不到
```

**能力报告（不虚构）**：`ShellRuntime.capabilities()` 返回 `{platform, shell, shellVersion, treeKill, orphanProtection, sandbox: False}`，`/workspace/capabilities` 顺带带出去，口径与现有 `sandbox.notes` 一致：**应用层是唯一防线，没有沙箱。**

### D8 allow 规则的语义（防管道绕过）

- 规则的 `pattern` 对命令做 `fnmatch`，但**只对首个控制运算符之前的片段**匹配；剩余部分必须 `read_only`，否则仍 `ask`。
  - 规则 `pytest -q*`：`pytest -q tests/x.py` 允许；`pytest -q && rm -rf .` 后半不只读 → ask；`pytest -q | tail -n 20` 后半只读 → 允许。
- deny 规则对**整条**命令匹配，永远最高优先；ask 规则对整条命令匹配。

### D9 审批（P2）

- `tool_runtime/approval.py`：`ApprovalBroker`。`ask` 时登记 `PendingApproval{id, session_id, tool_use_id, command, reason, created_at}`，阻塞等 `threading.Event`，超时 `APPROVAL_TIMEOUT_MS`（默认 300 s）→ `permission_required`，`reason="approval_timeout"`。
- HTTP：`GET /approvals/{sid}/pending`、`POST /approvals/{sid}/{aid}/decide`，body `{"decision": "allow"|"deny", "remember": true}`。
- 这两个端点**不**拿 `_locks[sid]`（`/chat` 正持有它），只翻 Event。
- `remember=true` 追加一条 `PermissionRule("allow", "Bash", "<首个控制运算符前的片段>")` 到内存和 `<home>/rules.json`；启动时读回。
- CLI 直跑（`python agent_loop.py`）没有审批通道 → 保持现状 `permission_required`；要免审批用 `--permission-mode bypassPermissions`。
- 前端：`/chat` pending 期间轮询 `/approvals/{sid}/pending`，渲染一张卡片：命令、风险原因、允许 / 拒绝 / 总是允许。没有 UI 的审批等于没有，所以它属于 P2。

### D10 通知模型

`ShellRuntime.notifications(sid)` 返回"自上次取走以来完成的后台任务"摘要（`task_id, command, exit_code, duration_ms`，不含输出）。接进 `agent_loop.buildSystemPrompt()` 的 provider 链：有通知时追加 `[后台任务已完成]` 段。同一轮里每调一次模型都会看一次，所以 `pytest` 转后台后，模型下一步就能拿到结果。

---

## 5. 分阶段任务

> 每个阶段 = 一个分支 = 一次合并。阶段内按"小步提交"切分。
> **每个任务都要跑真实数据流验证**（起服务、发请求、看结果），不能只靠代码 review。

### P0 · 平台 spike（分支 `test/shell-spike`）

目的：把 §4 里依赖本机行为的假设变成已验证事实。

1. **Job Object**：python → bash → `sleep 30`，加入 Job 后 `TerminateJobObject`，验证 `sleep` 也死；再验证 agent 进程本身已在 Job 里（嵌套）时 `AssignProcessToJobObject` 是否成功。
2. **shell 发现**：确认 `discoverShell()` 的顺序能绕开 WSL 的 `System32\bash.exe`，本机能解析到 Git Bash。
3. **参数透传**：`bash -c "<含 /e/x、C:\x、引号>"` 不被 MSYS 改写；需要则加 `MSYS_NO_PATHCONV=1`。
4. **CTRL_BREAK**：对 Git Bash 是否有效；无效则 D2 的"优雅停止"退化为直接强杀，记录结论。

验证：写临时脚本 `scripts/shell_spike.py` 跑一遍，把结论回填到本节末尾后**删除脚本**，提交 `docs: Shell Runtime 平台 spike 结论`。结论直接影响 P1 的 `process.py`。

### P0 结论（2026-12-02 本机实测，Windows 11 + Git Bash + Python 3.12.0）

| # | 假设 | 实测结果 | 对实现的影响 |
|---|---|---|---|
| 1 | `C:\Program Files\Git\bin\bash.exe` 存在 | 存在，且排在 `which("bash")` 之前被选中 | 按 D 顺序探测即可；`which` 本机指向 PortableGit，不是 System32，但 CI 仍需跳过 System32 |
| 2 | 当前进程已在 Job 内（嵌套）时能否再 Assign | `inside_job=true`，`AssignProcessToJobObject` **成功** | Win8+ 嵌套 Job 可用；不必因嵌套而放弃 |
| 3 | `bash -c` 会改写 `/e/x`、`C:\temp\a`、引号 | **不改写**：`</e/x><C:\temp\a><a b>` | **不需要** `MSYS_NO_PATHCONV` |
| 4 | Popen 后立即 attach + `TerminateJobObject` 能否杀掉孙进程 | **能**（`sleep` 残留 0） | attach 必须紧跟 Popen，中间不能有 `sleep()` |
| 5 | attach 延迟 1 秒（孙进程已 spawn） | **孙进程存活**（残留 1） | 后加入 Job 不会回溯收编已存在的子进程 —— 这是本设计最脆的竞态 |
| 6 | `CTRL_BREAK_EVENT` 发给进程组 | **孙进程一起死**，bash 退出码 `0xC000013A` | 可作为"优雅停止"；但 bash 的 `trap` 不执行 |
| 7 | `taskkill /T /F` 作为兜底 | **留残留**（`sleep` 残留 1，rc=0） | MSYS 子进程不在 Windows 父子链上，**不能作为唯一兜底** |
| 8 | `$!` 当作子进程 Windows PID | **不是**：`$!`=26，真实 Windows PID=23212 | 任何按 `$!` 判活/杀进程的写法都错 |
| 9 | `os.kill(pid, 0)` 判活 | 不可用（Windows 上会 TerminateProcess） | 用 `tasklist /FI "PID eq N"`（测试里最稳）或 `OpenProcess+GetExitCodeProcess`（Job 内可能 ACCESS_DENIED） |
| 10 | 从 Git Bash 命令行调 `taskkill /F` | 参数被 MSYS 改写为 `F:/` | 从 Python `Popen(list)` 调用无此问题；手工命令要写 `//F` |

**由此确定的实现规则**

- `spawn()` 里 **attach 紧接 Popen**，不插入任何等待；attach 失败 → 能力报告 `orphanProtection=False`，并在结果里标注。
- 停止顺序：`CTRL_BREAK`（实测能带走整棵树）→ 等 `kill_grace_ms` → `TerminateJobObject`（有 Job）→ 最后才 `taskkill /T /F`，且**不声称**它一定清干净。
- 子进程 PID 只用于展示，不用于控制；控制一律走进程组 / Job。


### P1 · 核心（分支 `feat/shell-runtime-core`）

**新增 / 改动文件**

```text
shell_runtime/__init__.py       公共 API + resetForTests()
shell_runtime/config.py         ShellConfig(frozen) + fromEnv()
shell_runtime/classify.py       CommandAnalysis / classify() / _READ_ONLY / splitSegments()
shell_runtime/output.py         OutputBuffer / decodeOutput() / stripAnsi() / formatResult()
shell_runtime/process.py        discoverShell() / buildCommand() / spawn() / killTree() / capabilities()
shell_runtime/tasks.py          ShellTask / TaskStatus / TaskRegistry
shell_runtime/manager.py        ShellRuntime: run() / stop() / output() / notifications() / sweep()
tool_runtime/builtin/shell.py   BashInstance / TaskOutputInstance / TaskStopInstance + BASH_TOOL_ID 等
tool_runtime/permissions.py    + check_command()
tool_runtime/errors.py          + 新错误码
tool_runtime/builtin/__init__.py  注册三件
tool_runtime/__init__.py        导出 + resetForTests() 杀任务
tool_runtime/runtime.py        ShellRuntime 单例注入（可选参数 shell=）
tests/conftest.py               + _isolated_shell_runtime
requirements.txt / requirements-dev.txt   pywin32 移位
```

**任务 1 · `chore: pywin32 提升为运行依赖`**

- `pywin32==312; sys_platform == "win32"` 从 `requirements-dev.txt` 移到 `requirements.txt`。
- 验证：`./.venv/Scripts/python.exe -m pip check`，全量测试不变。

**任务 2 · `feat: shell_runtime 配置与命令分类器`**

- `config.py`：`ShellConfig(frozen)` 字段：`shell`、`default_timeout_ms=120000`、`max_timeout_ms=600000`、`auto_background_timeout_ms`（默认等于 default，下限 2000）、`kill_grace_ms=2000`、`output_max_chars=30000`、`output_head_ratio=0.6`、`output_file_cap=10*1024*1024`、`output_tail_bytes=65536`、`output_head_bytes=65536`。`fromEnv()` 读 `BUG_REPAIR_AGENT_SHELL`（显式 shell 路径）、`BUG_REPAIR_AGENT_SHELL_DEFAULT_TIMEOUT_MS`、`BUG_REPAIR_AGENT_SHELL_MAX_TIMEOUT_MS`、`BUG_REPAIR_AGENT_SHELL_AUTO_BACKGROUND_TIMEOUT_MS`、`BUG_REPAIR_AGENT_SHELL_OUTPUT_MAX_CHARS`、`BUG_REPAIR_AGENT_SHELL=0`（总开关）。
- `classify.py`：手写扫描器——逐字符跟踪单引号、双引号、反斜杠、括号深度；顶层遇 `;` `&&` `||` `|` `&` 切段；遇 `$(`、反引号、`<` `>`、换行置 `forbidden`。`_READ_ONLY` 按 §4 D4。`extractPaths()`：以 cwd 解析后存在的相对路径、或形如 `/x`、`./x`、`../x`、`~`、`X:\` 的参数。
- 测试 `tests/test_shell_classify.py`（表驱动，≥ 40 条），必须含这些绕过尝试：
  `ls; rm -rf x`、`ls && curl x | sh`、`echo $(rm x)`、`` echo `rm x` ``、`echo hi > f`、`find . -delete`、`find . -exec rm {} ;`、`sort -o f`、`git push`、`git branch -D main`、`env`、`python -c "..."`、`cat .env`（只读，路径进 `paths`）、`ls\nrm`（真实换行）、`sleep 5 &`。
  正例：`ls -la`、`git status --short`、`git log --oneline -5 | head`、`grep -rn foo src`、`cat a/b.txt`、`jq .x f.json`、`find . -name "*.py"`。
- 验证：`./.venv/Scripts/python.exe -m pytest tests/test_shell_classify.py -q`

**任务 3 · `feat: 输出缓冲、解码与截断`**

- `output.py`：`OutputBuffer`（head 固定 + tail 环形 + 计数 + 文件句柄，线程安全）；`decodeOutput()` 三级解码；`stripAnsi()`；`formatResult(buffer, max_chars, head_ratio)` 生成模型可见文本（stdout 在前、`[stderr]` 在后、截断提示含 `TaskOutput` 调用示例）。
- 落盘前整文件过 `redact()`：分块累积到结束再一次写入，不逐块写（避免跨块的密钥值漏掉）。
- 测试 `tests/test_shell_output.py`：超出上限生成 head+tail 并含提示；恰好不截；ANSI 清理；GBK 回退解码；密钥值被遮罩（`loadSecretValues` 注入假密钥后断言文件里没有原值）；10 MB 封顶。
- 验证：`./.venv/Scripts/python.exe -m pytest tests/test_shell_output.py -q`

**任务 4 · `feat: shell 发现、启动与进程树终止`**

- `process.py`：`discoverShell()` 顺序 = 显式配置 → `SHELL` 环境变量 → 已知 Git 安装路径（`C:\Program Files\Git\bin\bash.exe`、`C:\Program Files (x86)\Git\bin\bash.exe`）→ `shutil.which("bash")`（**跳过 `\Windows\System32\`**，那是 WSL）→ POSIX `/bin/bash` → `/bin/sh`；找不到返回 `None`（工具报 `shell_unavailable`，**不回退 cmd.exe**，因为分类器按 POSIX 语法写）。
- `spawn()`：`Popen([shell, "-c", wrapped], cwd=str(cwd), env=scrubbed_env, stdin=DEVNULL, stdout=PIPE, stderr=PIPE, creationflags=CREATE_NEW_PROCESS_GROUP)`；Windows 立即 `_attach_job`；POSIX `start_new_session=True`。
- `killTree(task)`：优雅 → 等 `kill_grace_ms` → 强制，返回 `{"graceful": bool, "endedLeftovers": int}`。
- 测试 `tests/test_shell_process.py`（`skipif` 无 bash）：发现结果不是 System32；`bash -c "echo ok"` 退出码 0；非零退出码；stderr 捕获；环境变量脱敏（`echo $DEEPSEEK_API_KEY` 为空——测试用 `monkeypatch.setenv` 注入假密钥）；`taskkill`/Job 杀掉 `bash -> sleep 30` 子进程后子进程消失（**不能用 `os.kill(pid, 0)` 判活，见坑位 1**；用 `win32event.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT` / POSIX `os.kill(pid, 0)` 可用）；Job 失败回退 taskkill 的能力报告。
- 验证：`./.venv/Scripts/python.exe -m pytest tests/test_shell_process.py -q`

**任务 5 · `feat: 任务注册表、前台超时转后台`**

- `tasks.py`：`ShellTask(task_id, session_id, tool_use_id, command, cwd, status, pid, started_at, ended_at, exit_code, output_path, buffer, backgrounded, timed_out_after_ms)`；`TaskRegistry`（RLock）：`add / get / list(sid) / running(sid) / prune(sid, keep=50)`。
- `manager.py`：`ShellRuntime.run(command, cwd, session_id, tool_use_id, *, timeout, run_in_background) -> RunOutcome`；前台 `wait(timeout)` 超时转后台；watcher 线程负责收尾（exit_code、落盘、`status=completed`、通知队列）；`stop(task_id)`；`output(task_id, offset, limit)` 按行翻页读脱敏后的文件；`notifications(sid)`；`sweep(session_id=None)`；`resetForTests()` 杀全部。
- 测试 `tests/test_shell_tasks.py`：`sleep 3` + `timeout=500` 返回 `backgrounded=True` 且立即返回（耗时 < 2 s）；后台任务完成后 `notifications` 有且只取一次；`stop` 后 `status=killed`；`output` 翻页边界；每会话保留 50 条；`sweep` 后无 running。
- 验证：`./.venv/Scripts/python.exe -m pytest tests/test_shell_tasks.py -q`

**任务 6 · `feat: 命令权限判定 check_command`**

- `permissions.py` 新增 `check_command(name, aliases, command, context) -> PermissionResult`，判定顺序：
  `deny 规则（整条）` → `敏感路径参数`（`analysis.paths` 逐个 `is_sensitive()`）→ `plan 模式 && 非只读 → deny` → `ask 规则（整条）` → `allow 规则（前缀）且剩余只读` → `bypassPermissions → allow` → `read_only → allow(reason="read_only")` → `ask(reason="default_command")`。
- `cd` 段：目标不在 roots 内 → 该命令按非只读处理（`reason="cd_outside_roots"`）。
- 根外路径参数：`restricted` / `block_reads_outside` → deny；否则只读命令也 `ask`（`reason="path_outside_roots"`）。
- 审计：`recordWorkspaceAudit(sid, "command_access_decided", tool=..., requested_path=str(cwd), decision=..., reason=..., matched_rule=..., source="command", detail="<read_only|forbidden> json 字符串")`。**`detail` 必须是字符串**。不写命令内容。
- 测试 `tests/test_shell_permissions.py`：deny 规则最高；`cat .env` deny（sensitive_path）；`cat ~/.ssh/id_rsa` deny；plan 模式 `pytest` deny、`ls` allow；`dontAsk` 把 ask 变 deny；`bypassPermissions` 仍挡 deny 规则与敏感路径；规则 `pytest -q*` 对三种命令的三态；`cd ../.. && ls` 在根边界外 → ask；审计文件里没有命令字符串、没有密钥。
- 验证：`./.venv/Scripts/python.exe -m pytest tests/test_shell_permissions.py -q`

**任务 7 · `feat: Bash / TaskOutput / TaskStop 工具接入`**

- `builtin/shell.py` 三个 `ToolDefinition`（描述用英文，与现有三件一致）：
  - `Bash`：`aliases=("Shell",)`，`rule_content_field="command"`，`get_path=lambda p, c: None`（不是路径工具），`is_read_only=lambda p: classify(p["command"]).read_only`，`is_concurrency_safe=is_read_only`，`max_result_size_chars=output_max_chars`，`backgrounding="self"`。输入：`command`（必填，≤ 20000 字符）、`timeout`（整数，超过 max 夹到 max 并在结果里标 `clampedTimeout`）、`run_in_background`（布尔）、`description`（≤ 200 字符，供通知与面板用）。
  - `TaskOutput`：`task_id`（必填）、`offset`（行号，从 1 起，默认 1）、`limit`（默认 200，上限 2000）；只读、并发安全、`max_result_size_chars=Infinity`。
  - `TaskStop`：`aliases=("KillShell", "KillBash")`，`task_id`（必填）；非只读。
- `check_permissions` 对三者都调 `check_command`（TaskOutput / TaskStop 恒 `allow`，但必须做**所有权检查**：`task.session_id != context.session_id` → `task_not_owner`）。
- 新错误码：`shell_unavailable`、`task_not_found`、`task_not_running`、`task_not_owner`。
- `BashInstance.call`：前台结束后若哨兵给出新 cwd 且在 roots 内 → `context.workspace.set_cwd(sid, path)`（`workspace` 为 None 时跳过并标 `cwdChange="skipped"`）；不在 roots 内 → 不改，结果里标 `cwdChange="rejected_outside_roots"`。
- `tool_runtime/__init__.py`：导出 `BASH_TOOL_ID` / `TASK_OUTPUT_TOOL_ID` / `TASK_STOP_TOOL_ID` / `build_shell_definitions`；`resetForTests()` 末尾调 `shell_runtime.resetForTests()`。
- `tests/conftest.py` 加 `_isolated_shell_runtime`：`monkeypatch.delenv` 所有 `BUG_REPAIR_AGENT_SHELL*`，前后调 `shell_runtime.resetForTests()`。
- `tool_runtime/runtime.py`：`build_default_runtime(shell_runtime=None)`，默认 `ShellRuntime.fromEnv()`，挂到 `ToolRuntime.shell`；`build_builtin_definitions(permissions, shell)`。
- **更新三处硬断言**（§0 列出）：改成含 `Bash / TaskOutput / TaskStop` 的新列表，按 `priority` 排序：`Read(100) Write(100) Edit(100) Bash(110) TaskOutput(120) TaskStop(120)`。
- 测试 `tests/test_tool_shell.py`：通过 `dispatcher.run()` 跑 `Bash("echo hi")` 拿到 `Exit code: 0` 与 `hi`；非零退出码正常返回（不是 tool error）；被 `TaskStop` 杀 → `is_error=True`；PreToolUse Hook 改写 command 后重新判权（改成 `rm -rf x` → 重新分类 → ask）；批量：两条只读并行、一条非只读串行；transcript 里 `tool_use_id` 对上；`TaskOutput` 跨会话 `task_not_owner`。
- 验证：`./.venv/Scripts/python.exe -m pytest tests/test_tool_shell.py tests/test_tool_integration.py tests/test_tool_discovery.py -q`，再跑全量。

**任务 8 · `feat: cwd 回写、后台通知、退出清理`**

- `agent_loop.py`：系统提示 provider 链追加后台通知段（D10），不改 `SYSTEM_PROMPT` 文本本身。
- `server.py`：`lifespan` 的 `finally` 里在 `agent_logging.shutdownFlush()` **之前**调 `TOOL_RUNTIME.shell.sweep()`；`reset()` 里 `sweep(session_id)`；`/workspace/capabilities` 带 `shell` 能力块。
- `test_shell_lifecycle.py`：`DELETE /session/{sid}` 后该会话后台任务被杀；`sweep()` 后无 running；系统提示在任务完成后含通知段、取走后不再出现。
- **P1 实测验收**（起服务，逐条发请求，看回复与审计）：

```bash
./.venv/Scripts/python.exe -m uvicorn server:api --host 127.0.0.1 --port 8000
# 另开终端
curl -s -X POST http://127.0.0.1:8000/chat -H "Content-Type: application/json" \
  -d '{"session_id":"s1","message":"用 Bash 运行 git status --short，告诉我仓库状态"}'
#  预期：模型调 Bash -> git status 是只读 -> 自动执行 -> 回复含状态
curl -s -X POST http://127.0.0.1:8000/chat -H "Content-Type: application/json" \
  -d '{"session_id":"s1","message":"用 Bash 跑 ./.venv/Scripts/python.exe -m pytest tests/test_token_models.py -q"}'
#  预期（P1）：返回 permission_required，模型如实说需要授权 —— P2 接上审批后变为弹卡
curl -s -X POST http://127.0.0.1:8000/chat -H "Content-Type: application/json" \
  -d '{"session_id":"s1","message":"用 Bash 后台运行 sleep 3 && echo done，然后告诉我结果"}'
#  预期：返回 backgroundTaskId；下一轮系统提示含完成通知
curl -s -X POST http://127.0.0.1:8000/chat -H "Content-Type: application/json" \
  -d '{"session_id":"s1","message":"用 Bash 后台运行 sleep 300，然后立刻用 TaskStop 停掉它"}'
#  预期：task 被 kill；tasklist | grep sleep 为空
```

  审计 `<home>/audit/s1.jsonl` 里有 `command_access_decided`、`decision=allow`、`reason=read_only`；transcript 里有 `Bash` 的 `tool_result`；全量测试通过。

**P1 合并门槛**：全量测试通过；跳过数不超过基线；上面四条实测全部符合预期。

### P2 · 审批与规则（分支 `feat/shell-approval`）

**任务 1 · `feat: ApprovalBroker`**：`tool_runtime/approval.py`（D9）。单元测试：允许 / 拒绝 / 超时 / 会话隔离 / 不拿会话锁。

**任务 2 · `feat: 规则文件与启动加载`**：`<home>/rules.json`（`{"allow": [...], "ask": [...], "deny": [...]}`，每项是命令模式）；`server.lifespan` 读入并 `permissions.add_rule(...)`；`BUG_REPAIR_AGENT_RULES` 可指定路径。`run.py` 同步支持。测试：文件加载、坏文件降级 + 日志、规则生效。

**任务 3 · `feat: 审批 HTTP 端点与装配`**：`GET /approvals/{sid}/pending`、`POST /approvals/{sid}/{aid}/decide`；`lifespan` 里 `TOOL_RUNTIME.dispatcher.approval = broker.approve`。`TestClient` 测试：挂起的 `/chat` 在另一个请求点允许后继续并返回结果；拒绝 → 模型收到 `permission_denied`。

**任务 4 · `feat: 前端审批卡片`**：`web/app.js` 在 `/chat` pending 期间轮询；卡片三按钮；"总是允许"写 rules.json。手工验收：第二条实测命令从 `permission_required` 变成弹卡，点允许后 pytest 跑完。

**P2 合并门槛**：全量测试通过；上面四条实测 + 审批实测通过。

### P3 · 后台任务面板与文档（分支 `feat/shell-tasks-ui` + `docs/shell-runtime`）

**任务 1 · `feat: 任务 HTTP 端点`**：`GET /tasks/{sid}`（列表：id、命令（脱敏）、状态、开始/结束、exit_code、backgrounded）、`POST /tasks/{sid}/{task_id}/stop`、`GET /tasks/{sid}/{task_id}/output?offset=&limit=`。都不拿会话锁。

**任务 2 · `feat: 前端后台任务面板`**：右侧面板新增"后台任务"区块：列表、状态、停止按钮、输出查看（分页）。

**任务 3 · `docs: SHELL_RUNTIME.md 与能力清单更新`**：新建 `SHELL_RUNTIME.md`（架构、生命周期、权限、输出、能力报告、测试）；更新 `TOOL_RUNTIME.md` §3 / §5 / §6（Bash 从"未实现"移到"已实现"）、`WORKSPACE.md` §13；`AGENTS.md` 基线数字。

**P3 合并门槛**：全量测试通过；实测：后台跑 `sleep 300`，面板能停、能看输出；`DELETE /session` 后任务消失。

---

## 6. 测试矩阵

| 文件 | 覆盖 | 跨平台策略 |
|---|---|---|
| `test_shell_classify.py` | 分类器正反例、绕过尝试、路径提取 | 纯函数，全平台 |
| `test_shell_output.py` | head+tail 截断、ANSI、解码、脱敏落盘、封顶 | 纯函数，全平台 |
| `test_shell_process.py` | shell 发现、退出码、stderr、env 脱敏、杀树 | `skipif` 无 bash；Job 用例 `skipif` 非 win32 |
| `test_shell_tasks.py` | 超时转后台、通知、stop、翻页、prune、sweep | `skipif` 无 bash |
| `test_shell_permissions.py` | 判定顺序、plan / dontAsk / bypass、前缀规则、审计无泄露 | 全平台（不真跑命令） |
| `test_tool_shell.py` | Dispatcher 全链路、Hook 改写、批量并发、所有权 | `skipif` 无 bash |
| `test_shell_lifecycle.py` | 会话重置杀任务、退出 sweep、系统提示通知 | `skipif` 无 bash |
| `test_tool_approval.py`（P2） | broker 三态、HTTP 端点、rules.json | 全平台（打桩不真跑） |
| `test_workspace_api.py` | 追加：`/workspace/capabilities` 含 `shell` 块 | 已有文件 |

安全用例断言**实际结果**（文件是否存在、子进程是否真的死了、审计文件里是否没有密钥），不只断言返回值——与 `WORKSPACE.md` §14 的既有口径一致。

---

## 7. 已知坑位（执行 AI 必读）

1. **Windows 上 `os.kill(pid, 0)` 会直接 `TerminateProcess`**（CPython 对非 CTRL 事件一律杀进程）。判活绝不能这么写；用 `win32event.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT`。POSIX 才可以用 `os.kill(pid, 0)`。
2. `C:\Windows\System32\bash.exe` 是 WSL 启动器，不是 Git Bash；`shutil.which` 可能先命中它。
3. 本机 `which("bash")` 指向 WorkBuddy 的 PortableGit；换机器路径不同，`discoverShell()` 必须按 D 顺序探测，并提供 `BUG_REPAIR_AGENT_SHELL` 显式覆盖。
4. **没有 `GIT_PAGER=cat` 时 `git log` 会开分页器并永远挂住**；`GIT_TERMINAL_PROMPT=0` 防凭据提示；`stdin=DEVNULL` 防命令等输入。
5. stdout / stderr 必须**两个线程同时读**；只读一个会因管道满而死锁（后台任务不能靠 `communicate()`）。
6. 中文 Windows 命令行默认 GBK；`PYTHONIOENCODING=utf-8` 给 Python 子进程，其他程序靠解码回退。
7. `recordWorkspaceAudit` 的 `detail` 只接受字符串；传 dict 会被丢掉且不报错。
8. `DEEPSEEK_API_KEY` 在 `os.environ` 里：子进程 env 脱敏 + 输出落盘 `redact()` 两道都要做；`env` / `printenv` 永不进只读表。
9. `/chat` 全程持有 `_locks[sid]`；审批、stop、任务列表端点一律不拿这把锁，否则死锁。
10. LangGraph `recursion_limit` 默认 25；后台任务不消耗步数，这是转后台的另一个好处。
11. `proc._handle` 是 CPython 私有属性；P0 spike 确认可用后再用，否则改 `win32api.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, ...)`。
12. `-c` 参数经 MSYS 可能被改写（路径样式转换）；P0 spike 第 3 项验证，必要时给子进程设 `MSYS_NO_PATHCONV=1`。
13. 现有三处硬断言（§0）要**改**，不要删。
14. 敏感路径让 Read 读不到 `<home>`；所以翻页只能走 `TaskOutput`，不要在提示里让模型去 Read 日志文件。
15. 审批等待期间 `/chat` 请求挂着；若有反向代理，超时要大于 `APPROVAL_TIMEOUT_MS`。
16. 新增的 bash 依赖用例在没有 bash 的机器上会 skip，跳过数会上升；AGENTS.md 基线按本机实测数字更新并在注释里说明原因。

---

## 8. 需要用户拍板的决策

| # | 问题 | 建议 |
|---|---|---|
| (a) | Bash 默认是否注册 | **是**，带总开关 `BUG_REPAIR_AGENT_SHELL=0` 关闭 |
| (b) | 后台任务是否设最长时限 | **不设**，随会话重置 / 进程退出清理；要限时再加 `BUG_REPAIR_AGENT_SHELL_BACKGROUND_MAX_MS` |
| (c) | `dangerouslyDisableSandbox` 参数 | **不做**，没有沙箱 |
| (d) | PowerShell 工具 | **本计划不做**，POSIX bash 先行；分类器语法是另一套 |
| (e) | "总是允许"是否落盘到 `<home>/rules.json` | **落盘**，且只允许 allow 规则；deny 规则只能手改文件 |
| (f) | pywin32 提升为运行依赖 | **是**（仅 win32 marker）；不想加依赖可改 ctypes 手写 Job 结构体，代码多约 60 行 |

---

## 9. 合并、基线与文档

- 每个阶段一个分支：`test/shell-spike` → `feat/shell-runtime-core` → `feat/shell-approval` → `feat/shell-tasks-ui` → `docs/shell-runtime`。**合并由人确认**，agent 不自行 merge / push。
- 每个阶段的闸门：`./.venv/Scripts/python.exe -m pytest -q` 全绿，跳过数不超过基线，实测验收通过。
- 合并后更新 `AGENTS.md` 的基线数字，并在同一提交里注明新增用例数。
- 文档口径统一：**没有 OS 沙箱，应用层分类 + 规则 + 审批 + 审计是全部防线**；Job Object 解决的是孤儿进程，不是隔离。
