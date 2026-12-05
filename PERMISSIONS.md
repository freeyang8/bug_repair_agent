# 权限策略引擎（Permission Engine）

> 权限回答一个问题：**这次工具调用是否被授权**。
> 它和 OS 沙箱是两道**独立的门**：权限 allow ≠ 沙箱放行；沙箱放行也不代表权限已授权。

---

## 1. 一次判定的完整顺序

```text
模型 tool_call
  → Schema 校验 / 工具 validate_input
  → 工具 check_permissions（Read / Write / Edit / Bash 各自实现）
      ├─ deny 规则
      ├─ 敏感路径（含符号链接的真实路径）
      ├─ 叶子符号链接 / plan 模式 / 工作根边界 / restricted / block_*
      ├─ ask 规则 → allow 规则
      └─ 权限模式
  → 分叉：
      allow ─────────────────────────────────────────────┐
      deny  ─→ PermissionDenied Hook → 记录事件 → 错误返回 │
      ask   ─→ PermissionRequest Hook ──allow─────────────┤
                    └ ask → 审批通道（broker）─allow──────┤
                              └ deny / 超时 → Denied Hook ─┤
                                                          ▼
  → PreToolUse Hook → 工具 call() →（沙箱独立）→ tool_result
```

拒绝优先级固定：**deny > ask > allow**。`allow` 规则不能绕过敏感路径、符号链接、
`restricted` / `block_*` 这类硬边界；`bypassPermissions` 也不能。

---

## 2. 六种权限模式

| 模式 | 语义 |
|---|---|
| `default` | 写入与命令按规则询问 |
| `acceptEdits`（默认） | 工作根内自动接受编辑，根外询问 |
| `plan` | 只读：拒绝一切写入与非只读命令 |
| `dontAsk` | 需要询问的操作**直接拒绝**，不产生审批请求 |
| `auto` | 根内编辑等同 `acceptEdits`；其余落在 ask 的调用交给分类器裁决 |
| `bypassPermissions` | 跳过普通确认；**不**跳过敏感路径、符号链接、工作根边界、PermissionRequest Hook 与沙箱 |

### auto 模式是 fail-closed

`AutoClassifier.classify(tool, subject, action, context)` 返回 `allow` / `deny`。
以下情况一律 **拒绝**（`reason="auto_unavailable"`），不是放行：

- 未配置分类器（CLI 直跑没有 llm）
- 模型报错 / 超时（默认 15 s）
- 输出不是严格 JSON，或 `decision` 不在 `allow|deny`

只缓存 `allow`，键为 `(tool, subject 哈希)`，作用域是会话；`deny` 永不缓存。
输入截断到 4 000 字符。

### bypassPermissions 需要额外开关

- 环境变量 `BUG_REPAIR_AGENT_ALLOW_BYPASS=1`，或 CLI `--dangerously-skip-permissions`
- 未打开时：`WorkspaceManager` 构造 / `update_permissions(mode="bypassPermissions")`
  抛 `WorkspaceError(code="bypass_not_allowed")`，HTTP 映射 **403**
- 前端模式选择器把该项置灰并提示启动参数

---

## 3. 五层规则

| 层 | 来源 | 位置 | 允许的 behavior |
|---|---|---|---|
| `user` | 用户全局 | `<home>/permissions.json`（`BUG_REPAIR_AGENT_HOME`） | allow / ask / deny |
| `project` | 项目配置 | `<cwd>/.bug_repair_agent/settings.json` → `permissions` | **仅 ask / deny** |
| `local` | 本机私有 | `<cwd>/.bug_repair_agent/settings.local.json` → `permissions` | **仅 ask / deny** |
| `cli` | 启动参数 | `--allow / --ask / --deny`（经 `BUG_REPAIR_AGENT_RULES_CLI`） | allow / ask / deny |
| `session` | 审批卡片 | 内存，`DELETE /session/{sid}` 清空 | allow / deny |

合并语义：

