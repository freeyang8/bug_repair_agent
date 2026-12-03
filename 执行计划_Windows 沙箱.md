# 执行计划：Windows 沙箱（基于 SRT / srt-win）

> 本文档供执行 AI 使用。请按顺序执行，每个任务末尾的「验证」通过后再进入下一任务。
> 执行环境：Windows 11 + Python 3.12 + Git Bash；验证命令统一用 `./.venv/Scripts/python.exe -m pytest -q`。
> 分支纪律、禁止操作、提交信息规范见 `AGENTS.md`，本计划不再重复。
> **前置条件**：`feat/shell-runtime-core` 先合并进 `main`，再从 `main` 开本计划的分支。沙箱挂在 Shell Runtime 的进程层上。

---

## 0. 背景与已核实事实（交接信息，直接采信，不必重新排查）

**项目现状（2026-12-03，分支 `feat/shell-runtime-core`，基线 `670 passed, 2 skipped`）**

- Shell Runtime 核心已落地：`shell_runtime/{config,classify,output,process,tasks,manager}.py`；Bash / TaskOutput / TaskStop 已接入 Dispatcher。
- `process.spawn()` 已经是 **argv 形态**：`Popen([shell, "-c", wrapped], cwd=..., env=scrubEnv(), stdin=DEVNULL, creationflags=CREATE_NEW_PROCESS_GROUP)`，Popen 后立刻 `_attachJob()`（`KILL_ON_JOB_CLOSE`）。
- 命令末尾已有 cwd 哨兵 `__BRA_CWD_<nonce>__=<path>`（stdout 最后一行）——本计划复用它判定"srt 是否真的跑起了命令"。
- 权限层 `PermissionManager.check_command()` 已有 deny / ask / allow 规则、敏感路径、plan / dontAsk / bypass 语义；审批通道（P2）尚未做，`ask` 时抛 `PermissionRequired`。
- `workspace/sandbox.py` 是**路径型**适配器（`check(path, access)`），只被 Read / Write / Edit 调用，默认 `NullSandbox`。**进程沙箱是另一种形态，不复用它。**
- 环境变量脱敏 `scrubEnv()` 已做；输出落盘前过 `redact()`。
- `pywin32` 已是运行依赖；`psutil` 没有。
- 会断言沙箱能力的现有测试（本计划要改，不是删）：`tests/test_shell_process.py:39`、`tests/test_shell_lifecycle.py:71`、`tests/test_workspace_api.py:34-35`。

**本机环境（已实测）**

