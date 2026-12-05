# Tool Runtime 模块结构说明

> 工具管理机制与具体工具实现分离。Tool Runtime 负责注册、发现、曝光、调度、权限、生命周期与结果管理；
> `Read` / `Write` / `Edit` 只负责各自的文件操作，并服从同一套路径与权限体系。
> 其中 **Read 走独立读取路径，Write 与 Edit 共用同一个写入事务**。

---

## 1. 分层

```text
tool_runtime/
├── types.py          ToolDefinition / ToolContext / ToolUse / ToolResult / PermissionResult
├── errors.py         统一错误码（validation_error / permission_denied / …）
├── registry.py       工具注册表：UUID、name、aliases、namespace、启用门控、冲突检查
├── lazy.py           惰性 Schema：description / prompt / inputSchema / outputSchema + 缓存
├── discovery.py      ToolSearch：关键词、select:、tool_reference、预算、曝光
├── paths.py          兼容层：路径实现已上移到 workspace/paths.py（唯一一份）
├── permissions.py    allow / ask / deny、敏感路径、符号链接、工作目录边界、内容感知
├── danger.py         危险命令硬拦截（不依赖审批）
├── quota.py          单文件上限与最小空闲空间
├── filestate.py      readFileState、writePermissionStash、路径级文件锁、文件历史
├── write_txn.py      Write/Edit 共用写事务：锁 → 快照 → 读 → 查 → 写事务前复查 → 配额 → 原子写
├── hooks.py          PreToolUse / PostToolUse / PostToolUseFailure / PostToolBatch
├── dispatcher.py     统一调度：解析 → 校验 → 权限 → Hook → 执行 → 结果 → Transcript
├── results.py        结果预算、截断、超大结果持久化、tool_result 块
├── runtime.py        装配（Registry + Discovery + Dispatcher + 权限 + Workspace + 上下文）
├── agent_bridge.py   LangChain 适配器（保留模型给的 tool_call_id）
└── builtin/
    ├── common.py     基类、文件类型识别、行号格式化、读后写门禁
    ├── read.py       Read
    ├── write.py      Write
    ├── edit.py       Edit
    └── agent.py      Task（派发子代理，转交 subagent_runtime 执行）
```

`subagent_runtime/`（`types.py` 类型注册表 + `runner.py` 同步执行器）与 Tool Runtime 平级：
Task 工具只做参数校验与结果整形，真正的子会话由 runner 跑，工具调用仍回到同一个 Dispatcher。

`workspace/`、`compaction/`、`token_management/`、`agent_logging/` 与 Tool Runtime 平级，互不侵入：
Tool Runtime 只调用 `agent_logging.recordTranscript / logForDebugging / redactDeep`，
工作根与访问限制一律从 `ToolContext`（由 Workspace Manager 生成）读取。详见 `WORKSPACE.md`。

---

## 2. 一次工具调用的生命周期

```text
模型输出 tool_call
  → DispatcherTool（LangChain 适配器，取出 tool_call_id）
  → ToolDispatcher.execute
      1. 解析 name / alias / namespace        → tool_not_found
      2. isEnabled(context)                   → tool_disabled
      3. 加载惰性 Schema + JSON Schema 校验   → validation_error
      4. instance.validateInput               → validation_error / file_not_found / …
      5. instance.checkPermissions            → permission_denied / permission_required
      6. PreToolUse Hook                      → deny 或改写输入
         （改写后重新校验 + 重新判权限，不能借 Hook 绕过权限）
      7. instance.call
      8. PostToolUse / PostToolUseFailure
  → ResultManager.finalize（maxResultSizeChars / 截断 / 持久化）
  → tool_result 返回模型
  → recordTranscript(type="tool_result") + logForDebugging
```

批量：`execute_batch` 把连续的只读且并发安全工具（Read）并行执行，其余串行，
结束后触发 `PostToolBatch`。

---

## 3. 三个工具

| 工具 | registryToolId | 只读 | 并发安全 | 结果预算 | 执行路径 |
|---|---|---|---|---|---|
| Read | `c9757cb6-4ac2-5dc6-8c62-417b74ac3fae` | 是 | 是 | `Infinity`（内部另有 8MB / 50k token 限制） | 独立读取 |
| Write | `7adc98db-1af5-51fc-b81d-3b9d13e875d6` | 否 | 否 | `1e5` | 共用写事务 |
| Edit | `cac6ae24-961d-53f4-9813-7917953464cb` | 否 | 否 | `1e5` | 共用写事务 |

- Read：文本（带行号、offset/limit）、图片（image block）、PDF（document block + pypdf 文本层）、
  Notebook（`<cell id="…">`）；读取成功后写 `readFileState` 并记入 `writePermissionStash`。