- 各层取并集，判定仍按 `deny > ask > allow`；层只决定**来源标注**与项目层收紧
- 同层内同 `tool + pattern` 的**后写覆盖先写**
- 项目层 / localSettings 的 `allow` **一律忽略**并审计 `project_rule_ignored`
  （项目给自己扩权是提示注入的经典路径）
- 项目配置只在 `trust=trusted` 时采纳；`unknown` / `untrusted` 一律跳过
- 规则文件不是合法 JSON → **启动失败**（清空 deny 规则等于放宽权限）；
  单条写错 → 跳过该条并记 `rule_parse_error`，其余照常

### 文本语法

```text
ToolName                 该工具全部
Bash(npm test)           命令精确匹配
Bash(npm test:*)         命令前缀匹配（只匹配首个控制运算符之前的片段）
Read(//src/**)           相对各工作根（"//" 只是标记，不参与匹配）
Edit(~/.config/app.json) 相对 home
Read(C:/work/app/**)     绝对路径
```

- 工具名大小写不敏感；别名归一（`Shell` → `Bash`，`KillShell` / `KillBash` → `TaskStop`）
- 未知工具的规则**保留**（工具将来可能出现），审计里显示原名
- Bash 规则的"只匹配首个控制运算符之前、剩余部分必须只读"由既有分类器保证；
  `ls; rm -rf` 不能靠一条前缀规则放行
- `formatRule(parseRule(x))` 与规范写法互逆（别名会归一成规范名）

### 只读测试（`test_runs_read_only`，默认关闭）

`pytest tests/...` 与 `python -m pytest tests/...` 会执行仓库代码，**默认不算只读**，
照常走审批。只有显式打开 `PermissionManager(test_runs_read_only=True)` 时才按只读放行
（评测没有审批通道，ask 等于拒绝，由 `scripts/langfuse_swebench.py` 打开）。

收窄条件缺一不可，见 `shell_runtime.classify.isReadOnlyTestRun`：

- 入口只能是 `pytest` 或 `python -m pytest`（`python3` / `py` / `python.exe` 同理）
- 至少一个位置参数指向测试路径（`tests/`、`test_*.py`、`*_test.py`）
- 不出现写文件或加载插件的参数：`--basetemp`、`--junitxml`、`-o`、`-p` 等
- 仍然受敏感路径、工作根边界、`cd` 越界与结构级禁止项（`;` / `&&` / 真重定向）约束

另外 `cmd 2>&1` / `cmd 1>&2` 只是把 stderr 并到 stdout，不落盘，不再被算成重定向。

---

## 4. 审批通道（ask 的唯一去处）

```text
Dispatcher._ask → ApprovalBroker.decide_request → 挂起
前端 GET /approvals/{sid}/pending → POST /approvals/{sid}/{aid}/decide
```

- 四种裁决：`allow_once`、`allow_always`、`deny_once`、`deny_always`
- `allow_always` / `deny_always` 只写 **session 层**规则：随会话重置清空，
  要长期生效请把建议规则写进用户层文件
- `allow_always` 只在能生成**安全规则**时可用（Bash 取单段命令的前缀，路径工具取该路径）；
  否则 HTTP 400 `approval_not_allowed`，只能 `allow_once`
- **超时 = 拒绝**：`APPROVAL_TIMEOUT_MS`（默认 300 000 ms），
  `reason="approval_timeout"`，工具**没有执行**
- 两个端点**不拿**会话锁（`/chat` 正持有它）
- 没有 broker（CLI 直跑）→ 维持 `permission_required`：表示"没有审批通道"，
  与 `approval_denied`（通道拒绝了）是两个错误码
- 会话重置会取消挂起的审批（`reason="approval_cancelled"`）

---

## 5. 两类权限 Hook

| Hook | 时机 | 可返回 | 默认失败策略 |
|---|---|---|---|
| `PermissionRequest` | 权限层决定 ask 之后、broker 之前 | `allow` / `deny` / `ask` | `block`：失败即拒绝 |
| `PermissionDenied` | 最终拒绝之后 | 仅观察，不能撤销 | `log` |