- `C:` 与 `E:` 都是 **NTFS** → ACL 隔离可用（FAT/exFAT 上 srt-win 的 ACL 方案不成立，能力报告要标出来）。
- Node `22.22.2` / npm / npx 可用，但全部来自 WorkBuddy 自带目录：`C:\Users\18933\.workbuddy\binaries\node\versions\22.22.2-6\`。`npm root -g` 指向同一目录——**全局安装的包会落在 WorkBuddy 的 Node 版本目录里，WorkBuddy 升级 Node 后可能消失**。
- `@anthropic-ai/sandbox-runtime` **未安装**；`windows-install` **未执行**。

**SRT（`@anthropic-ai/sandbox-runtime`，npm v0.0.83，Beta Research Preview）在 Windows 上的事实（官方 README 已核对）**

- Windows 支持 **alpha**。机制 = **WFP 出口围栏**（`FWPM_LAYER_ALE_AUTH_CONNECT_V4/V6`，按 `srt-sandbox` 账户 SID 匹配）+ **写受限令牌** + **显式 NTFS ACL**；子进程运行在 Job 内。
- 需要一次**提权安装**：`npx @anthropic-ai/sandbox-runtime windows-install`。创建本地账户 `srt-sandbox`（随机密码 DPAPI 加密存 `HKLM\SOFTWARE\sandbox-runtime`）、组 `sandbox-runtime-users`、机器级 WFP 过滤器；并让用户 profile 下的工具目录对沙箱可读（大 profile 首次要几分钟，可 `--skip-profile-grant`）。幂等；升级旧版要再跑一次。
- CLI：`srt "<cmd>"`、`srt --settings <path> -- <cmd>`、`srt --debug`、`--control-fd 3 -- <cmd>`。**随被包裹命令一起退出**。
- 配置文件默认 `~/.srt-settings.json`：**不存在 = 内置默认**（无网络、默认写路径外不可写、读不受限）；**存在但不可读/不合法 = 报错**。
- `filesystem`：`denyRead`（先拒）→ `allowRead`（在拒的范围内重新放行，**优先于 denyRead**）；`allowWrite`（白名单，空 = 不可写）；`denyWrite`（**优先于 allowWrite**）。默认例外可写：子进程 stdio、`/tmp/claude`、`~/.npm/_logs`、`~/.claude/debug`。
- `network`：`allowedDomains`（通配符 + `:port`）、`deniedDomains`（先判，支持裸 `*`）、`deniedDomainReasons`、`deniedResolvedAddresses`、`strictAllowlist`、`allowLocalBinding`。**allow-only，默认全拒**。流量经 srt 自己起的 HTTP + SOCKS5 代理（loopback，端口段默认 `60080–60089`）；Windows 上**绕过代理直连在内核层被 WFP 拦**。
- 顶层还有 `git.safeDirectories`、`credentials`、`ignoreViolations` 等。
- 违规反馈：以 `<sandbox_violations>` 块**追加到 stderr**，例：`deny network-outbound host:port (resolved to a loopback address)`；代理层拒绝返回 `403`（`X-Proxy-Error: blocked-by-sandbox-runtime`）。
- **Windows 已知限制**：依赖 Schannel（系统 TLS 栈）的程序在沙箱内**无法完成 HTTPS 握手**，且无解——`System32\curl.exe`、PowerShell `Invoke-WebRequest`、.NET `HttpClient` / `dotnet restore`、`winget`、cargo 等；`credentials.files` 的 mask 在 Windows 等同 deny；ACL 授权是会话级的；`allowWrite` 根的写授权**跨会话保留**，"读不隔离：任何沙箱会话都能读被保留的根"（共享机器要注意）；WFP 围栏有已知缺口（换 token 的线程、系统服务代发的流量）。
- **没有 CPU / 内存 / PID 配额**——与参考实现一致。

**参考实现（Claude Code 2.1.332）里与本计划对应的点**

- `SandboxManager.initialize()` / `updateConfig()` / `wrapWithSandboxArgv()` / `spawnSandboxed()`；**Windows 不支持 `wrapWithSandbox()` 字符串形态，必须 argv**。
- per-exec 文件/网络配置与会话级配置合并。
- 内置强制写保护：`.git/hooks`、`.git/config`、shell rc、`.mcp.json` 等。
- 三种情况分开提示：沙箱不可用 / 启动失败 / 命令被拦。
- `dangerouslyDisableSandbox` 触发额外权限检查；`constraints.sandbox === "required"` 时没有沙箱直接拒绝。
- Read / Write / Edit **不走** OS 沙箱，靠权限/路径层。

**参考实现未给出、必须在 P0 实测的未知项**：见 §5 P0 表。

---

## 1. 目标与非目标

**目标**

1. Bash 拉起的子进程在 OS 层被隔离：只能写 Workspace roots + 沙箱 scratch 目录；凭据目录、`.env`、agent 状态目录**读不到**；网络只通 allowlist。
2. 应用层权限与 OS 沙箱是 **AND**：应用层放行不等于沙箱放行，反之亦然。
3. 违规原因结构化回传模型（"刚才被拦了什么、为什么"），模型能据此调整。
4. 沙箱不可用 / 启动失败 / 命令被拦三种情况分开报告，不混成一句"执行失败"。
5. `dangerously_disable_sandbox` 显式逃逸 + 额外权限检查；`required` 模式下不允许逃逸。
6. 能力报告诚实：装没装、装成什么样、哪些限制是平台决定的，全部如实。
7. 顺带补上 SRT 没有的硬配额（Job Object：内存 / 进程数）——是否对沙箱树生效由 P0 决定。

**非目标**

- 自己实现 WFP / 受限令牌 / ACL 沙箱（那是 `srt-win.exe` 本身，Rust，不重造）。
- Linux / macOS 后端。
- 凭据"哨兵替换 + 代理注入"（本项目没有需要注入给子进程的凭据；`scrubEnv()` + `denyRead` 已经是更严的"deny"）。
- `--control-fd` 长会话、运行时更新策略。
- `tlsTerminate` / `mitmProxy` / `filterRequest`。
- 给 Read / Write / Edit 加 OS 沙箱（它们在 agent 进程内直接读写，执行模型不同）。
- 修复 Schannel 类工具在沙箱内不能用 HTTPS（平台限制，无解）。

---

## 2. 与参考实现的对照

### 2.1 照搬

| 机制 | 说明 |
|---|---|
| SRT 作为运行时 | 同一个包、同一套 settings schema、同一个代理与围栏 |
| argv 形态包裹 | `wrapWithSandboxArgv()` 的等价物：`[node, entry, "--settings", p, "--", shell, "-c", wrapped]` |
| per-exec 配置 | 每条命令一份 settings（见 D2），网络 allowlist 可按调用追加 |
| 内置强制保护 | `.git/hooks`、`.git/config`、shell rc 默认 denyWrite |
| `<sandbox_violations>` 反馈 | 从 stderr 解析出来，结构化进结果 |
| `dangerouslyDisableSandbox` | 输入参数 + 额外权限检查 |
| `constraints.sandbox="required"` | 三档模式 `off / available / required` |
| 无资源配额 | 与参考一致；本计划用 Job Object **额外补**，不声称来自 SRT |

### 2.2 改造

| 参考做法 | 本项目做法 | 原因 |
|---|---|---|
| `--control-fd` 长会话 + `updateConfig()` | 每条命令一个 settings 文件、一个 srt 进程 | 协议未在 README 公开；per-exec 策略在 Windows 上本来就只能做 per-exec deny，逐命令生成反而完整。代价是启动开销，P0 实测 |
| SRT 内部 `SandboxManager` 类 | `shell_runtime/sandbox.py`：纯函数 `renderSettings()` / `wrapArgv()` / `parseViolations()` + 一个 `resolveSrt()` | 可测、无状态；策略由工具层从 Workspace 生成 |
| 启动失败靠 srt 自己的日志 | 用 **cwd 哨兵缺席**判定"srt 没跑起命令" | 已有机制，零成本；见 D5 |
| `sandboxNetworkLists`（预定义名单） | 默认名单来自配置，Bash 入参 `allowed_domains` 按调用追加 | 项目没有名单管理 UI |

### 2.3 刻意不做

- 见 §1 非目标。特别强调：**不做"假沙箱"**——srt 没装就是 `available=False`，不拦截也不假装拦截。

---

## 3. 架构

```text
tool_runtime/builtin/shell.py            shell_runtime/                        外部工具
+-------------------------------+       +-------------------------------+
| BashInstance.call             |       | sandbox.py（新）                |     node <entry.js>
|  从 ToolContext 生成 SandboxPolicy -->| SandboxPolicy（数据）           |     = @anthropic-ai/
|  dangerously_disable_sandbox |  -->  | SandboxMode off/available/req  |       sandbox-runtime
|  allowed_domains             |       | renderSettings() -> settings   |       v0.0.83
+-------------------------------+       | wrapArgv() -> argv             |          |
                                        | parseViolations()              |          v
tool_runtime/permissions.py            | resolveSrt() / probe()          |     srt-win.exe
| check_command()               |       +---------------+---------------+     WFP + 受限令牌
| + sandbox 语义（D6）          |                      |                           + ACL
+-------------------------------+                      v
                                        process.py  spawn(..., sandbox=policy)
                                        manager.py  _finalize() -> task.violations
                                                   RunOutcome.info["sandbox"]