- Write：创建/覆盖；覆盖前必须完整读且文件未过期；`structuredPatch`、`originalFile`（>100k 字符置 null）。
- Edit：唯一匹配替换 / `replace_all`；未读、过期、无匹配、多匹配分别返回明确错误码；
  过期但 `old_string` 仍唯一匹配时返回 `staleRecovered: true`；`old_string` 为空表示创建文件。
  匹配兼容 `\uXXXX` 转义与 Windows CRLF/LF 差异。

写入事务（`write_txn.write_transaction`）：
路径锁 → 写前快照 → 读取现有内容（BOM/编码/换行）→ `checkExisting` 复查 →
`buildNewText` → 原子写（同目录临时文件 + `os.replace`）→ 更新 `readFileState` → LSP 通知 → diff。

---

## 4. 权限与路径

- 工作目录 = `cwd + additional_working_directories`；边界判断用 realpath + 分隔符，不用字符串前缀。
- Read 走 `PermissionManager.check_read`，Write/Edit 走 `check_write`（内容感知时 `check_tool_write`）。
- 判定顺序：deny 规则 → 敏感路径 → 叶子符号链接 → plan 模式 → 工作目录边界 →
  ask 规则 → allow 规则 → 权限模式。
- `bypassPermissions` 不能绕过敏感路径与符号链接检查。
- 内容策略（`content_policies`）可在放行前改写 `content` / `new_string`，改写结果会重新校验。
- 规则来自五层（user / project / local / cli / session），由 `RuleStore` 合并后写回
  `PermissionManager.rules`；文本语法与合并语义见 `PERMISSIONS.md`。
- 最终落到 ask 的调用先过 PermissionRequest Hook，再进审批通道（HTTP + 前端卡片）；
  **超时即拒绝**。没有审批通道时返回 `permission_required`。

沙箱模式（`ToolContext.sandbox_mode`，来自 `WorkspaceContext`）：

- `read-only`：所有 mutation 工具与非只读命令直接拒绝，`bypassPermissions` 也不能绕过；
- `workspace-write`（默认）：写边界 = 有效工作目录 + 追加目录 + runtime 额外写根；
  根外仍按 deny/ask 规则与权限模式处理，敏感路径永远拒绝；
- `danger-full-access`：不限制根边界，但敏感路径、叶子符号链接、plan 模式仍生效。

写 containment 使用 `workspace.paths.is_path_under`：realpath 为准，
lexical 在根内但 realpath 在根外一律拒绝；额外写根只对当前 live session 生效。

危险命令硬拦截（`tool_runtime/danger.py`）不看审批：`rm -rf /`、`rm -rf ~`、
`mkfs`、`dd of=/dev/*`、`format C:`、`shutdown/reboot`、`curl|bash` 等直接
`dangerous_command`；普通 `rm -rf build` 仍走原有审批。

写入配额（`tool_runtime/quota.py`）：单文件默认 128 MiB，写入后必须保留
64 MiB 空闲；超限分别返回 `too_large` / `disk_full`，在原子写之前拒绝。

权限模式：`default` / `acceptEdits`（默认，工作目录内自动接受编辑）/ `plan`（拒绝写入）/
`dontAsk`（需要询问的一律拒绝）/ `auto`（根内等同 acceptEdits，其余 ask 交给分类器，
分类器不可用即拒绝）/ `bypassPermissions`（跳过普通交互确认，但不跳过敏感路径、
叶子符号链接、工作根边界、PermissionRequest Hook 与沙箱；需要
`--dangerously-skip-permissions` 或 `BUG_REPAIR_AGENT_ALLOW_BYPASS=1` 才能启用）。

---

## 5. 错误码

`validation_error`、`permission_denied`、`permission_required`、`approval_denied`、
`approval_timeout`、`sandbox_violation`、
`execution_error`、`tool_not_found`、`tool_disabled`、`schema_load_error`、
`file_not_found`、`is_directory`、`binary_file`、`too_large`、`no_changes`、`stale_file`、
`string_not_found`、`ambiguous_match`、
`shell_unavailable`、`shell_disabled`、`task_not_found`、`task_not_owner`、
`sandbox_unavailable`、`sandbox_required`、`sandbox_start_failed`。

---

## 6. 能力清单（已实现 / 部分实现 / 未实现）

