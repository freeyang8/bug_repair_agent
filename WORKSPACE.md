# Workspace：工作空间与文件访问安全体系

> 一句话：**WorkspaceRegistry 定义"项目分组与会话归属"，有效工作目录定义
> "相对路径、文件视图与写边界"，Path Resolver 确定"路径真正指向哪"，
> Permission Manager 决定"这次操作是否被授权"，工具校验"具体文件操作是否合法"，
> OS Sandbox 在系统层兜底。六层协同，互不替代。**

`workspace/` 与 `tool_runtime/`、`agent_logging/`、`token_management/`、`compaction/` 平级。
路径安全的实现只有一份：`workspace/paths.py`，`tool_runtime/paths.py` 只做兼容再导出。

---

## 0. 2026-12 重构：三层身份分离

```text
WorkspaceRecord（持久注册表，id / canonical path / title / order / sessionIds）
        │  项目分组与会话归属
        ▼
SessionHeader（不可变）  header.cwd = 会话创建时的原始项目
        │
        ▼
WorkspaceContext        cwd = 当前有效工作目录（Host-only 可移动）
        │  相对路径 / 文件视图 / sandbox workspace-write 边界
        ▼
Tools / Sandbox         所有写操作按有效目录重新解析 containment
```

关键规则：

- Workspace 归属只认 `header.cwd` 的 canonical 路径，**不随有效目录移动**；
- 有效工作目录只能由 Host 的 `POST /workspace/{sid}/cwd` 切换；
- Bash 的 `cd` 不持久化，模型不能移动写边界；
- 删除 Workspace 只删注册记录，不删目录、文件或会话历史；
- 重新添加同一目录会创建**全新** Workspace，旧会话不会自动回来。

## 1. 六层职责

```text
Workspace Registry     WorkspaceRecord / 顺序 / 会话归属 / 归档 / 置顶
      ↓
Workspace Manager      会话级有效工作目录 + 追加目录 + 权限开关 + 信任状态
      ↓
Path Resolver          相对→绝对、canonical/realpath、拼写全集、不存在的目标
      ↓
Boundary Checker       在不在工作根内；敏感路径（即使根内也拒绝）
      ↓
Permission Manager     allow / ask / deny、模式、符号链接、内容策略
      ↓
Tool Validation        Read/Write/Edit 各自的文件类型、读后写、stale、唯一匹配
      ↓
OS Sandbox             系统调用层限制（Bash 子进程；文件工具见第 11 节）
```

`readFileState`（读后写 / staleness）仍在文件工具状态层，不属于 Workspace；
它只借用 Workspace 提供的**路径身份**（同一个 canonical 路径）。

---

## 2. 数据结构

```python
WorkspaceRecord(frozen)          # 持久注册表里的一条项目
  id               # UUID，不是路径
  path             # canonical realpath，唯一性依据
  title            # 展示名，默认路径最后一段
  session_ids      # 有序会话账户
  created_at / updated_at

WorkspaceContext(frozen)
  session_id, task_id
  cwd              # 当前有效工作目录，只有 Host 能切换
  original_cwd     # SessionHeader.cwd，不可变
  workspace_id     # 所属 WorkspaceRecord；空串 = 未分组
  additional       # tuple[WorkspaceDirectoryEntry]，用户显式授权的追加目录
  restricted       # 只允许工作根内读写
  trust_status     # trusted / untrusted / unknown（默认 unknown，fail-closed）
  permissions      # WorkspacePermissions(mode, block_*)
  sandbox_mode     # read-only / workspace-write / danger-full-access
  extra_writable_roots  # runtime-only 额外写根，不落盘

WorkspaceDirectoryEntry(frozen)
  path             # 用户输入规范化后的绝对路径
  canonical_path   # realpath（去重、判覆盖都用它）
  source           # cli / user / session
  added_at
```

`ToolContext` 是**一次调用的副本**，不是权威状态：它携带 cwd、additional、
restricted、permission_mode、`block_reads_outside` / `block_writes_outside`、
`trust_status`、`original_cwd` 以及 `workspace` 引用。`ToolRuntime.context_for_call()`
每次调用都从 Manager 重新取，因此：