```

**依赖方向不变**：`tool_runtime` → `shell_runtime` → `agent_logging`。
`shell_runtime/sandbox.py` **不** import `tool_runtime` / `workspace`，只认识 `SandboxPolicy` 这个纯数据结构和文件系统路径。
`workspace/sandbox.py`（路径型，文件工具用）**不动**。

**一次沙箱执行的流程**

```text
Bash(command, ..., dangerously_disable_sandbox?, allowed_domains?)
  -> validateInput
  -> checkPermissions（应用层：规则 / 敏感路径 / plan / 只读分类）
       + 若 dangerously_disable_sandbox：非 required 模式下强制 ask；required 模式直接 deny
  -> PreToolUse Hook
  -> policy = SandboxPolicy.fromContext(context, allowed_domains)   # 工具层
  -> ShellRuntime.run(..., sandbox=policy)
       mode=off / 关闭逃逸  -> 现有路径，info.sandbox.applied=false
       mode=required 且 srt 不可用 -> sandbox_unavailable
       mode=available 且 srt 不可用 -> 现有路径，info.sandbox.applied=false, reason=unavailable
       否则：
         settings = writeSettings(policy, sid, nonce)
         argv = wrapArgv([shell,"-c",wrapped], settings)
         Popen(argv, ...) -> 立刻 attach Job -> 读线程
         结束：parseViolations(stderr) -> task.violations
               stdout 无哨兵 且 未被 kill -> sandbox_start_failed（带 srt stderr 尾部）
               删除 settings 文件
  -> 结果文本追加 "[sandbox] ..." 行；info.sandbox = {applied, mechanism, violations[]}
```

---

## 4. 关键设计决策

### D1 后端选 SRT，不自己造

参考实现用的就是 `@anthropic-ai/sandbox-runtime`（Windows 走 `srt-win`）。它的 WFP 围栏 + 受限令牌 + ACL 是数千行 Rust 和一次提权安装换来的，自造既不现实也不可信。本计划做的是**策略生成、包裹、违规回传、模式与能力报告**这一层。

### D2 每条命令一份 settings、一个 srt 进程

- settings 写到 `<home>/sandbox/<sid>/settings-<nonce>.json`，命令退出后删除。
- 不用 `~/.srt-settings.json`（那是用户的全局文件，Agent 不能改它），也不用 `--control-fd`（协议未公开）。
- 好处：per-exec 策略在 Windows 上完整生效（ACL 授权本来就是会话级，一命令一会话正好对齐）；失败隔离；无长驻状态。
- 代价：每条命令多一次 Node 启动 + srt-win 初始化 + ACL 应用。P0 实测，超过 2 s 要在能力报告里写明并考虑缓存。

### D3 绝不经 `.cmd` shim，直接 `node <entry.js>`

npm 全局安装会生成 `srt.cmd` / `srt.ps1`。**用 `Popen(["srt", ...])` 走 CreateProcess 会经 cmd.exe 展开参数**（BatBadBut）：模型给的命令串里有 `"` 和 `&` 时，可以在 cmd.exe 这一层注入**沙箱之外**的命令。所以：

```text
resolveSrt():
  entry = env BUG_REPAIR_AGENT_SANDBOX_ENTRY            # 显式指定 <pkg>/cli.js 之类
       or <npm root -g>/@anthropic-ai/sandbox-runtime/<package.json 的 bin.srt>
  node  = env BUG_REPAIR_AGENT_SANDBOX_NODE or shutil.which("node")
  任一缺失 -> (None, reason)
wrapArgv(argv, settings_path) = [node, entry, "--settings", settings_path, "--"] + argv
```

全程只有 `node.exe` 这个真 exe，Python 的 `list2cmdline` 引用规则成立。整条链路里没有 cmd.exe。

### D4 策略从 Workspace 生成（工具层做，`shell_runtime` 只渲染）

| SRT 字段 | 来源 | 默认内容 |
|---|---|---|
| `filesystem.allowWrite` | `context.roots()` | cwd + 追加目录；外加沙箱 scratch 目录（D10） |
| `filesystem.denyWrite` | 固定 + 敏感 | 每个 root 下的 `.git/hooks`、`.git/config`（`allow_git_config=true` 时移除后者）、`.env*`；agent `<home>`；`sessions/` |
| `filesystem.denyRead` | 凭据目录 + 敏感 | `%USERPROFILE%` 下 `.ssh` `.aws` `.gnupg` `.azure` `.kube` `.docker/config.json` `.npmrc` `.netrc` `.gradle`；`%APPDATA%` 下 `gnupg` `gcloud` `GitHub CLI`；每个 root 下的 `.env*`；agent `<home>`；`sessions/` |
| `filesystem.allowRead` | scratch | scratch 目录（它在 `<home>` 里，用 allowRead 从 denyRead 里放行出来——正好用上"allowRead 优先于 denyRead"的语义） |
| `network.allowedDomains` | 配置 + 入参 | 默认：`pypi.org` `*.pypi.org` `files.pythonhosted.org` `registry.npmjs.org` `*.npmjs.org` `github.com` `*.github.com` `codeload.github.com` `raw.githubusercontent.com` `objects.githubusercontent.com` `gitlab.com` `*.gitlab.com` `huggingface.co` `*.huggingface.co` |
| `network.strictAllowlist` | 固定 | `true` |
| `network.allowLocalBinding` | 安装时决定 | 只在能力报告里读出来；策略里写不写都不改变机器状态 |
| `git.safeDirectories` | roots | 沙箱以 `srt-sandbox` 身份跑 git，会报 dubious ownership |

路径一律展开成**字面绝对路径**（Windows 上 SRT 对 glob 的支持待 P0 验证，先不依赖）。
`restricted=true` 时策略不变（roots 已经是硬边界）；`bypassPermissions` **不**放宽沙箱策略。

### D5 三种失败分开