**已实现**
- 注册表：UUID、别名、namespace/source、启用门控、冲突检查、注册 ≠ 启用 ≠ 曝光
- 惰性 Schema 与缓存；加载失败抛 `schema_load_error`（不缓存、不静默）
- ToolSearch（关键词 / 别名 / searchHint / 中文描述）、`select:` 精确选择、tool_reference、预算、曝光
- Dispatcher：统一校验、权限、四类 Hook、结构化错误、`tool_use_id` 关联、批量并发
- 权限规则层：`Tool(content)` 文本语法、五层来源、项目层只收紧、会话层规则作用域隔离
- 审批通道：`ApprovalBroker` + `/approvals` 端点 + 前端卡片；四种裁决、超时即拒绝
- 两类权限 Hook：PermissionRequest（可 allow/deny/ask、超时按失败）与 PermissionDenied（只观察）
- `auto` 模式分类器：严格 JSON、输入截断、只缓存 allow、不可用即拒绝
- 权限事件进 Transcript：`permission_requested / granted / denied / mode_changed`
- ResultManager：字符预算、截断预览、超大结果落盘（`<home>/tool_results/<session>/<tool_use_id>.json`）
- 路径层 / 权限层 / readFileState / writePermissionStash / 路径级文件锁 / 文件历史
- Workspace 接入：工作根来自 `ToolContext`（cwd + 追加目录），restricted 与两个 block 开关
  按会话生效；写入前在 `atomic_write` 之前二次复查权限与路径身份
- 共用写事务：原子写、编码与换行保留、写前快照、写后状态、LSP 钩子、structuredPatch
- Read / Write / Edit 全部验收项
- Bash / TaskOutput / TaskStop：命令分类（只读表 + 结构级拒绝）、规则/敏感/边界授权、
  前台超时转后台、任务注册表与所有权、输出 head+tail 截断与脱敏落盘、
  Windows Job Object 杀树与配额
- Bash 子进程沙箱（Windows）：srt-win 包裹（`-c "<bash> <script>"`）、三档模式
  `off/available/required`、违规回传、启动失败分类；见 `SANDBOX.md`
- Task 子代理派发（同步）：`general-purpose / explore / plan` 三种内置类型，
  子会话独立 `session_id`（`{parent}--sub-{token}`）与 transcript 文件、按类型过滤工具表、
  嵌套深度上限 2；子代理的工具调用仍走同一个 Dispatcher（权限/Hook/审计照常生效），
  父级只收到最终 report（超过 20k 字符由 ResultManager 截断）
- Task 后台模式：`run_in_background=true` 立即返回 task_id，线程执行、report 缓冲在
  `subagent_runtime/tasks.py` 注册表；TaskOutput 读 report、TaskStop 协作式取消；
  完成通知经 `setSubagentNotificationProvider` 注入系统提示（取走即清空）

**部分实现（接口已就位，无配套基础设施）**
- OS Sandbox（文件工具）：只有适配接口与能力报告（`available=False`）；
  Bash 子进程已在 Windows 接入 srt-win，但 Read / Write / Edit 仍无 OS 隔离
- `staged`：通过 `ToolContext.features={"stage_writes"}` 触发，返回 `staged: true` 且不落盘；
  项目没有审核 UI，接受/修改后的落盘流程未实现
- LSP：`set_lsp_notifier()` 可注入，默认 `NullLspNotifier`；未接真实语言服务器
- `userModified`：由权限层改写内容时置位；没有交互式编辑对话框
- 远程执行：字段保留，`remote_execution=false`（没有远端执行器）
- 后台执行：Bash 与 Task 支持（`backgrounding="self"`）；其他工具仍为 `"never"`
- TOCTOU：落盘前复查可收窄窗口，但未使用目录句柄，残余竞态未消除

**未实现（本任务范围外）**
- MCP / 插件工具
- 子代理级 Hook（SubagentStart / Stop）
- Linux / macOS 的进程沙箱后端
- memory-directory 文本检查与 stamp（项目无该机制）
- connector / 桌面下载 / 跨机器读取限制（项目无这些集成）
- PDF 扫描件 OCR（只用 pypdf 提取文本层）

---

## 7. 扩展一个新工具

```python
from tool_runtime import ToolDefinition, build_default_runtime

class MyInstance:
    def __init__(self, definition, context): ...
    def validate_input(self, payload, context): ...
    def check_permissions(self, payload, context, tool_use): ...
    def call(self, payload, context, parent_message=None): ...
    def map_result(self, result, payload, tool_use, context): ...

definition = ToolDefinition(
    registry_tool_id="…",
    name="MyTool",
    create=lambda context: MyInstance(definition, context),
    description="…",
    input_schema={"type": "object", "properties": {…}, "required": […]},
    search_hint="…",
)
runtime.registry.register(definition)
```

注册后自动进入搜索索引与曝光计算，无需改 Dispatcher / Discovery / ResultManager。

---

## 8. 测试

```bash
.venv/Scripts/python.exe -m pytest tests/test_tool_*.py -q
```

`tests/test_tool_integration.py` 用脚本化模型跑完整链路：
模型 → tool_call → Dispatcher → Read/Write/Edit → tool_result → 模型继续，并核对 transcript 里的
`tool_use_id`。真实模型的手工验收见提交说明。