- 不存在全局可变 cwd，也不会调用 `process.chdir()`；
- 会话 A 切换目录不影响会话 B；
- 同一进程里 10 个并发会话各有各的工作根。

**Task 规则（已明确）**：同一会话内的多个任务共享追加目录（它们是用户对会话的授权），
`task_id` 仅记录在上下文里用于审计；跨会话一律隔离。

---

## 3. 生命周期

| 时机 | 行为 |
|---|---|
| 进程启动 | `server.lifespan` 创建 Manager 与 Registry；Registry 加载/恢复两写标记，首次启动从 SessionHeader 做一次 bootstrap |
| 默认 Workspace | 仅当 registry 与 Session 历史都为空时创建，路径来自 `BUG_REPAIR_AGENT_CWD`；删除后不再自动重建 |
| 新会话创建 | `POST /sessions` 写不可变 SessionHeader；`workspace_id` 与 `cwd` 互斥；只有显式 `workspace_id` 才 attach |
| 新会话首次触达 | 创建上下文：读 header、套用（可信的）项目配置、落盘、写 `workspace_initialized` 审计 |
| 后续每次调用 | `ToolRuntime.context_for_call()` 从 Manager 取快照；`/chat` 每轮先 `ensure_working_directory` |
| 切换 cwd | 先 dry-run 目标项目规则（坏 JSON → 拒绝），再只改 `cwd`；`original_cwd` 与 `workspace_id` 不动，写 `cwd_changed` |
| 追加/删除目录 | 校验 → 授权 → 更新 → 落盘 + 审计 |
| 额外写根 | runtime-only，只对当前 live session 生效；resume/fork 后需重新注册 |
| Session 恢复 | 从 `<sessions>/<sid>.workspace.json` 读取；失效 cwd 先回原始项目，再回落默认目录；追加目录失效则剔除 |
| 原始项目也缺失 | `WORKING_DIRECTORY_UNAVAILABLE`，每个模型 turn 都拒绝（包括纯聊天） |
| `DELETE /session` | 清消息；有效目录回到原始项目，写 `workspace_reset` |
| 上下文压缩 | **不影响** Workspace：Context 由 Manager 持有，不来自消息历史 |

持久化文件与会话消息同目录（`sessions/<sid>.workspace.json`），`GET /sessions` 只认
列表型 JSON，不会把工作空间当成会话。

---

## 4. Path Resolver

- `expand_path`：空路径回落 cwd，相对路径拼 cwd，`abspath` 折叠 `.` / `..`（不解析链接）
- `canonical_path`：`os.path.realpath`，解析符号链接与 `..`
- `canonical_for_write`：目标不存在时先找**最近存在的祖先**，解析其真实路径，再安全拼接尾部
- `path_spellings`：原样 / 正斜杠 / 小写（Windows）/ 真实路径
- `spellings_contained`：**每一种拼写都必须落在某个工作根内**
- `containing_root`：返回命中的工作根
- `is_path_under`：写围栏 containment。以 realpath 为准；**lexical 在根内但
  realpath 在根外 ⇒ 拒绝**；根自身是符号链接时先解析根；最后才用 `dev + ino`
  确认"目标与根是同一文件系统对象"
- `fully_qualified_path` / `realpath_normalize`：Workspace 身份的唯一 canon；
  相对路径与 Windows drive-relative（`C:work`）直接拒绝
- 平台差异：跨盘符不存在相对路径（`same_drive` / `drive_of`）、UNC（`is_unc_path`）、
  大小写不敏感（`normcase`）、Junction/Reparse Point（由 realpath 解析）

**禁止字符串前缀判断**：`D:/proj/root` 与 `D:/proj/root-outside` 前缀相同但不同目录，
边界判断一律用 realpath + 分隔符比较。

---

## 5. 访问限制矩阵

| 开关 | 读根外 | 写根外 | 说明 |
|---|---|---|---|
| 默认（`acceptEdits`） | ask | ask | 保持历史行为 |
| `restricted=true` | deny | deny | 硬边界，allow 规则也绕不过 |
| `blockFileToolReadsOutsideWorkingDirectories` | deny | ask | 只限制读 |
| `blockWritesOutsideWorkingDirectories` | ask | deny | 只限制写 |
| 三者同时 + `bypassPermissions` | deny | deny | bypass 不解除工作根边界 |