| 情况 | 判定 | 返回 |
|---|---|---|
| 沙箱不可用 | `resolveSrt()` 为空，或 `probe()` 报告未安装 | `required`：`sandbox_unavailable`；`available`：降级执行并标注 |
| 沙箱启动失败 | 进程退出、未被 kill、**stdout 没有哨兵行**、stderr 没有 `<sandbox_violations>` | `sandbox_start_failed`，`is_error=true`，附 stderr 末 2000 字符 |
| 命令被沙箱拦 | 命令跑了（有哨兵），stderr 有 `<sandbox_violations>` | 退出码照常，结果追加违规列表与提示 |

哨兵是 bash 包装脚本最后 `printf` 的；bash 只要跑起来就一定打印。srt 自己失败时 bash 根本没启动，哨兵必然缺席。

### D6 逃逸与三档模式

- Bash 新增入参 `dangerously_disable_sandbox: boolean`（默认 false）。
- 语义：非 `required` 模式下，带这个参数的命令**不管分类结果一律 `ask`**（即使 `ls`）；当前分支没有审批通道 → `permission_required`，这是正确的 fail-closed。`required` 模式下 → `permission_denied`，`reason="sandbox_required"`。
- 模式：`BUG_REPAIR_AGENT_SANDBOX=off | available | required`，默认 **`available`**（待拍板 (a)）。
- transcript 的 `tool_result` 里记录 `sandbox: {applied, mechanism, mode}`，让"这条命令到底有没有被沙箱包着"可追溯。

### D7 违规反馈

`parseViolations(stderr) -> list[SandboxViolation]`：从 `<sandbox_violations>...</sandbox_violations>` 块逐行提取，去掉控制字符，每条截 500 字符。结果：

```text
[sandbox] 2 violation(s): deny read ~/.ssh/id_rsa; deny network-outbound evil.com:443 (not in allowlist).
Commands run in a sandbox: writes are limited to the working directories; network is limited to the allowed domains.
```

原始 stderr 文本保留（模型能看全文）；`task.violations` 结构化进 `RunOutcome.info["sandbox"]["violations"]`，`TaskOutput` 翻页也能读到。

### D8 Job Object 硬配额（补 SRT 的空白）

- 挂在现有 `_attachJob()` 上：`JOB_OBJECT_LIMIT_JOB_MEMORY`（默认 2048 MB）、`JOB_OBJECT_LIMIT_ACTIVE_PROCESS`（默认 256）；`0` = 不限。配置：`BUG_REPAIR_AGENT_SHELL_MAX_MEMORY_MB`、`BUG_REPAIR_AGENT_SHELL_MAX_PROCESSES`。
- 退出码命中内存上限（`STATUS_COMMITMENT_LIMIT` / OOM 类）时结果里加 `memoryLimitNote`。
- **适用范围取决于 P0 #6**：沙箱树若在 Job 内则一并受限；若 srt-win 用 `CreateProcessWithLogonW` 之类的方式起子进程，沙箱树不在我们的 Job 里，配额只覆盖 `node → srt-win` 这两跳——那就如实写"配额不覆盖沙箱树"。

### D9 能力报告（不虚构）

```text
shell.sandbox = {
  mode, available, mechanism: "srt-win", version,
  node, entry,                                   # 从哪跑起来的
  egressFence: true|false,                       # 安装是否完成（probe）
  allowLocalBinding: true|false,                 # 安装时是否带 --allow-loopback
  filesystem: "NTFS"|other,                      # 非 NTFS 时 ACL 隔离不成立
  quotas: {memoryMb, maxProcesses, coversSandboxTree},
  notes: "Windows alpha；Schannel 类工具无法 HTTPS；读不跨会话隔离；写授权跨会话保留"
}
```

`/workspace/capabilities` 把它带出去；`workspace/sandbox.notes` 的口径同步改成"文件工具无沙箱；Bash 子进程有 srt-win"。

### D10 沙箱内的 HOME / TEMP 重定向

沙箱以 `srt-sandbox` 身份运行，`%USERPROFILE%` 不是用户的 profile；pip / npm / pytest 的缓存如果还指向用户目录会被 denyWrite。`scrubEnv()` 之后追加：

```text
HOME=USERPROFILE=APPDATA=LOCALAPPDATA -> <home>/sandbox/<sid>/scratch/profile
TEMP=TMP                                -> <home>/sandbox/<sid>/scratch/tmp
PIP_CACHE_DIR / npm_config_cache        -> <home>/sandbox/<sid>/scratch/cache/{pip,npm}
```

scratch 在 `allowWrite` 与 `allowRead` 里。用户 profile 下的东西本来就 `denyRead`，沙箱里的 `~/.ssh` 自然是空的。

---

## 5. 分阶段任务

> 每个阶段 = 一个分支 = 一次合并；阶段内小步提交；每个任务跑真实数据流。

### P0 · 可行性 spike（分支 `test/sandbox-spike`）

**P0 第 0 步是人工步骤，agent 不得代做**：

> ⚠️ `windows-install` 会**提权（一次 UAC）**，在本机创建本地账户 `srt-sandbox`、安全组 `sandbox-runtime-users`、机器级 WFP 过滤器，并修改你用户 profile 下工具目录的 NTFS ACL（大 profile 首次可能要几分钟），之后 srt 还会给 `allowWrite` 根加 ACE 且**跨会话保留**。
> 这是机器级变更，**必须由用户亲自执行并确认**。撤销：`npx @anthropic-ai/sandbox-runtime windows-uninstall`、`srt-win acl forget --all`。