- 超时按"没答复"处理 = 失败，**不是放行**
- `PermissionRequest` 返回 `deny` 最先返回；`allow` 跳过 broker；`ask` 才进 broker
- 存在 `PermissionRequest` Hook 时，`bypassPermissions` 的豁免被撤销：
  Hook 仍可 deny；Hook 回 `ask` 在 bypass 下按 **deny** 处理（没有交互通道）
- 现有 PreToolUse Hook 新增可选 `timeout_ms` 与 `on_error="block"`；默认行为仍是
  "记录后继续"（`on_error="log"`），配置成 block 后异常/超时直接拒绝该次调用

注册方式：

```python
runtime.hooks.register_permission_request(fn, timeout_ms=10_000, on_error="block")
runtime.hooks.register_permission_denied(fn, timeout_ms=5_000, on_error="log")
```

---

## 6. 事件与审计

Transcript（`agent_logging.recordSessionEvent`）：

| 事件 | 字段 |
|---|---|
| `permission_requested` | tool_name / tool_use_id / decision / reason / rule / source / duration_ms / input_summary |
| `permission_granted` | 同上 |
| `permission_denied` | 同上 |
| `permission_mode_changed` | `from` / `to` |

- `source` ∈ `rule / path / mode / hook / broker / classifier`
- `input_summary` 是 `redactDeep` 后截断 500 字符的摘要；**不写文件内容、不写凭据**
- Workspace 审计另有 `path_access_decided` / `command_access_decided` /
  `permissions_updated` / `project_rule_ignored` / `rule_parse_error`

拒绝与询问文案会带建议规则（`To allow this, add the rule: Bash(pytest:*)`），
建议本身经过 `parseRule` 校验，解析不回来就不给。

---

## 7. 配置速查

```bash
# 启动时给规则
python run.py --allow 'Bash(pytest:*)' --ask 'Bash(git push:*)' --deny 'Bash(rm:*)'

# 允许 bypass 模式（默认关闭）
python run.py --dangerously-skip-permissions --permission-mode bypassPermissions

# 审批超时
APPROVAL_TIMEOUT_MS=120000 python run.py
```

```json
// <home>/permissions.json
{
  "permissions": {
    "allow": ["Bash(pytest:*)"],
    "ask": ["Write(//config/**)"],
    "deny": ["Bash(rm:*)"]
  }
}
```

接口：

- `GET /workspace/capabilities` → 模式、规则来源、语法示例、`bypass_allowed`
- `GET /workspace/{sid}` → `rules: {user, project, local, cli, session}` 计数
- `GET /approvals/{sid}/pending` / `POST /approvals/{sid}/{aid}/decide`

---

## 8. 安全约束（实现时必须守住）

1. 没答复 ≠ 放行：broker 与 Hook 超时都按拒绝处理
2. `dontAsk` 在权限层就把 ask 转成 deny，不会产生审批请求
3. Bash 规则只认首个控制运算符之前的片段，防 `ls; rm -rf` 绕过
4. 项目层与 localSettings 的 `allow` 必须忽略并审计
5. 规则文件坏 JSON 必须让启动失败，不能静默清空
6. `bypassPermissions` 不绕敏感路径、符号链接、工作根边界、PermissionRequest Hook 与沙箱
7. session 层规则与挂起审批都随 `DELETE /session/{sid}` 清理，不跨会话泄漏
8. 建议规则必须能被 `parseRule` 解析回来，否则不给

---

## 9. 测试

```bash
./.venv/Scripts/python.exe -m pytest tests/test_rule_syntax.py tests/test_rule_store.py -q
./.venv/Scripts/python.exe -m pytest tests/test_approval_broker.py tests/test_approval_api.py -q
./.venv/Scripts/python.exe -m pytest tests/test_permission_hooks.py tests/test_bypass_guard.py -q
./.venv/Scripts/python.exe -m pytest tests/test_auto_classifier.py tests/test_auto_mode.py -q
./.venv/Scripts/python.exe -m pytest -q          # 全量
```