拒绝文案带可执行建议：

```text
Writing outside the working directory is blocked: D:/x/a.txt
The path is outside the working directories. Ask the user to add this directory with /add-dir.
```

---

## 6. 权限模式

| 模式 | 语义 |
|---|---|
| `default` | 普通操作按规则询问 |
| `acceptEdits`（默认） | 工作根内自动接受编辑，根外询问 |
| `plan` | 禁止任何写入 |
| `dontAsk` | 需要询问的操作直接拒绝（不弹授权） |
| `auto` | 根内等同 `acceptEdits`；其余 ask 交给分类器，不可用即拒绝（fail-closed） |
| `bypassPermissions` | 跳过普通交互式确认；**不**跳过敏感路径、叶子符号链接、工作根边界、PermissionRequest Hook 与沙箱；需要额外开关 |

`bypassPermissions` 默认不可用：`BUG_REPAIR_AGENT_ALLOW_BYPASS=1` 或
`--dangerously-skip-permissions` 才能启用，否则构造与切换都返回
`bypass_not_allowed`（HTTP 403）。规则语法、审批通道与事件见 `PERMISSIONS.md`。

判定顺序固定：deny 规则 → 敏感路径 → 叶子符号链接 → plan → 工作根边界 →
ask 规则 → allow 规则 → 模式。deny 永远优先。

---

## 7. 敏感路径

即使落在工作根内也拒绝：

- `**/.ssh/**`、`**/.aws/**`、`**/.gnupg/**`、`**/.kube/config`、`**/id_rsa`、
  `**/id_ed25519`、`**/.netrc`、`**/credentials.json`
- `**/.env`、`**/.env.*`
- `**/.bug_repair_agent` 及其下所有文件（Trust 记录、成本、审计、超大工具结果）
- 运行时动态追加：`BUG_REPAIR_AGENT_HOME/**`、`SESSIONS_DIR/**`

匹配对象是**原始路径 + 规范化路径 + 真实路径 + 文件名**，因此
`link -> ~/.ssh/id_rsa` 这种"表面路径干净"的链接同样会被拦。

`PermissionManager(sensitive_patterns=...)` 显式传入表示**完全替换**默认策略
（此时不再追加动态目录），测试依赖这一语义。

---

## 8. Workspace Trust

- 存 `<home>/trust.json`，按项目真实路径记录 `trusted / untrusted / unknown`
- 默认 `unknown`，按不可信处理（fail-closed）
- 项目配置读 `<cwd>/.bug_repair_agent/settings.json`，**只有 trusted 才采纳**
- 本机私有配置读 `<cwd>/.bug_repair_agent/settings.local.json`，同样只有 trusted 才采纳
- 采纳时只能**收紧**：`block*` 开关、`restricted=true`、`permissions.ask / deny` 规则
- 项目配置里的 `mode`、`additionalDirectories`、`hooks` 一律忽略并审计；
  `permissions.allow` 同样忽略并记 `project_rule_ignored`
- Trust ≠ 目录授权：项目可信也不代表能读写工作根之外的路径

---

## 9. 工具集成

```text
模型 tool_call
  → DispatcherTool（保留 tool_call_id）
  → ToolDispatcher.execute
      解析 → 启用 → Schema → validate_input → check_permissions
      → PreToolUse Hook（改写输入会重新校验 + 重新判权限）
      → instance.call
  → ResultManager（预算 / 截断 / 持久化）
```

三个工具都只用 `ToolContext`（由 Workspace 生成）与同一个 `PermissionManager`：

- `Read`：边界 → 敏感 → 规则 → 读取（文本/图片/PDF/Notebook）→ `readFileState`
- `Write`：边界 → 敏感 → 叶子链接 → 规则 → 读后写/stale → 写事务 → **落盘前复查** → 原子写
- `Edit`：同上 + 唯一匹配 / `replace_all` / CRLF 与 `\uXXXX` 兼容