| # | 验证项 | 方法 | 通过标准 |
|---|---|---|---|
| 1 | 安装与入口定位 | `npm install -g @anthropic-ai/sandbox-runtime`；`npm root -g`；读 `<root>/@anthropic-ai/sandbox-runtime/package.json` 的 `bin` | 记录 entry 文件名；`node <entry> --version` 可用 |
| 2 | **（人工）** 提权安装 | 用户执行 `npx @anthropic-ai/sandbox-runtime windows-install` | `srt-win user status` 显示已安装 |
| 3 | 网络围栏 | 沙箱内用 **`.venv` 的 Python + requests** 访问 allowlist 内 / 外域名（不用 `curl.exe`，它走 Schannel） | 内通、外拒且 stderr 有 `<sandbox_violations>` |
| 4 | 文件边界 | 写 root 内 / root 外；读 `~/.ssh`、root 内 `.env`、scratch | 内写成功、外写拒、敏感读拒、scratch 读写成功 |
| 5 | 启动开销 | 连续 5 次 `echo ok` 计时 | 记录中位数；> 2 s 要进能力报告 |
| 6 | **TaskStop 能否杀干净** | 经现有 `spawn()` 包裹 `sleep 300 && sleep 300`，`TerminateJobObject` 后 `tasklist` 查 `sleep` | 残留 0。**残留 > 0 是 go/no-go 项** |
| 7 | 沙箱产物的归属 | 沙箱内 `touch x`，沙箱外（agent 进程）`os.remove` / 覆盖 | 用户进程能改能删；否则记录需要的 ACL |
| 8 | 沙箱内跑测试 | 沙箱内 `./.venv/Scripts/python.exe -m pytest tests/test_token_models.py -q` | 通过；`.pytest_tmp` / `__pycache__` 可写 |
| 9 | HOME / TEMP | 沙箱内 `echo $HOME $TEMP`；`pip config list` / `git config --global --list` | 记录实际值，决定 D10 |
| 10 | git | 沙箱内 `git status`（dubious ownership？`git.safeDirectories` 是否生效）；`git ls-remote https://github.com/...`（GCM 走不走 Schannel） | 记录结论 |
| 11 | srt 自身失败的签名 | 故意给不合法的 settings | 记录退出码与 stderr 首行 |
| 12 | Windows 对 glob / `literal` 的支持 | `denyRead` 用 `**/.env` 与字面路径各试一次 | 决定 D4 是否展开字面路径 |
| 13 | NTFS 类型探测 | Python `GetVolumeInformationW` 对 roots 所在盘 | 非 NTFS 时 `available=False, reason="not_ntfs"` |
| 14 | **（仅当 #6 失败）** AppContainer 备选 | `SECURITY_CAPABILITIES` + `CREATE_APPCONTAINER_PROFILE` 包裹 Git Bash | bash 能起、能跑 `echo`；否则放弃 |

验证：结论表回填到本节末尾，提交 `docs: Windows 沙箱 spike 结论`，删除临时脚本。

**Go / No-Go**：#3、#4、#6、#8 全过 → 进 P1。任一失败 → 停下来报告，不动代码。#6 失败但其余通过 → 只允许把默认模式定成 `off`，并在文档里写明"TaskStop 对沙箱树无效"。

### P1 · 策略层（分支 `feat/sandbox-policy`）

**文件**：`shell_runtime/sandbox.py`、`shell_runtime/config.py`（+ `SandboxConfig`）、`tests/test_sandbox_policy.py`。

**任务 1 · `feat: SandboxPolicy 与 settings 渲染`**

- `SandboxMode = Literal["off","available","required"]`；`SandboxPolicy`（frozen）字段见 D4；`SandboxConfig.fromEnv()`：`BUG_REPAIR_AGENT_SANDBOX`、`..._ALLOWED_DOMAINS`（逗号分隔）、`..._NODE`、`..._ENTRY`、`..._SANDBOX_SCRATCH`、`..._SHELL_MAX_MEMORY_MB`、`..._SHELL_MAX_PROCESSES`。非法模式值 → `available` 并记 warn。
- `renderSettings(policy) -> dict`：字面绝对路径、去重、`denyWrite` 永远包含 `.git/hooks`；空 `allowedDomains` 为空时不写 `network` 段，交给 srt 的内置默认（全拒） |
- `writeSettings(policy, home, sid, nonce) -> Path`（`<home>/sandbox/<sid>/settings-<nonce>.json`，原子写）；`removeSettings(path)`。
- 测试：渲染结果的金标准 JSON；denyWrite 优先语义不被渲染逻辑打乱；路径去重；空 policy 不写 `network`。

**任务 2 · `feat: resolveSrt / wrapArgv / parseViolations`**

- `resolveSrt()` 按 D3；找不到返回 `(None, reason)`，**绝不**返回 `.cmd` / `.bat` / `.ps1`。
- `wrapArgv(argv, settings_path)`；`parseViolations(stderr)`；`probe()`（缓存 60 s）：`srt-win user status` 或等价探测 → `{available, egressFence, allowLocalBinding, version}`；`volumeFileSystem(path)`。
- 测试：`wrapArgv` 结果里没有 `cmd.exe` / `.cmd`；`parseViolations` 对 README 样例、无块、多个块、带控制字符；`resolveSrt` 在没装时返回 None；`probe()` 用假命令输出打桩。

验证：`./.venv/Scripts/python.exe -m pytest tests/test_sandbox_policy.py -q`

### P2 · 进程层接入（分支 `feat/sandbox-spawn`）

**文件**：`shell_runtime/process.py`、`shell_runtime/manager.py`、`tests/test_sandbox_spawn.py`（用假 srt）、`tests/sandbox_fakes.py`。

**任务 1 · `feat: spawn() 接受 sandbox 策略`**

- `spawn(command, cwd, config, nonce, *, sandbox: SandboxPolicy | None, mode, settings_dir)`：`mode=off` 或 `sandbox is None` 走原路径；否则 `resolveSrt()` → 写 settings → `wrapArgv` → `Popen` → 立刻 attach Job。返回 `SpawnedProcess` 新增字段 `sandbox_applied / sandbox_reason / settings_path / wrapper_argv`。
- 环境追加 D10 的重定向；`scrubEnv()` 不变。
- `capabilities()` 的 `"sandbox"` 从 `False` 改为 D9 的字典；`"quotas"` 同理。