**TOCTOU 处理**：`write_transaction(pre_write_check=...)` 在 `atomic_write` 之前再跑一次
`check_write`，只认硬性拒绝。这收窄了"检查后链接被换掉"的窗口，但没有消除：
本项目用 `open`/`os.replace` 而非目录句柄（`O_DIRECTORY`）打开，Windows 上尤其如此。
**不声称已完全防护竞态。**

---

## 10. 接口与 CLI

HTTP（全部在服务端判定，前端只发起）：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/workspace/capabilities` | 沙箱能力、模式、敏感模式、项目配置路径 |
| GET | `/workspace/{sid}` | cwd / original_cwd / roots / 追加目录 / restricted / trust / 权限 |
| POST | `/workspace/{sid}/directories` | `/add-dir`：`{"path": "..."}` |
| DELETE | `/workspace/{sid}/directories?path=` | 移除追加目录（当前 cwd 拒绝） |
| POST | `/workspace/{sid}/cwd` | 切换工作目录 |
| POST | `/workspace/{sid}/permissions` | restricted / mode / 两个 block 开关 |
| POST | `/workspace/{sid}/trust` | trusted / untrusted / unknown |
| GET | `/workspace/{sid}/audit?limit=` | 审计事件 |
| GET | `/approvals/{sid}/pending` | 挂起的审批请求 |
| POST | `/approvals/{sid}/{aid}/decide` | `allow_once / allow_always / deny_once / deny_always` |

Workspace 注册表与文件视图：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/workspaces` | 记录、顺序、归档/置顶集合、默认工作区 |
| POST | `/workspaces` | 注册已存在目录；重复 canonical 路径返回原记录 |
| PATCH | `/workspaces/{id}` | 重命名 |
| DELETE | `/workspaces/{id}` | 只删注册记录，不删目录/会话 |
| POST | `/workspaces/{id}/insert-before` | 调整顺序 |
| POST | `/workspaces/{id}/sessions` | 显式把已有会话 attach 到工作区 |
| POST | `/sessions` | 创建会话身份：`workspace_id` 与 `cwd` 互斥 |
| POST | `/sessions/{sid}/archive` / `unarchive` | 归档/取消归档 |
| POST | `/sessions/{sid}/pin`、DELETE 同路径 | 置顶/取消置顶 |
| POST | `/workspace/{sid}/sandbox` | `read-only / workspace-write / danger-full-access` |
| POST | `/workspace/{sid}/writable-roots` | 注册 runtime-only 额外写根 |
| GET | `/workspace/{sid}/files` | 目录列表（锚定有效工作目录） |
| GET | `/workspace/{sid}/files/tree` | 目录树 |
| GET | `/workspace/{sid}/files/read` | 只读文本预览（分页 + 字节上限） |
| GET | `/workspace/{sid}/files/search` | 工作区内文本搜索 |
| GET | `/workspace/{sid}/files/stat` | 文件元数据 |
| GET | `/workspace/{sid}/files/download` | 下载（仍做 containment 校验） |
| GET | `/fs/list` | Host 目录选择器；仅本地请求，只列目录 |

错误码映射：`duplicate_directory` / `directory_already_covered` / `cannot_remove_cwd` → 409，
`not_authorized` / `sensitive_path` / `bypass_not_allowed` → 403，`not_found` → 404，其余 400。
审批端点：`approval_not_found` → 404，`approval_already_decided` / `approval_expired` → 409。

CLI：

```bash
python run.py --cwd D:/Projects/App --add-dir D:/Projects/Shared \
              --restricted --permission-mode acceptEdits --trust trusted \
              --allow 'Bash(pytest:*)' --deny 'Bash(rm:*)'
```

参数经环境变量传给服务进程（`uvicorn.run("server:api")` 会按字符串再导入模块，
进程内全局变量在 reload / 子进程场景会丢）。

前端：右侧面板"工作空间"区块可查看工作根、添加/移除目录、开关 restricted。

---

## 11. OS Sandbox：诚实的能力说明

**文件工具**在**当前进程内**用 Python 直接读写，没有把执行放进子进程，因此：

- Linux `bwrap`、macOS `sandbox-exec` 需要"启动被沙箱包裹的子进程"才生效 → **未实现**
- 路径型适配器 `NullSandbox`：`available=False`、`mechanism=none`，**不拦截也不假装拦截**