**任务 2 · `feat: 失败分类与违规回传`**

- `manager.run(..., sandbox=policy, dangerously_disable_sandbox=False)`；`_finalize()` 里：有哨兵 → `parseViolations(stderr)` → `task.violations`；无哨兵且 `task.status != killed` 且 `sandbox_applied` → `ToolResult.error("sandbox_start_failed", ...)`；删除 settings。
- `RunOutcome.info["sandbox"] = {applied, mechanism, mode, violations, settings_removed}`；结果文本追加 D7 的 `[sandbox]` 行。
- `ShellTask` 加 `violations: list`，`tasks()` 列表带出。
- 新错误码：`sandbox_unavailable`、`sandbox_start_failed`、`sandbox_required`。

**任务 3 · `feat: Job Object 配额`**

- `_attachJob(proc, name, *, max_memory_mb, max_processes)`；内存上限退出 → `memoryLimitNote`。`coversSandboxTree` 按 P0 #6 结论填。

**测试（全部用假 srt，不依赖本机安装）**：`tests/sandbox_fakes.py` 提供一个 Python 脚本当 wrapper：解析 `--settings`，把 argv 与 settings 记到文件，执行剩余 argv，按环境变量决定是否在 stderr 追加 `<sandbox_violations>` 块 / 直接 `exit 2` 不跑命令。`resolveSrt()` 用 monkeypatch 指到 `[sys.executable, fake]`。用例：argv 形态正确、settings 内容与 policy 一致、命令退出后 settings 被删、违规被解析进 `info.sandbox`、假 srt 直接退出 → `sandbox_start_failed`、`required` + 不可用 → `sandbox_unavailable`、`available` + 不可用 → 降级且 `applied=false`、`mode=off` 时 argv 与改动前逐字相同。

验证：`./.venv/Scripts/python.exe -m pytest tests/test_sandbox_spawn.py tests/test_shell_process.py tests/test_shell_lifecycle.py -q`

### P3 · 工具层与权限（分支 `feat/sandbox-policy-from-workspace`）

**文件**：`tool_runtime/builtin/shell.py`、`tool_runtime/permissions.py`、`tool_runtime/errors.py`、`server.py`、`tests/conftest.py`、`tests/test_tool_shell.py`、`tests/test_sandbox_tool.py`。

**任务 1 · `feat: 从 Workspace 生成 SandboxPolicy`**

- `tool_runtime/sandbox_policy.py`：`policyFromContext(context, *, allowed_domains, allow_git_config, agent_home, sessions_dir)` 按 D4 展开（这里允许 import `workspace`）。敏感路径来源与 `PermissionManager` 同一份 `DEFAULT_SENSITIVE_PATTERNS`，避免两套名单。

**任务 2 · `feat: dangerously_disable_sandbox 与 allowed_domains`**

- Bash schema 新增两个可选字段；`validate_input` 校验域名格式（`host[:port]`，允许 `*.` 前缀，≤ 20 个）。
- `check_permissions` 末尾追加 D6 的语义；`deciding_input_fields` 加上这两个字段。
- `call()` 组装 policy 并传给 `run()`。

**任务 3 · `feat: 能力报告与测试隔离`**

- `server.py` `/workspace/capabilities` 带出 `shell.sandbox`；`workspace/sandbox.py` 的 `notes` 改口径。
- `tests/conftest.py` 的 `_isolated_shell_runtime` 强制 `BUG_REPAIR_AGENT_SANDBOX=off` 并清掉 `..._SANDBOX_*`，保证现有 670 条用例行为不变；改三处 `sandbox is False` 断言为 `sandbox["mode"] == "off" and sandbox["available"] is False`。
- `tests/test_sandbox_real.py`：**opt-in** 真实沙箱用例（`skipif` 没有 `BUG_REPAIR_AGENT_TEST_SANDBOX=1`），跑 P0 #3 / #4 / #6 / #8 的断言。

验证：`./.venv/Scripts/python.exe -m pytest -q`；再 `BUG_REPAIR_AGENT_TEST_SANDBOX=1 ./.venv/Scripts/python.exe -m pytest tests/test_sandbox_real.py -q`。

**P3 实测验收（直接调 Shell Runtime，不经过模型，结果确定）**

```bash
./.venv/Scripts/python.exe - <<'PY'
from shell_runtime import ShellRuntime
from shell_runtime.sandbox import SandboxPolicy
from tool_runtime.sandbox_policy import policyForRoots
rt = ShellRuntime()
cases = [
    ("echo ok",                         None),
    ("cat ~/.ssh/id_rsa",               None),   # 期望：sandbox violation deny read
    ("touch ~/bra_sbx_probe",           None),   # 期望：deny write；家目录里没有该文件
    ("./.venv/Scripts/python.exe -c \"import requests; requests.get('https://example.invalid', timeout=5)\"", None),  # 期望：403 / violation
]
for cmd, extra in cases:
    r = rt.run(cmd, ".", "sbx-accept", sandbox=policyForRoots(["."]))
    print(r.exit_code, r.info.get("sandbox"), "\n", r.text[-400:], "\n---")
PY
```

四条都应 `applied=true`，后三条的 `violations` 非空，家目录无 `bra_sbx_probe`。再经 `/chat` 让模型跑一次 `pytest -q tests/test_token_models.py`，transcript 里 `sandbox.applied=true`。

### P4 · 文档与基线（分支 `docs/windows-sandbox`）

- 新建 `SANDBOX.md`：架构、策略映射、三档模式、安装与撤销、平台限制（Schannel / 读不跨会话隔离 / 写授权保留 / alpha）、能力报告字段、测试方式。
- 更新 `WORKSPACE.md` §11（"Windows 未接入" → 改为"Bash 子进程经 srt-win；文件工具仍无沙箱"）、`TOOL_RUNTIME.md` §5 错误码与 §6 能力清单、`AGENTS.md` 基线。

---

## 6. 测试矩阵

| 文件 | 覆盖 | 依赖 |
|---|---|---|
| `test_sandbox_policy.py` | 策略渲染金标准、路径去重、`wrapArgv` 无 shim、`parseViolations`、`resolveSrt` 缺失路径、`probe` 打桩 | 纯函数，全平台 |
| `test_sandbox_spawn.py` | argv 形态、settings 生命周期、违规回传、启动失败分类、三档模式、`off` 时逐字不变、配额字段 | 假 srt |
| `test_sandbox_tool.py` | `policyFromContext`、`dangerously_disable_sandbox` 三态、`allowed_domains` 校验、transcript 的 `sandbox` 字段、bypass 不放宽沙箱 | 打桩 `ShellRuntime.run` |
| `test_sandbox_real.py` | P0 #3 / #4 / #6 / #8 的断言 | **opt-in**，本机装好 srt |
| 现有 `test_shell_*` / `test_workspace_api.py` | 行为不变（`Sandbox=off`） | 无 |

安全用例断言**实际结果**：文件在不在、网络通不通、`tasklist` 有没有残留、审计与 transcript 里没有密钥。

---

## 7. 已知坑位（执行 AI 必读）

1. **不得经 `srt.cmd` / `npx` 调 srt**：会引入 cmd.exe，模型命令里的引号与 `&` 能在沙箱之外注入。只走 `node <entry.js>`。
2. `windows-install` 是提权的机器级变更，**用户亲自执行**；agent 只能给命令和撤销方法。
3. npm 全局目录在 WorkBuddy 的 Node 版本目录下，WorkBuddy 升级 Node 后包会消失：安装后把 entry 绝对路径写进 `BUG_REPAIR_AGENT_SANDBOX_ENTRY`，`probe()` 找不到时如实报 `available=False`。
4. Schannel 类工具在沙箱内无法 HTTPS：`curl.exe`、`Invoke-WebRequest`、`dotnet restore`、`winget`。验收用 `.venv` 的 Python + requests；给模型的 Bash 描述里写明"用 Python 做 HTTP 请求"。
5. Git 凭据管理器（.NET）大概率走 Schannel：沙箱内 GitHub HTTPS 推送/克隆私有库会失败。SSH 需要 `~/.ssh`（被 denyRead）。**沙箱内不做需要凭据的网络写操作**，这与参考实现一致。
6. 沙箱以 `srt-sandbox` 身份运行：`git status` 会报 dubious ownership → `git.safeDirectories`；产物归属与用户能否删除见 P0 #7，结论回填后决定要不要在 `_finalize` 里补 ACL。
7. ACL 写授权跨会话保留、读不跨会话隔离：共享机器上另一个用户的沙箱会话能读同一 root。写进 `SANDBOX.md`。
8. srt 对**存在但不合法**的 settings 直接报错（不存在才用默认）：渲染层要有金标准测试，写文件用原子写。
9. `denyWrite` 优先于 `allowWrite`，但 `allowRead` 优先于 `denyRead`，两者方向相反；scratch 放行靠后者，别写反。
10. TaskStop / CTRL_BREAK 对 `srt-sandbox` 身份的进程可能 ACCESS_DENIED；杀 `node` 后靠 srt-win 自己的 Job 收尾——P0 #6 是 go/no-go 项，不是可选项。
11. 现有三处 `sandbox is False` 断言要改成新结构；conftest 必须强制 `Sandbox=off`，否则开发机装了 srt 后现有用例会被沙箱包住而变慢或失败。
12. 真实沙箱用例是 opt-in：CI 的 windows runner 没法做提权安装，默认 skip，跳过数会 +1 组；`AGENTS.md` 基线按本机数字注明原因。
13. `probe()` 结果缓存 60 s；安装/卸载后要重启服务才生效，文档里写。
14. 代理端口段 `60080–60089` 与 `allowLocalBinding` 都是安装时决定的，策略文件改不了；需要本地起服务的命令要么用 `--allow-loopback` 重装，要么走 `dangerously_disable_sandbox`（需审批）。

---

## 8. 需要用户拍板的决策

| # | 问题 | 建议 |
|---|---|---|
| (a) | 默认模式 `off / available / required` | **`available`**：装了就包，没装就降级并标注；等 P0 全过且跑稳一阵再切 `required` |
| (b) | 是否执行提权 `windows-install` | 由你决定；不执行则本计划停在 P1（策略层可测，但没有真实沙箱） |
| (c) | `windows-install` 是否带 `--allow-loopback` | **不带**：agent 跑的命令没有正当理由连本机其他端口 |
| (d) | 默认网络 allowlist | §4 D4 的开发名单；`pip` / `npm` / `git` 装依赖够用，别的按调用追加 |
| (e) | Job 配额默认值 | 内存 2048 MB、进程 256；`0` 不限 |
| (f) | 安装位置 | 建议用系统 Node 而不是 WorkBuddy 自带 Node 做全局安装；装完把 entry 路径固定到环境变量 |

---

## 9. 合并、基线与文档

- 分支顺序：`test/sandbox-spike` → `feat/sandbox-policy` → `feat/sandbox-spawn` → `feat/sandbox-policy-from-workspace` → `docs/windows-sandbox`。**合并由人确认**，agent 不自行 merge / push。
- 闸门：`./.venv/Scripts/python.exe -m pytest -q` 全绿，跳过数不超过基线（opt-in 用例按 §7 第 12 条说明）；P3 末尾的四条实测通过。
- 文档口径统一：**沙箱只包 Bash 子进程；agent 主进程与 Read / Write / Edit 不在沙箱内；Windows 后端是 alpha；没有来自 SRT 的资源配额。**

---

### P0 结论（部分回填，2026-12-03）

**已核实（无需提权，可直接采信）**