**Bash 子进程**（Shell Runtime）在 **Windows 上已接入 srt-win 沙箱**：
WFP 出口围栏（按 `srt-sandbox` 账户 SID 匹配）+ 写受限令牌 + 显式 NTFS ACL，
网络默认全拒、只通 allowlist，写只允许 Workspace roots + scratch。
详见 `SANDBOX.md`。Linux / macOS 后端未实现。

接口已就位：`setSandbox(adapter)`、`checkAccess(path, access)`、`sandboxPlan(roots)`。
把文件工具执行改成子进程（或容器）时，实现一个适配器并把 Workspace Roots 作为
可读写目录传入即可。沙箱拒绝会以 `sandbox_violation` 结构化返回给模型。

**对文件工具而言，应用层 Workspace + 权限仍是唯一防线**；不要把这个项目描述成
"整个 agent 都在 OS 沙箱里"——沙箱只包 Bash 拉起的命令。

---

## 12. 审计

每个会话 `<home>/audit/<sid>.jsonl`，字段 allowlist：
`event / tool / requested_path / absolute_path / canonical_path / decision /
reason / matched_rule / restricted / workspace_root / source / detail`。

事件：`workspace_initialized`、`workspace_restored`、`workspace_reset`、`directory_added`、
`directory_removed`、`workspace_directory_dropped`（目录失效）、`workspace_cwd_missing`、
`cwd_changed`、`permissions_updated`、`trust_changed`、`path_access_decided`、
`project_settings_applied / ignored / partially_ignored`、`workspace_persist_failed`。

**绝不写入文件内容、密钥、Traceback。** 有专门用例断言 marker 不出现在审计文件里。

---

## 13. 能力清单

**已实现**
- WorkspaceContext（cwd / originalCwd / 追加目录 / restricted / trust / 权限）
- 会话隔离、无 `process.chdir()`、Session 持久化与恢复（失效目录自动剔除）
- WorkspaceManager：初始化 / 切换 / 追加 / 删除 / 查询 / 规范化 / 校验 / 恢复
- Path Resolver：相对/绝对、`.`/`..`、真实路径、拼写全集、不存在的目标、跨盘符/UNC
- 边界检查（realpath + 分隔符）、敏感路径（含动态状态目录）、叶子符号链接
- 权限模式 6 种、allow/ask/deny 规则、restricted 与两个独立 block 开关
- 五层权限规则（user / project / local / cli / session）与文本语法；会话层规则随重置清空
- 审批通道（HTTP + 前端卡片）、两类权限 Hook、`auto` 分类器、bypass 额外开关
- Workspace Trust + 项目配置（只收紧）
- Read / Write / Edit 统一接入；写入前二次复查；沙箱适配接口
- `/add-dir` 等 HTTP 接口、CLI 参数、前端面板、审计查询

**部分实现**
- OS Sandbox：仅接口与诚实的能力报告，无可执行的系统级隔离
- TOCTOU：落盘前复查，未用目录句柄，存在残余竞态
- Task 隔离：同会话共享追加目录（已明确规则），无独立任务级目录集
- 项目级 Hooks：配置里的 `hooks` 被识别但忽略（本项目没有 Hook 平台）

**暂未实现（超范围）**
- Git Root 自动识别（**刻意不做**：Git Root ≠ 工作根）
- 多用户身份与按用户隔离（当前隔离粒度是会话）
- `/add-dir` 对话内斜杠命令（入口为面板 / HTTP / CLI）
- 目录句柄式写入、Windows AppContainer

---

## 14. 测试

```bash
./.venv/Scripts/python.exe -m pytest tests/test_workspace_*.py -q
./.venv/Scripts/python.exe -m pytest -q          # 全量
```

覆盖：上下文隔离、无 chdir、目录增删去重/覆盖/文件/缺失/未授权、cwd 失效与目录失效恢复、
`..` 逃逸、前缀兄弟目录、Junction 逃逸、不存在目标的真实路径、restricted 与两个 block
开关的独立性、dontAsk/auto、bypass 不绕敏感与链接、项目信任三态、审计字段与内容泄漏、
沙箱拒绝、HTTP 全流程、CLI 参数、系统提示注入。

安全用例断言的是**文件系统实际结果**（文件是否存在、内容是否变化），不只是权限返回值。

---

## 15. 2026-12 WorkspaceRegistry 落地清单

### 15.1 持久化与恢复

- 文件：`<sessions>/workspaces/registry.json`（records）+ `state.json`（全局顺序/归档/置顶/默认工作区）。
- create/delete 都是两写：先写 `pendingMutation`，再写记录/顺序；启动时只完成或回滚被标记的那次操作。
- 没有 marker 却出现顺序引用缺失记录、重复 canonical path、同一会话被两个 workspace 记账 → `registry_corrupt`，fail loud。
- create 要求 fully qualified、已存在目录；canonical 重复返回原记录；标题默认取路径最后一段。
- 删除只删注册记录与顺序，不删目录、文件、SessionHeader 或会话历史。
- 重新添加同一目录生成新 Workspace；旧会话不会自动回来。

### 15.2 会话归属与有效目录

- `SessionHeader.cwd` 存 `<sessions>/<sid>.header.json`，一旦写入不覆盖。
- Workspace 归属只在三种时机写入：首次 bootstrap、`POST /sessions` 带 `workspace_id`、`POST /workspaces/{id}/sessions`。
- `WorkspaceContext.cwd` 是有效目录；切换它不改 header、不改 workspace_id、不迁移 transcript。
- `/chat` 每轮先校验有效目录：失效 → 回原始项目；原始项目也失效 → 拒绝所有 turn。
- Bash 的 `cd` 只影响本次命令进程；`cwd_change=not_persisted`。

### 15.3 文件视图与目录选择

- `/workspace/{sid}/files*` 全部以有效目录为根，`..`、绝对路径越界、符号链接逃逸、敏感路径都会被拒绝。
- 列表/树最多 2000 项；预览单页 2 MiB、单文件 16 MiB；搜索单文件 2 MiB、最多 200 条。
- 预览拒绝 NUL / 非 UTF-8；下载仍走同一套 containment 校验。
- `/fs/list` 是 Host 目录选择器，不是 Agent 工具：仅 loopback 请求、只列目录、隐藏敏感目录、默认根为主目录/项目根/盘符根，可用 `BUG_REPAIR_AGENT_BROWSE_ROOTS` 收紧。

### 15.4 沙箱与资源限制

- `sandbox_mode`：
  - `read-only`：拒绝一切写入与非只读命令；
  - `workspace-write`（默认）：写边界 = 有效目录 + 追加目录 + runtime 额外写根；根外按权限模式 ask/deny；
  - `danger-full-access`：不限制根边界，但敏感路径仍拒绝。
- `tool_runtime/danger.py` 对 `rm -rf /`、`rm -rf ~`、`mkfs`、`dd of=/dev/*`、`shutdown`、`curl|bash` 等做**不依赖审批**的硬拒绝。
- 写入配额：`BUG_REPAIR_AGENT_MAX_WRITE_BYTES`（默认 128 MiB）、`BUG_REPAIR_AGENT_MIN_FREE_BYTES`（默认 64 MiB）。
- 原子写仍是"临时文件 → fsync → os.replace"；保留原文件权限位与行尾。
- Windows Bash 继续走 srt-win（WFP 出口围栏 + 受限令牌 + NTFS ACL），网络默认只通 allowlist。

### 15.5 并发与生命周期

- Registry 全部写操作在单进程 RLock 内串行；记录/状态文件原子替换。
- 服务端同一 session 的 `/chat` 与工作区变更共用 per-session 锁。
- Workspace 采用非破坏式生命周期：删除注册 ≠ 删除数据；默认 Workspace 删除后不会自动重建。
- 额外写根 runtime-only，不随 resume/fork 恢复。
- 当前未实现：跨进程文件锁、自动清理临时文件、容器/gVisor 级 OS 隔离、文件版本快照/回滚 diff。文件工具仍在进程内读写，应用层 Workspace + 权限是唯一防线；Bash 子进程才有 srt-win 沙箱。