| # | 结果 | 对实现的影响 |
|---|---|---|
| 1 | 项目内安装成功：`npm install --prefix .sandbox-runtime @anthropic-ai/sandbox-runtime@0.0.83`；`package.json.bin = {"srt": "dist/cli.js"}`；`node <entry> --version` → `0.0.83` | **不改 vendor 目录**：装到 `<repo>/.sandbox-runtime/`（已加入 .gitignore），entry 固定为 `.sandbox-runtime/node_modules/@anthropic-ai/sandbox-runtime/dist/cli.js`。本机无系统 Node，全局安装会落在 WorkBuddy 的 Node 版本目录里，升级即失效 |
| 11 | 未安装时签名：**exit 1**，stdout 为空，stderr 首行 `Error: Sandbox dependencies not available: Sandbox user is not provisioned (user=false, cred=false).` 并附带 `windows-install` 提示 | D5 判定不能只看退出码；"哨兵缺席 + stderr 无 `<sandbox_violations>`" 才可靠。`probe()` 用 `not provisioned` 关键字识别 `reason=not_provisioned` |
| 13 | `C:\` 与 `E:\` 都是 **NTFS** | ACL 隔离前提成立 |
| — | CLI 形态：`srt [options] [command...]`，`-s/--settings <path>`，子命令只有 `windows-install` / `windows-uninstall` | `wrapArgv` 用 `--settings <p> -- <argv>`；没有可用的 `user status`，`probe()` 改用 `node <entry> echo srt-probe` 作等价探测（缓存 60 s） |

**被提权安装阻塞（待用户执行 `windows-install` 后回填）**：#2、#3、#4、#5、#6、#7、#8、#9、#10、#12。其中 **#6 是 go/no-go 项**。#14 只在 #6 失败时才需要评估。

**Go / No-Go 状态：未判定**（缺 #3/#4/#6/#8）。

---

### P0 结论（第二轮，安装后实测，2026-12-03）

用户已执行 `windows-install`：`srt-sandbox` 账户 + `sandbox-runtime-users` 组 + WFP 4 条过滤器（端口段 60080-60089）+ profile 读授权（55 目录 / 71 排除 / 56 跳过，耗时 68 s）。

| # | 结果 | 说明 |
|---|---|---|
| 1 | ✅ | entry = `dist/cli.js`，`node <entry> --version` → `0.0.83`；项目内安装 |
| 2 | ✅ | 沙箱内 `whoami` → `...\srt-sandbox`，身份切换生效 |
| 3 | ✅ | **网络围栏**：`pypi.org` → 200；`example.com` → `ProxyError: Tunnel connection failed: 403 host is not on the allow list` |
| 4 | ◐ | 写 root 内成功；**`denyRead` 在 profile 内任何路径都会挂死（>25 s 无响应）**；`denyRead` 在 write root 外（`E:\software`）直接失败：`srt-win acl grant --persistent exited 1` |
| 5 | ✅ | 单次启动开销 **≈1.5 s**（`echo hi`，低于 2 s 阈值） |
| 6 | ✅ | **TaskStop 能杀干净**：Job attach 后 `sleep 300` 残留 0；`graceful=true`、`treeKill=job`，无 `srt-win` 残留 |
| 7 | ✅ | 沙箱产物属主 `srt-sandbox`，宿主用户可删除 |
| 8 | ✅ | **沙箱内 pytest 通过**（8 passed / 12.6 s）。根因是 deepeval 的 pytest 插件在收集前读 `.env` / `.env.local`；命令环境加 `DEEPEVAL_DISABLE_DOTENV=1` 即可，conftest 里设置太晚（插件先加载） |
| 9 | ✅ | 沙箱已自带重定向：`HOME=/e/<project>`、`TEMP=/tmp`；D10 大部分不必再做 |
| 10 | 未测 | git / dubious ownership 未验证 |
| 11 | ✅ | 无 provision 时 exit 1 + 明确签名；settings 不合法时 exit 1 并拒绝降级 |
| 12 | ◐ | schema 支持 `{path, literal: true}` 显式字面量；glob 行为未测 |
| 13 | ✅ | C: / E: 均为 NTFS |
| 14 | — | #6 通过，不需要 AppContainer 备选 |

**Go / No-Go：#3、#4、#6、#8 全部通过 → 可以进入 P2。**

补充实测（推翻先前猜测）：

- **不需要 `--profile-exclude`**：安装时的 profile 授权只覆盖工具目录，不是整个 profile。沙箱内实测 `.ssh` / `.aws` / `Desktop` / `~/.bug_repair_agent` 全部 **Permission denied**，而 `AppData\Roaming\npm` 可读。agent 状态目录本来就看不见。
- **D10（HOME/TEMP 重定向）基本不用做**：srt 已自带（`HOME=/e/<project>`、`TEMP=/tmp`）。
- 包裹形态最终确定为 **`-c "<bash绝对路径> <脚本文件绝对路径>"`**：脚本写进 scratch，命令行里只有两个无空格路径，避免 `cmd /d /s /c` 对引号与 `&` 的解析。

三条会改变实现的结论：

1. **包裹方式必须改**：`-- <argv>` 会被 srt 用空格拼成含空格的单 token，再被 `cmd /d /s /c` 打碎（`'E:' 不是内部或外部命令`）。正确入口是 **`-c "<bash路径> <脚本路径>"`**（`-c` 不转义、原样交给 cmd）；两个路径都必须**不含空格**且用反斜杠（`C:\Program Files\...` 会失败，需 8.3 短路径或改用无空格 bash）。
2. **`denyRead` 在 Windows 上基本不可用**：profile 内路径必挂死；write root 外路径直接 acl 失败。凭据目录已由安装时的 profile exclusion 兜底；但 **agent home（`~/.bug_repair_agent`）在 profile 内，无法用 denyRead 隐藏** —— 要么重装时加 `--profile-exclude`，要么把 home 移出 profile。
3. **沙箱内跑 pytest 会被 `.env` 读失败打断**：需要在测试侧先注入 dummy 环境变量（不 import 前读 .env），或让 `.env` 对沙箱只读授权（等于放弃这层保护）。


