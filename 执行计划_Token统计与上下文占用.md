# 执行计划：Token 统计与上下文占用管理（本地估算 / 精确计数 / 分类账本 / 成本核算）

> 本文档供执行 AI 使用。请按顺序执行，每个任务末尾的「验证」通过后再进入下一任务。
> 执行环境：Windows + PowerShell 5（PS5 不支持 `&&`，命令逐条执行）。
> 所有 python/pip 命令一律用绝对路径：`& e:/Download/temp/bug_repair_agent/.venv/Scripts/python.exe`
> 运行任何会输出中文的 python 命令前先执行：`$env:PYTHONIOENCODING = "utf-8"`

---

## 0. 背景与已核实事实（交接信息，直接采信，不必重新排查）

**项目现状（日志系统已落地之后）**

- 项目根目录：`e:\Download\temp\bug_repair_agent`（不是 git 仓库）。Python 3.12.0；langchain 1.5.0、langchain-core 1.8.1、langgraph 1.2.22、langgraph-prebuilt 1.1.2、langchain-deepseek 1.2.0、openai 3.51.0、fastapi 0.165.0、pydantic 2.14.3、requests 2.34.2、tiktoken 0.14.0（已装但本计划不用）、pytest 9.2.0
- **`anthropic`、`boto3` 都没装**。PyPI 上 `anthropic` 最新 2.14.0
- 现有测试 `pytest -q` = **99 passed**（12 个测试模块）；`tests/test_exports.py` 用源码断言守着 `agent_loop.py`、`session_store.py` 不被改动
- `agent_loop.py`（66 行，不许改）：`llm = init_chat_model("deepseek:deepseek-chat", temperature=0)` L20；`TOOLS = [tool1, tool2]` L33；`SYSTEM_PROMPT` L36；`thought_node` L38-41 在 state 消息前**拼一条 SystemMessage** 再调模型
- `server.py`（134 行）：`/chat` 里 `cfg.update(agent_logging.buildRunConfig(ctx))` 后 `agent.invoke(...)`；响应头已有 `X-Trace-Id`、`X-Turn-Id`
- `agent_logging/`：可复用 `logForDebugging(msg, options, **fields)`、`logError(err, source=...)`。**本计划不改 `agent_logging/` 任何文件**
- `session_store.py`：`sessions/<sid>.json` 里每条 AI 消息都带 `usage_metadata` 和 `response_metadata.token_usage`（已核实），重启后能从消息列表反推出锚点

**真实 Usage 形状（来自验收留下的 transcript，DeepSeek 实际返回）**

```
usage_metadata     = {"input_tokens": 345, "output_tokens": 22, "total_tokens": 367,
                      "input_token_details": {"cache_read": 128}, "output_token_details": {}}
response_metadata  = {"model_name": "deepseek-flash", "finish_reason": "stop", "id": "...", ...}
response_metadata.token_usage（session JSON 里有，transcript 里被白名单裁掉了）=
 {"prompt_tokens": 345, "completion_tokens": 22, "total_tokens": 367,
  "prompt_tokens_details": {"cached_tokens": 128, "cache_write_tokens": null, ...},
  "prompt_cache_hit_tokens": 128, "prompt_cache_miss_tokens": 217}
```

要点：`input_tokens` 是**含缓存命中**的总量；`cache_read` = 命中部分；`prompt_cache_hit + prompt_cache_miss = prompt_tokens`（128 + 217 = 345，已核对）；DeepSeek 的 `cache_write_tokens` 恒为 null（没有缓存写入费）。请求的模型名是 `deepseek-chat`，**实际返回的模型是 `deepseek-flash`**。

**本地估算的准确度（已实测，同一个首轮请求）**

系统提示词 36 + 两个工具 160 + 用户消息 12 = **本地估算 208**，而 **API 实际 input_tokens = 345**，实际/估算 ≈ **1.66**。结论与规范一致：bytes/token 只能做相对判断。

**DeepSeek 现状（官方文档，2026-11-29 查）**

- 来源：`https://api-docs.deepseek.com/zh-cn/quick_start/pricing`
- `deepseek-chat`、`deepseek-reasoner` 已于 2026-07-24 停用，但 API 仍接受旧名并由 `deepseek-flash` 提供服务（本项目就是这么跑的）
- 当前模型：`deepseek-flash`（DeepSeek-V4.1-Flash）、`deepseek-v4-pro`。**上下文 1M，最大输出 384K**；思考模式默认开启
- 价格（人民币 / 百万 tokens）：`deepseek-flash` 空闲时段 输入未命中 1、缓存命中 0.02、输出 4；高峰时段 2 / 0.04 / 8。`deepseek-v4-pro` 空闲 4.5 / 0.15 / 13.5；高峰 9 / 0.30 / 27。**没有缓存写入费**
- 高峰时段 = 北京时间周一至周五 9:00–12:00、14:00–18:00（不含法定节假日），其余为空闲

**CountTokens 探针（已实测，count_tokens 不计费）**

- OpenAI 兼容端点**没有** count tokens 接口
- DeepSeek 的 **Anthropic 兼容端点支持 count_tokens**：`POST https://api.deepseek.com/anthropic/v1/messages/count_tokens`，头 `x-api-key` + `anthropic-version: 2023-06-01`，返回 `{"input_tokens": N}`
- 同一句 "Hi, how are you?"：Anthropic 格式计数 **36**；OpenAI 格式 `max_tokens=1` 降级请求的 `prompt_tokens` = **10**。两种格式的模板开销不同
- 计数结果：空 content 用户消息 30（基线）；加 system 56；加一个工具 298（工具模板很大）；tools+system 300；关闭 thinking 后带 tool_use/tool_result 的多轮 + tools + system = 331
- **坑**：`deepseek-flash` 默认开思考模式，带 assistant 消息计数会 400 `The content[].thinking in the thinking mode must be passed back`；请求体加 `"thinking": {"type": "disabled"}` 后正常。`messages` 不能为空（至少一条）
- `model="deepseek-chat"` 在 Anthropic 端点同样可用（别名映射）
- 降级路径已实测：`POST https://api.deepseek.com/chat/completions` 带 `max_tokens=1` → 200，`usage = {"prompt_tokens": 10, "completion_tokens": 1, ...}`，`finish_reason="length"`。**这条路会产生真实费用**（很少，且有缓存）

**库内部（已核实）**

- `langchain_deepseek.ChatDeepSeek`：`llm.root_client` 是 `openai.OpenAI`，`llm.client` 是 `root_client.chat.completions`
- `openai.OpenAI(...).with_options(timeout=10.0, max_retries=1)` 可用；`chat.completions.create` 支持 `timeout`、`max_tokens`、`extra_body` 参数
- `langchain_core.utils.function_calling.convert_to_openai_tool(tool)` 可用，得到实际发给 API 的工具 JSON
- `langchain_core.messages.ai`：`InputTokenDetails` 的键是 `audio`、`cache_creation`、`cache_read`；`OutputTokenDetails` 的键是 `audio`、`reasoning`
- 回调 `on_chat_model_start(serialized, messages, **kw)` 的 `messages[0]` 就是实际发送的整串消息（含 `thought_node` 拼的那条 SystemMessage）；`on_llm_end(response)` 的 `response.generations[0][0].message` 带 `usage_metadata`、`response_metadata`。回调可能在别的线程执行 → 加锁

## 1. 已替用户做的决策（执行时照此实现；用户如要改，每条都只需改一处）

| # | 决策 | 原因 | 改回方式 |
|---|---|---|---|
| D1 | 新包 `token_management/`，与 `agent_logging/` 完全分离；只通过 `logForDebugging` / `logError` 写日志 | Token 统计不是日志层；日志三层不许混入别的机制 | — |
| D2 | 规范里的压缩名原样保留为函数名；`Fb`/`Can`/`GFr`/`qFr`/`ead` 的职责是**推断**的（规范只给了行号），另导出语义别名 | 用户要求保留函数名；职责推断处以本计划 4.2 为准 | — |
| D3 | 精确计数默认走 DeepSeek 的 **CountTokens（免费）**；`max_tokens=1` 降级会产生真实费用，只在 CountTokens 失败或显式指定时走，且它的 Usage 记进成本账本（`kind="count_tokens"`） | 规范的降级机制必须保留，但不能让"精确计数"悄悄花钱 | — |
| D4 | 两种模式：**估算模式**（每轮自动、零成本、给 UI 默认用）与**精确模式**（按需接口 `POST /context/{sid}/count`）。精确模式用"差分计数"（带该类别 − 不带）消除模板开销，且**不与 API Usage 锚点混算** | 两种格式计数不一致（36 vs 10），混算会算错 | — |
| D5 | 新增依赖 `anthropic`（懒加载；没装时自动走降级）。`boto3` 不装，Bedrock 分支用注入的假 client 测试，标注"未经真实环境验证" | 规范要求 `client.beta.messages.countTokens`；Bedrock 本项目用不到 | — |
| D6 | 项目里不存在的类别（MCP tools / instructions / deferred / agents / memory files / skills / slash commands）**全部保留**，值 0，并提供注册入口 | 规范不许简化分类 | — |
| D7 | 成本账本落盘到 `<日志根目录>/cost/<sid>.json`（根目录沿用 `BUG_REPAIR_AGENT_HOME`，默认 `~/.bug_repair_agent`）；`DELETE /session` **不删账本** | 计费是审计数据，和 Transcript 一样长期保留 | — |
| D8 | 模型表以**实际模型**（`response_metadata.model_name`）为准；`deepseek-chat`/`deepseek-reasoner`/`deepseek-v4-flash` 按 `deepseek-flash` 的别名处理；未知模型 `raw_max_tokens = None`、不做窗口截断 | 请求名已退役，计费窗口都得看实际模型 | 改 `models.MODEL_ALIASES` |
| D9 | 缓冲区：`autocompact_buffer = 13000`、`compact_buffer = 输出预留 8192`（思考关闭时的默认最大输出）；`shouldAutocompact` 阈值 0.85，**只判断不压缩** | 规范公式需要 buffer；压缩本身不在本计划范围 | 改 `models.MODEL_TABLE` |
| D10 | 峰谷判断只看北京时间工作日的两个时段，法定节假日按工作日算（**多算不少算**） | 没有节假日日历；宁可高估成本 | — |
| D11 | `/chat` 新增响应头 `X-Context-Tokens`、`X-Context-Percent`、`X-Context-Estimated`；响应体不变 | 前端要能直接读到上下文占用；不改既有结构 | — |
| D12 | `/chat` 的默认路径**不产生任何付费请求**；Context 用量在每轮成功后算一次（估算模式） | 规范：本地估算用于快速判断 | — |

本计划新增（规范里没有）的名字：环境变量 `TOKEN_EXACT_METHOD`（`auto`/`count_tokens`/`fallback`，默认 `auto`）、`TOKEN_EXACT_TIMEOUT_S`（默认 10）、`TOKEN_EXACT_MAX_RETRIES`（默认 1）；函数 `normalizeUsage`、`findLastUsageAnchor`、`differentialCount`、`shouldAutocompact`、`UsageAnchorHandler`、`configureTokenManagement`。

## 2. 验收标准（全部通过才算完成）

- [ ] `pytest -q` 全绿（原有 99 个 + 本计划新增），测试不联网、不花钱、不写真实 home
- [ ] 本地估算：`bytesPerTokenForModel("claude-x") == 4`、`("deepseek-flash") == 3`、`(None) == 4`；`kM("abc", 3) == 1`、`kM("abcd", 3) == 2`；`Tf` 对 human/ai(带 tool_calls)/tool/system 四种消息都有确定值
- [ ] 锚点：`dIn` 只估算最后一次 API Usage 之后的消息；有锚点时 `isTotalEstimated == False`，没有时 `== True`
- [ ] 公式：`total = min(max(0, last_api_input - fixed) + new_messages, available)`，用固定数字的单测逐项验证，含 `available` 截断和 `over_limit`
- [ ] 精确计数：`qFr` 超时 10 秒、重试 1 次、失败返回 `None`；`Can` 剥掉 `caller`/`tool_reference`/`eager_input_streaming`；三个 Provider 分支都有测试
- [ ] `buildContextUsage` 输出含规范要求的全部字段，`categories` 覆盖 4.4 的全部类别，`mcp_tools`/`memory_files`/`agents`/`skills` 四个数组存在
- [ ] 成本：四个桶（普通输入 / 缓存创建 / 缓存读取 / 输出）分开累计；本地估算结果**从不**进入成本账本
- [ ] 手工验收：`GET /context/{sid}` 与 `POST /context/{sid}/count` 可用；`/cost/{sid}` 的 tokens 总和与 transcript 里 assistant 的 `usage` 之和一致；重启后锚点可反推、账本仍在
- [ ] `/chat` 默认路径不产生 CountTokens 或 `max_tokens=1` 请求（用 debug 日志和账本 `by_kind` 核对）
- [ ] 原功能回归：上一份日志系统计划的验收仍通过；`agent_loop.py`、`session_store.py`、`agent_logging/` 的 md5 不变

## 3. 硬性约束

- **不改**：`agent_loop.py`、`session_store.py`、`agent_logging/*`、图的拓扑/工具/`SYSTEM_PROMPT`、CORS、既有接口的路径与响应体
- `server.py` 只允许任务 8 列出的改动；接口只增不改
- 上下文 Token 与计费 Token **独立统计**：成本只认 API Usage，本地估算结果不得作为账单依据
- 保留函数名、参数、计算公式、降级机制；不简化上下文分类
- 自动化测试不得联网、不得调用真实模型（CountTokens 也不行）；用 `tests/token_fakes.py` 的假 client
- `.env` 里的密钥不得出现在任何代码、日志、测试、输出里
- 文件读写显式 `encoding="utf-8"`；单 worker；不顺手重构

## 4. 总体设计

### 4.1 模块与文件

```
token_management/
  __init__.py        导出面 + resetForTests()；import 时无 IO
  models.py          模型表（窗口/输出/bytesPerToken/价格/别名）+ 峰谷时段        （任务 1）
  estimate.py       本地估算：bytesPerTokenForModel / Fb / kM / nie / Tf / dIn   （任务 2）
  usage.py          Usage 归一化 + 锚点：normalizeUsage / findLastUsageAnchor    （任务 3）
  count_tokens.py   精确计数：Can / GFr / qFr + 三 Provider + differentialCount   （任务 5）
  context_usage.py  分类账本：qmo / collectContextData / ead / buildContextUsage  （任务 6）
  cost.py           成本：computePluginTokenCost / recordCostState / ownCostLedger（任务 4）
  tracking.py       回调采集：UsageAnchorHandler + configureTokenManagement      （任务 7）
tests/
  token_fakes.py     假消息/假 Usage/假 CountTokens client/假 openai client        （任务 0）
  test_token_*.py    每模块一个
```

依赖方向：`models` ← `estimate` ← `usage` ← `context_usage` ← `tracking`；`count_tokens` 只依赖 `models`（降级路径记账时延迟 import `cost`）；`cost` 只依赖 `models` + `usage`；`context_usage` 仅在 `exact=True` 时延迟 import `count_tokens`。

### 4.2 命名映射（压缩名的职责为本计划推断）

| 规范名 | 职责 | 语义别名 | 模块 |
|---|---|---|---|
| `Fb(model)` | bytesPerToken 查表 | `bytesPerTokenForModel = Fb` | estimate |
| `kM(text, bytesPerToken)` | `ceil(utf8_bytes / bytesPerToken)` | `estimateText` | estimate |
| `nie(content, bytesPerToken)` | 内容块级估算 | `estimateContent` | estimate |
| `Tf(messages, bytesPerToken)` | 逐条消息估算 | `estimateMessages` | estimate |
| `dIn(messages, bytesPerToken, anchor=None)` | 锚点之后新增消息的估算 | `estimateNewMessages` | estimate |
| `Can(payload)` | CountTokens 前的数据清理 | `stripForCount` | count_tokens |
| `GFr(model, messages, tools=None, ...)` | Provider 分派 + 降级链 | `dispatchCountTokens` | count_tokens |
| `qFr(model, messages, tools=None, ...)` | 精确计数总入口（超时/重试/失败 None） | `countTokensExact` | count_tokens |
| `qmo(...)` | 分类账本 + 混合总量（纯函数） | `computeContextLedger` | context_usage |
| `collectContextData(...)` | 取锚点、算各类别、调 `qmo` | — | context_usage |
| `ead(ledger)` | 内部映射：账本 → UI 结构 | `mapContextUsage` | context_usage |
| `buildContextUsage(ledger)` | 对外的构建函数 | — | context_usage |
| `recordCostState` / `ownCostLedger` / `computePluginTokenCost` | 成本三件套 | — | cost |

### 4.3 模型表（`models.py`）

```python
@dataclass(frozen=True)
class Pricing: input: float; cache_read: float; cache_creation: float; output: float   # 每百万 tokens
@dataclass(frozen=True)
class ModelInfo:
    context_window: int | None; max_output: int | None; default_max_output: int
    bytes_per_token: int; autocompact_buffer: int; output_reserve: int
    currency: str = "CNY"; off_peak: Pricing | None; peak: Pricing | None
MODEL_TABLE = {
  "deepseek-flash": ModelInfo(1_000_000, 384_000, 8_192, 3, 13_000, 8_192, "CNY",
                             Pricing(1.0, 0.02, 0.0, 4.0), Pricing(2.0, 0.04, 0.0, 8.0)),
  "deepseek-v4-pro": ModelInfo(1_000_000, 384_000, 8_192, 3, 13_000, 8_192, "CNY",
                               Pricing(4.5, 0.15, 0.0, 13.5), Pricing(9.0, 0.30, 0.0, 27.0)),
}
MODEL_ALIASES = {"deepseek-chat": "deepseek-flash", "deepseek-reasoner": "deepseek-flash",
                 "deepseek-v4-flash": "deepseek-flash", "deepseek-v4-flash-vision-exp": "deepseek-flash"}
PRICE_PER_TOKENS = 1_000_000
```

函数：`resolveModel(name) -> ModelInfo | None`（别名 → 表 → None）；`pricingTier(at: datetime) -> "peak" | "off_peak"`（固定 UTC+8；周一至周五 09:00–12:00、14:00–18:00 为 peak）；`pricingFor(model, at) -> Pricing | None`。

### 4.4 上下文类别（全部保留，顺序固定）

`CATEGORY_NAMES = ("system_prompt", "system_tools", "mcp_tools", "mcp_instructions", "deferred_mcp_tools", "deferred_system_tools", "agents", "memory_files", "skills", "slash_commands", "messages", "autocompact_buffer", "compact_buffer", "free_space")`

- `fixed` = 前十个之和；`buffer` = `autocompact_buffer + compact_buffer`
- 本项目只有 `system_prompt`（`SYSTEM_PROMPT`）、`system_tools`（`tool1`/`tool2` 的 OpenAI 工具 JSON）非零，其余为 0，**但必须出现在 `categories` 里**
- 类别来源通过 `configureTokenManagement(system_prompt=..., tools=[...], mcp_tools=[], memory_files=[], agents=[], skills=[], slash_commands=[], mcp_instructions="", ...)` 注册；`mcp_tools`/`memory_files`/`agents`/`skills` 是具名条目列表 `{"name", "content"}`，用于 `buildContextUsage` 的四个数组

### 4.5 公式（规范 3.2，原样实现）

```
fixed   = system_prompt + system_tools + mcp_tools + mcp_instructions
        + agents + memory_files + skills + slash_commands
buffer  = autocompact_buffer + compact_buffer
available = window - fixed - buffer                      # window 未知（None）时不做任何截断

有锚点（最后一次 API Usage）：
  new_messages = Tf(messages[anchor.message_index + 1:], bytesPerToken)
  messages_raw  = max(0, anchor.input_tokens - fixed) + new_messages
  messages      = min(messages_raw, available)
  isTotalEstimated = False

无锚点：
  messages      = Tf(messages, bytesPerToken)            # 所有消息都本地估算
  isTotalEstimated = True

total_tokens = fixed + messages                           # 当前上下文总量
over_limit   = messages_raw > available                  # 透支到缓冲区才算超限
free_space   = max(0, available - messages)
percentage  = round(100 * total_tokens / window, 1)      # window 未知时为 None
```

精确模式（`exact=True`）下各类别用差分计数的结果，`isTotalEstimated = False`，不走锚点，`anchor` 字段照带仅供对照。

### 4.6 数据结构

**锚点**：`UsageAnchor(message_index, input_tokens, cache_read=0, cache_creation=0, output_tokens=0, model=None, timestamp=None, source="callback"|"derived")`。`message_index` = 该次 API 调用发送的 state 消息条数 = 承载这次 Usage 的 AIMessage 在 state 列表里的下标。

**归一化 Usage**（`normalizeUsage(usage_metadata, response_metadata=None) -> dict`）：

```
{"input_tokens", "output_tokens", "cache_read", "cache_creation", "reasoning",
 "input_uncached" = max(0, input_tokens - cache_read - cache_creation),
 "model" = response_metadata.model_name, "model_requested" = None（由调用方补）}
```
`cache_read` 取 `usage.input_token_details.cache_read`，缺失时取 `token_usage.prompt_cache_hit_tokens`；`cache_creation` 取 `input_token_details.cache_creation`，缺失时取 `token_usage.prompt_tokens_details.cache_write_tokens`，都没有则 0。

**账本（`collectContextData` 的返回）**：

```
{"session_id", "model", "model_requested", "model_known": bool, "context_window", "bytes_per_token",
 "fixed", "buffer", "available", "messages_tokens", "messages_tokens_raw", "total_tokens",
 "is_total_estimated", "over_limit", "anchor", "new_messages_tokens", "new_messages_count",
 "categories": [{"name", "tokens", "is_estimated", "method"} ×14], "measured_at", "count_method", "count_requests"}
```
`method ∈ {"api_usage", "local_estimate", "exact_count", "config"}`。

**`buildContextUsage` 输出（规范 3.4，原样）**：

```
{"model", "total_tokens", "raw_max_tokens", "percentage", "over_limit",
 "categories": [{"name", "tokens", "is_estimated", "method"} ...],
 "mcp_tools": [{"name", "tokens"}], "memory_files": [...], "agents": [...], "skills": [...]}
```
另附（只增不改）：`model_requested`、`effective_max_tokens`（= window − buffer）、`available`、`messages_tokens`、`is_total_estimated`、`anchor`、`count_method`、`count_requests`、`measured_at`。

### 4.7 精确计数的降级链（`qFr`）

```
qFr(model, messages, tools=None, *, system=None, timeout_s=10, max_retries=1) -> int | None
  └─ GFr(...)  按 provider 分派：
       anthropic      client.beta.messages.count_tokens(model=..., messages=..., system=..., tools=...,
                                                   **count_extra)      → .input_tokens
       bedrock        client.count_tokens(modelId=..., input={"messages": ...})  → ["inputTokens"]
       openai 兼容   client.with_options(timeout=10.0, max_retries=1).chat.completions.create(
                         model=..., messages=..., tools=..., max_tokens=1)
                       → usage.prompt_tokens + usage.prompt_cache_hit_tokens 合计（见下）
  任一步异常/超时 → 返回 None（计入 getCountStats()["failures"]，写一条 logForDebugging warn）
```

- 本项目 provider 顺序（`TOKEN_EXACT_METHOD=auto`）：DeepSeek 的 Anthropic 兼容端点 CountTokens（免费）→ OpenAI 兼容 `max_tokens=1`（计费）→ None
- 「通过返回结果中的 Usage 求和」的实现：当 Usage 把输入拆成多段时（如 Anthropic 的 `input + cache_creation + cache_read`），把它们相加得到输入总量；OpenAI 格式下 `prompt_tokens` 本身已是总量（= hit + miss），直接取用。**不把 `completion_tokens` 加进去**——它不是被计数内容的 token
- Anthropic 格式转换（`count_tokens.toAnthropicMessages`）：`SystemMessage` → `system` 字符串；`HumanMessage` → user 消息；`AIMessage.tool_calls` → `tool_use` 块；连续的 `ToolMessage` → 合并进**一条** user 消息里的 `tool_result` 块；OpenAI 工具 JSON → `{"name", "description", "input_schema"}`
- DeepSeek 的 CountTokens 请求体固定带 `"thinking": {"type": "disabled"}`（见第 0 节的坑）；真正的 Anthropic 模型不带
- `Can(payload)` 递归剥掉键：`caller`、`tool_reference`、`eager_input_streaming`、`cache_control`、`signature`、`thinking`、`redacted_thinking`；**保留** `id`/`tool_use_id`（配对要用）
- 超时/重试：anthropic client 用 `anthropic.Anthropic(base_url=..., api_key=..., timeout=10.0, max_retries=1)`；openai 用 `with_options(timeout=10.0, max_retries=1)`；`max_retries=1` 即失败后再试 1 次

### 4.8 差分计数（精确模式，`differentialCount`）

```
baseline      = qFr(model, [空 content 的 user 消息])                    # 实测 DeepSeek = 30，即聊天模板开销
category[i]   = max(0, qFr(model, 基线消息 + 只装载类别 i) - baseline)   # 空类别直接 0，不发请求
system_prompt = category[system_prompt] + baseline                     # 模板开销并入 system_prompt（detail 注明），保证各类别相加 == total
total_exact   = qFr(model, 全部固定类别 + 全部消息)
messages      = max(0, total_exact - Σ 各固定类别)                       # 消息在固定上下文之上的增量
```
请求顺序固定：baseline → 各非空固定类别（按 `CATEGORY_NAMES` 顺序）→ 全量；结果按请求体 sha256 缓存（进程内），同一内容不重复请求。任何一步返回 None → 该类别保持本地估算值、`is_estimated=True`、`method="local_estimate"`，并在返回里标注 `count_failed: [...]`；全量那一步失败则整个精确模式退回估算模式（`is_total_estimated` 按锚点规则取值）。

### 4.9 成本（`cost.py`）

```
computePluginTokenCost(usage, pricing, *, tier=None, at=None) -> dict
  tier 缺省用 pricingTier(at or now)
  cost = input_uncached/P*price.input + cache_read/P*price.cache_read
       + cache_creation/P*price.cache_creation + output/P*price.output      (P = 1_000_000)
  -> {"tier", "currency", "input_cost", "cache_read_cost", "cache_creation_cost", "output_cost", "total_cost"}

recordCostState(session_id, usage, *, kind="chat"|"count_tokens", model=None, at=None) -> dict
  # 只接受 API Usage 归一化结果；model 缺省取 usage["model"]；价格缺失 → total_cost=None 且 pricing_missing=True

ownCostLedger(session_id) -> CostLedger      # 每会话一个，线程安全
  .record(event) / .snapshot() / .save()
  文件：<home>/cost/<safe_sid>.json（safe 规则同 transcript：非法名用 sha1）
  snapshot = {"session_id", "totals": {requests, input_tokens, input_uncached_tokens, cache_read_tokens,
              cache_creation_tokens, output_tokens, reasoning_tokens, cost}, "by_model", "by_kind",
              "last_recorded_at", "updated_at"}
globalCostLedger() -> dict                    # 汇总 <home>/cost/*.json + 内存中未落盘部分
```

## 5. HTTP 接口（任务 8）

| 方法 | 路径 | 行为 | 费用 |
|---|---|---|---|
| GET | `/context/{session_id}` | 估算模式的 `buildContextUsage`（有锚点则混合计算） | 无 |
| POST | `/context/{session_id}/count` | 精确模式（差分计数） | CountTokens 免费；降级到 `max_tokens=1` 才计费 |
| GET | `/cost/{session_id}` | 该会话账本快照 | 无 |
| GET | `/cost` | 全部会话汇总 | 无 |
| `/chat` 响应头 | `X-Context-Tokens` / `X-Context-Percent` / `X-Context-Estimated` | 本轮结束时的估算模式结果 | 无 |

---

## 任务 0：骨架、测试替身、安装 anthropic

**安装**（本计划唯一新增依赖；懒加载，没装也能跑，只是精确计数会走降级）

```powershell
& e:/Download/temp/bug_repair_agent/.venv/Scripts/python.exe -m pip install anthropic
& e:/Download/temp/bug_repair_agent/.venv/Scripts/python.exe -c "import anthropic; c = anthropic.Anthropic(api_key='sk-TEST'); print('count_tokens:', hasattr(c.beta.messages, 'count_tokens'), '| timeout/retries args ok')"
```

`hasattr(...)` 为 False 时不要卡住：`count_tokens.py` 里另备一条**直连 HTTP** 实现（第 0 节已实测可用：`POST <base_url>/v1/messages/count_tokens`，头 `x-api-key` + `anthropic-version: 2023-06-01`，超时 10 秒，`requests` 已是依赖），SDK 路径优先、HTTP 路径兜底，并在交付说明里写明实际走的是哪条。

**新建 `tests/token_fakes.py`**（完整代码，原样创建）

```python
"""Token 统计的测试替身：不联网、不花钱。Usage 形状与 DeepSeek 真实返回一致。"""
import threading


def mk_usage(input_tokens, output_tokens, cache_read=0, cache_creation=0, model="deepseek-flash"):
    usage = {"input_tokens": input_tokens, "output_tokens": output_tokens,
             "total_tokens": input_tokens + output_tokens, "output_token_details": {}}
    details = {}
    if cache_read:
        details["cache_read"] = cache_read
    if cache_creation:
        details["cache_creation"] = cache_creation
    if details:
        usage["input_token_details"] = details
    return usage, {"model_name": model, "finish_reason": "stop", "id": f"resp-{input_tokens}"}


class FakeCountTokensClient:
    """假 anthropic client：beta.messages.count_tokens 返回预设值并记录每次请求。"""

    def __init__(self, counts=None, fail_times=0, error=None):
        self.counts = list(counts or [])
        self.fail_times = fail_times
        self.error = error or RuntimeError("count_tokens down")
        self.calls = []
        self.constructor_kwargs = None
        inner = self

        class _Beta:
            class messages:  # noqa: N801
                @staticmethod
                def count_tokens(**kwargs):
                    inner.calls.append(kwargs)
                    if inner.fail_times > 0:
                        inner.fail_times -= 1
                        raise inner.error
                    if inner.counts:
                        return type("Usage", (), {"input_tokens": inner.counts.pop(0)})()
                    return type("Usage", (), {"input_tokens": 1})()

        self.beta = _Beta()


class FakeCompletions:
    def __init__(self, owner):
        self.owner = owner

    def create(self, **kwargs):
        self.owner.calls.append(kwargs)
        if self.owner.fail_times > 0:
            self.owner.fail_times -= 1
            raise self.owner.error
        prompt = self.owner.prompt_tokens.pop(0) if self.owner.prompt_tokens else 1
        usage = {"prompt_tokens": prompt, "completion_tokens": 1, "total_tokens": prompt + 1,
                 "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": prompt,
                 "prompt_tokens_details": {"cached_tokens": 0}}
        return type("Resp", (), {"usage": usage, "model": kwargs.get("model")})()


class FakeOpenAIClient:
    """假 openai client：with_options 记录参数，chat.completions.create 返回带 usage 的结果。"""

    def __init__(self, prompt_tokens=None, fail_times=0, error=None):
        self.calls = []
        self.prompt_tokens = list(prompt_tokens or [])
        self.fail_times = fail_times
        self.error = error or RuntimeError("fallback down")
        self.api_key = "sk-TEST-fake-key-000000000000"
        self.chat = type("Chat", (), {"completions": FakeCompletions(self)})()

    def with_options(self, **kwargs):
        self.calls.append({"with_options": kwargs})
        return self
```

**`tests/conftest.py` 追加**（放在现有 `_isolated_home` fixture 之外，另起一个 autouse fixture）

```python
@pytest.fixture(autouse=True)
def _isolated_token_management(monkeypatch):
    for k in ("TOKEN_EXACT_METHOD", "TOKEN_EXACT_TIMEOUT_S", "TOKEN_EXACT_MAX_RETRIES"):
        monkeypatch.delenv(k, raising=False)
    import token_management
    token_management.resetForTests()
    yield
    token_management.resetForTests()
```

（任务 7 之前 `token_management` 还没有 `resetForTests`，这段先注释掉，任务 7 再启用。）

**修改 `tests/fakes.py`（1 处）**：`FakeChatModel` 的 `done` 响应目前没有 `usage_metadata`，与真实模型不符（真实模型每次都返回）。把它改为：

```python
            msg = AIMessage(
                content="done",
                response_metadata={"model_name": "fake", "finish_reason": "stop"},
                usage_metadata={"input_tokens": 15, "output_tokens": 3, "total_tokens": 18},
            )
```

改完立刻跑 `... -m pytest tests/test_instrument.py tests/test_exports.py -q`，确认日志系统的测试不受影响（它们不依赖"done 没有 usage"）。

验证：`& e:/Download/temp/bug_repair_agent/.venv/Scripts/python.exe -c "import sys; sys.path.insert(0,'tests'); import token_fakes as f; c = f.FakeCountTokensClient([36]); print(c.beta.messages.count_tokens(model='x', messages=[]) .input_tokens, len(c.calls))"`

---

## 任务 1：`token_management/models.py`

实现 4.3 的数据类、表、别名，以及：`resolveModel`、`pricingTier(at)`、`pricingFor(model, at=None)`、`contextWindowFor(model)`、`maxOutputFor(model)`。`pricingTier` 用固定 `timezone(timedelta(hours=8))`，**不要用 `zoneinfo`**（Windows 上没有 tzdata）。

**测试 `tests/test_token_models.py`**

- `resolveModel("deepseek-flash").context_window == 1_000_000`；`resolveModel("deepseek-chat") is resolveModel("deepseek-flash")`；`resolveModel("deepseek-v4-flash")` 同上；`resolveModel("gpt-x") is None`
- `pricingTier`：周三 10:00（UTC+8）→ `peak`；周三 13:00 → `off_peak`；周六 10:00 → `off_peak`；周三 18:00:00 → `off_peak`
- `pricingFor("deepseek-flash", 周三 10:00).input == 2.0`；`pricingFor("deepseek-flash", 周日).output == 4.0`；`pricingFor("unknown") is None`
- 模型表数值与第 0 节官方价格逐项相等（防止抄错）

验证：`... -m pytest tests/test_token_models.py -q`

---

## 任务 2：`token_management/estimate.py`（本地估算）

**接口**

```python
def bytesPerTokenForModel(model) -> int        # "claude" in str(model).lower() → 4；model 为空 → 4；其余 → 3
Fb = bytesPerTokenForModel
def kM(text: str, bytesPerToken: int) -> int    # ceil(len(text.encode("utf-8")) / bytesPerToken)；空串 → 0
def nie(content, bytesPerToken: int) -> int
def Tf(messages, bytesPerToken: int) -> int
def dIn(messages, bytesPerToken: int, anchor=None) -> tuple[int, int]   # (估算 tokens, 新消息条数)
```

**规则**

1. `nie`：`str` → `kM`；`list` → 逐块求和，按块的 `type` 分派：`text` → `kM(text)`；`tool_use` → `kM(name) + nie(input)`；`tool_result` / `json` → `nie(content 或 output)`；`image` / `image_url` → 常量 `IMAGE_TOKENS = 1600`；`document` / `pdf` / `attachment` → 有可读文本字段就 `kM`，否则常量 `NON_TEXT_BLOCK_TOKENS = 2000`；`queued_command` → `kM(紧凑 JSON)`；未知类型 → `kM(紧凑 JSON)`；`dict` → `kM(紧凑 JSON)`；其他 → `kM(str(value))`
2. `Tf` 按 `message.type` 分派：`human` → `nie(content)`；`ai` → `nie(content)` + Σ(`kM(name)` + `nie(args)`)（遍历 `tool_calls`）；`system` → `nie(content)`；`tool` → `nie(content)`；其他 → `nie(json.dumps(message, default=str))`
3. `dIn`：`anchor is None` 时用**函数内延迟 import** 调 `usage.findLastUsageAnchor(messages)`（任务 3 才实现；任务 2 阶段先 `try/except ImportError` 当作"没有锚点"，任务 3 完成后补一条"自动找到锚点"的测试）。返回 `(Tf(messages[anchor.message_index + 1:]), 条数)`；没有锚点返回 `(Tf(messages), len(messages))`
4. 紧凑 JSON 一律 `json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True, default=str)`
5. 这是粗粒度估算，**不做**每条消息的固定开销补偿

**测试 `tests/test_token_estimate.py`**

- `bytesPerTokenForModel` 三种情况
- `kM("abc", 3) == 1`；`kM("abcd", 3) == 2`；`kM("", 3) == 0`；`kM("你好", 3) == 2`（6 字节）
- `nie("hello")`、`nie([{"type": "text", "text": "hello"}])` 相等；`nie([{"type": "tool_use", "name": "t", "input": {"q": "x"}}])` 等于 `kM("t") + nie({"q": "x"})`；`nie([{"type": "image"}]) == 1600`
- `Tf` 对 `HumanMessage("你好")`、带 `tool_calls` 的 `AIMessage`、`ToolMessage(content="ok", tool_call_id="x")`、`SystemMessage("sys")` 各返回确定值；`Tf` 满足可加性：整体等于逐条相加
- `dIn`：消息 `[human, ai(usage), tool, ai]`、`anchor.message_index == 1` → 只估算后两条；`anchor=None` 且消息里没有 Usage → 整段估算
- 校准断言（把第 0 节的实测值钉住，防止有人"顺手修正"成别的公式）：`kM(SYSTEM_PROMPT, 3) == 36`，其中 `SYSTEM_PROMPT` 用 `agent_loop.py` 里那句原文（测试里复制字符串，**不要 import agent_loop**）

验证：`... -m pytest tests/test_token_estimate.py -q`

---

## 任务 3：`token_management/usage.py`（归一化 + 锚点）

**接口**

```python
@dataclass(frozen=True)
class UsageAnchor: message_index: int; input_tokens: int; cache_read: int = 0; cache_creation: int = 0
                   output_tokens: int = 0; model: str | None = None; timestamp: str | None = None
                   source: str = "derived"
def normalizeUsage(usage_metadata: dict | None, response_metadata: dict | None = None) -> dict
def findLastUsageAnchor(messages) -> UsageAnchor | None      # 从末尾找第一条带 usage_metadata 的 AIMessage
def anchorFromMessage(index: int, message) -> UsageAnchor
def hasUsage(message) -> bool
```

规则：`normalizeUsage(None)` → 全 0 的字典（不抛）；`findLastUsageAnchor` 只认 `message.type == "ai"` 且 `usage_metadata` 非空；`timestamp` 取 `message.response_metadata` 里没有就用 None（不要编造时间）。

**测试 `tests/test_token_usage.py`**

- 真实形状：`normalizeUsage({"input_tokens": 345, "output_tokens": 22, "total_tokens": 367, "input_token_details": {"cache_read": 128}}, {"model_name": "deepseek-flash"})` → `input_tokens 345`、`cache_read 128`、`input_uncached 217`、`model "deepseek-flash"`
- 只有 `token_usage` 的旧形状：`cache_read` 取 `prompt_cache_hit_tokens`，`cache_creation` 取 `prompt_tokens_details.cache_write_tokens`（为 null → 0）
- `normalizeUsage(None)` 不抛且全 0
- `findLastUsageAnchor`：`[human, ai(usage), tool, ai(无 usage)]` → 锚点 `message_index == 1`；全无 Usage → None；`ToolMessage` 即使带 usage 字段也不算
- 用 `session_store.save_messages` / `load_messages` 往返后锚点仍在（证明重启后可反推）

验证：`... -m pytest tests/test_token_usage.py -q`

---

## 任务 4：`token_management/cost.py`（成本）

**接口**：`computePluginTokenCost`、`recordCostState`、`ownCostLedger`、`globalCostLedger`、`getCostStats`，语义见 4.9。落盘用「写临时文件 + `os.replace`」，目录 `<home>/cost`（`BUG_REPAIR_AGENT_HOME`，默认 `~/.bug_repair_agent`），测试里由 conftest 指到 `tmp_path`。

**规则**

1. `recordCostState` **只接受** `normalizeUsage` 的产物（或原始 `usage_metadata` 字典）；传进来的 `input_tokens` 等字段一旦带 `"estimated"`/`"local"` 标记或不是整数 → `ValueError`（从接口上杜绝"用估算记账"）
2. `kind="chat"` 与 `kind="count_tokens"` 分开累计；`count_tokens` 走的是免费 CountTokens 时 `requests += 1` 但 tokens 与 cost 都为 0
3. 价格缺失（未知模型）→ `total_cost=None`、`pricing_missing=True`，tokens 照记
4. `ownCostLedger(session_id)` 首次访问时若磁盘有文件就加载；每次 `record` 后落盘
5. `globalCostLedger()` 汇总目录下全部 `*.json`

**测试 `tests/test_token_cost.py`**

- `computePluginTokenCost(真实形状 345/22/cache_read 128, pricing=off_peak)` → `input_cost = 217/1e6*1`、`cache_read_cost = 128/1e6*0.02`、`output_cost = 22/1e6*4`，`total_cost` 约等于三者之和（`pytest.approx`）
- 同一 Usage 在 peak 价格下成本是 off-peak 的 2 倍
- `recordCostState` 两次（345/22 和 380/37，各带 cache_read）→ 账本 `totals.input_tokens == 725`、`output_tokens == 59`、`cache_read_tokens == 256`、`requests == 2`；`by_kind["chat"]["requests"] == 2`
- `recordCostState(..., kind="count_tokens", usage=10/1)` → `by_kind["count_tokens"]["requests"] == 1`
- 带估算标记的输入 → `ValueError`
- 未知模型 → `pricing_missing is True`、`total_cost is None`、tokens 仍累计
- 持久化：`record` 后 `resetForTests()` 再 `ownCostLedger(sid)` → 数值与之前一致
- `globalCostLedger()` 汇总两个会话

验证：`... -m pytest tests/test_token_cost.py -q`

---

## 任务 5：`token_management/count_tokens.py`（精确计数）

**接口**

```python
STRIP_KEYS = ("caller", "tool_reference", "eager_input_streaming", "cache_control", "signature", "thinking", "redacted_thinking")
def Can(payload):                       # 递归剥键，返回新对象（不改入参）
def toAnthropicMessages(messages) -> tuple[str | None, list[dict]]      # (system, messages)
def toAnthropicTools(tools: list[dict] | None) -> list[dict] | None     # OpenAI 工具 JSON → Anthropic 工具
def GFr(model, messages, tools=None, *, system=None, timeout_s=10.0, max_retries=1) -> int | None
def qFr(model, messages, tools=None, *, system=None, timeout_s=10, max_retries=1) -> int | None
def differentialCount(model, messages, tools=None, *, system=None, categories: dict) -> dict   # 见 4.8
def configureExactCounter(*, provider="deepseek", anthropic_base_url=None, api_key=None,
                          anthropic_client=None, openai_client=None, bedrock_client=None,
                          count_extra=None) -> None
def getCountStats() -> dict             # {"requests", "cache_hits", "failures", "by_method"}
```

**关键行为**

1. `qFr` 是总入口：读 `TOKEN_EXACT_METHOD`（`auto`/`count_tokens`/`fallback`）决定链路；整条链任何异常都吞掉 → 返回 `None`、`failures += 1`、`logForDebugging(warn, {"category": "token"})`；`timeout_s` / `max_retries` 可被 `TOKEN_EXACT_TIMEOUT_S` / `TOKEN_EXACT_MAX_RETRIES` 覆盖，默认 10 / 1
2. `GFr` 分派：`provider == "anthropic"` 或模型名以 `claude` 开头 → 只走 Anthropic 分支；`provider == "bedrock"` → 只走 Bedrock；其余（本项目）→ `auto` 链：Anthropic 兼容 CountTokens → OpenAI 兼容 `max_tokens=1`
3. Anthropic 分支：client 由 `configureExactCounter` 注入；没注入就懒加载 `anthropic.Anthropic(base_url=..., api_key=..., timeout=timeout_s, max_retries=max_retries)`；调用 `client.beta.messages.count_tokens(model=..., messages=Can(messages), system=system, tools=Can(tools), **count_extra)`；SDK 没有 `beta.messages.count_tokens` 时走直连 HTTP 兜底（任务 0）
4. DeepSeek 的 `count_extra = {"thinking": {"type": "disabled"}}`；`anthropic_base_url` 缺省 `https://api.deepseek.com/anthropic`；`api_key` 缺省取 `openai_client.api_key`。**都不要在 import 时读环境变量**
5. OpenAI 兼容降级：`openai_client.with_options(timeout=timeout_s, max_retries=max_retries).chat.completions.create(model=..., messages=OpenAI 格式, tools=..., max_tokens=1)`；返回 `usage.prompt_tokens`（已是总量）；该次调用的 Usage 通过 `cost.recordCostState(..., kind="count_tokens")` 记账（延迟 import）
6. Bedrock 分支：`bedrock_client.count_tokens(modelId=model, input={"messages": ...})` → `inputTokens`；client 只能注入（不装 boto3）
7. `differentialCount`：按 4.8；缓存键 = `sha256(紧凑 JSON 请求体)`；返回 `{"baseline", "categories": {name: int|None}, "messages", "total", "requests", "failed": [name, ...]}`
8. 全部请求计数进 `getCountStats()`，并按 `by_method`（`count_tokens` / `fallback` / `http`）分桶

**测试 `tests/test_token_count.py`**（全部用 `token_fakes`，并 `monkeypatch.setenv` 控制链路）

- `Can` 剥键：`{"caller": 1, "x": {"eager_input_streaming": True, "tool_reference": "r", "id": "keep"}}` → 只剩 `{"x": {"id": "keep"}}`；入参对象未被修改
- `toAnthropicMessages`：SystemMessage → `system`；`AIMessage(tool_calls=[...])` → `tool_use` 块且 `id` 保留；两条连续 `ToolMessage` 合并进一条 user 消息
- `toAnthropicTools`：`{"type": "function", "function": {...}}` → `{"name", "description", "input_schema"}`
- Anthropic 分支：`configureExactCounter(anthropic_client=FakeCountTokensClient([331]))` + `TOKEN_EXACT_METHOD=count_tokens` → `qFr(...)` == 331；假 client 收到的 `messages` 已被 `Can` 清理；DeepSeek provider 下请求体带 `thinking={"type": "disabled"}`
- 降级分支：`TOKEN_EXACT_METHOD=auto`，Anthropic 假 client `fail_times=1`、`FakeOpenAIClient(prompt_tokens=[10])` → `qFr` == 10；`openai_client.calls` 里有 `with_options(timeout=10.0, max_retries=1)` 且 `create` 的 `max_tokens == 1`；账本 `by_kind["count_tokens"]["requests"] == 1`
- 全失败 → None：两个 client 都 `fail_times=99` → `qFr` 返回 None，`getCountStats()["failures"] >= 1`，不抛异常
- 强制降级：`TOKEN_EXACT_METHOD=fallback` → 即使 Anthropic 可用也走 openai client
- Bedrock：`configureExactCounter(provider="bedrock", bedrock_client=FakeBedrockClient(331))`（在测试文件里定义一个带 `count_tokens(modelId=..., input=...)` 的假对象）→ 331
- 超时/重试参数从环境变量读取：`TOKEN_EXACT_MAX_RETRIES=2` → `with_options` 收到 `max_retries=2`
- `differentialCount`：假 client 依次返回 `[30, 56, 298, 331]`（baseline、system_prompt、system_tools、全量）→ `baseline 30`、`system_prompt 56`（26 + 30）、`system_tools 268`、`messages 7`（331 − 56 − 268）、`total 331`、`requests 4`、无 failed；再调一次同样内容 → `requests` 不增加（缓存命中）
- 差分里有一步失败：返回的 `failed` 列出该类别

验证：`... -m pytest tests/test_token_count.py -q`

---

## 任务 6：`token_management/context_usage.py`（分类账本）

**接口**

```python
CATEGORY_NAMES = (...)                   # 4.4 的 14 个，顺序固定
def configureContextSources(**sources) -> None     # 见 4.4；默认全部为空/0
def qmo(messages, *, anchor, fixed_items: dict, model_info, messages_exact=None) -> dict
def collectContextData(session_id, messages=None, *, exact=False, anchor=None, model=None) -> dict
def ead(ledger) -> dict
def buildContextUsage(ledger) -> dict
def shouldAutocompact(usage, *, threshold=0.85) -> bool     # messages_tokens >= available * threshold
```

**关键行为**

1. `fixed_items` 的默认来源全是本地估算：`system_prompt` → `kM(SYSTEM_PROMPT, bpt)`；`system_tools` → Σ`kM(紧凑 JSON(convert_to_openai_tool(tool)))`；具名条目（mcp_tools/memory_files/agents/skills）每项 `kM(content)` 并保留明细；`slash_commands`/`mcp_instructions` 为文本 → `kM`；`deferred_*` 按注册的工具列表同样估算
2. `qmo` 是**纯函数**：严格按 4.5 计算；`model_info is None` 时 `window = None`，`available = None`，不做截断、不判 over_limit（为 None）、percentage 为 None
3. `collectContextData`：`messages is None` 时用 `configureTokenManagement(messages_provider=...)` 注册的取数函数；锚点优先用内存里的（`tracking` 提供），没有就 `findLastUsageAnchor(messages)`（`source="derived"`）；`exact=True` 时走 4.8 的差分计数
4. `method` 标注：消息部分在锚点模式下 = `"api_usage"`，新估算的那几条 = `"local_estimate"`（在 `categories` 的 `messages` 条目上用 `detail` 说明 `api_usage` 占多少、`local_estimate` 占多少）；无锚点 = `"local_estimate"`；缓冲区 = `"config"`；精确模式 = `"exact_count"`
5. `ead` / `buildContextUsage` 输出 4.6 的结构；`raw_max_tokens = context_window`；`model` = 实际模型名（未知时用请求名）
6. 线程安全；纯计算，除 `exact=True` 外不产生任何网络请求

**测试 `tests/test_token_context.py`**（消息用 `token_fakes.mk_usage` 构造）

- 公式逐项：`fixed = 100`、`buffer = 2000`、`window = 10000` → `available = 7900`；锚点 `input_tokens = 500`、新消息估算 50 → `messages = 450`，`total_tokens = 550`，`is_total_estimated = False`，`over_limit = False`
- 截断：锚点 `input_tokens = 20000` → `messages_raw = 19950 > 7900` → `messages = 7900`、`over_limit = True`、`free_space = 0`
- `max(0, …)`：锚点 `input_tokens = 40 < fixed = 100`、新消息 10 → `messages = 10`
- 无锚点：`is_total_estimated = True`，`messages == Tf(messages)`，锚点字段为 None
- 未知模型：`raw_max_tokens is None`、`percentage is None`、`over_limit is None`、`messages` 未截断
- `buildContextUsage`：键集合 ⊇ 规范 10 个字段；`categories` 名称序列 == `CATEGORY_NAMES`；`mcp_tools`/`memory_files`/`agents`/`skills` 是列表（默认空）；注册两个具名 `mcp_tools` 后各自出现在数组里且 `fixed` 相应增加
- `shouldAutocompact`：`messages = 8000`、`available = 7900` → True；`messages = 100` → False；`available is None` → False
- 14 个类别一个不少（防简化）

验证：`... -m pytest tests/test_token_context.py -q`

---

## 任务 7：`token_management/tracking.py` + `__init__.py`

**接口**

```python
class UsageAnchorHandler(BaseCallbackHandler):
    def __init__(self, session_id: str): ...
def configureTokenManagement(*, model_requested, messages_provider=None, system_prompt="", tools=(), **sources) -> None
def getAnchor(session_id) -> UsageAnchor | None
def resetForTests() -> None
```

**关键行为**

1. `on_chat_model_start`：按 `run_id` 记 `sent_state_count = sum(1 for m in messages[0] if m.type != "system")`（state 里没有 system 消息，实测类型只有 human/ai/tool）
2. `on_llm_end`：取出 `sent_state_count`；响应**没有** `usage_metadata` 时跳过（不覆盖旧锚点、不记账）；有则构造锚点（`normalizeUsage` + `response_metadata.model_name`），写进内存锚点表，并调用 `cost.recordCostState(session_id, usage, kind="chat", model=实际模型)`
3. 回调里的任何异常都不得向外抛：try/except → `logError(e, source="token_tracking")`
4. `on_llm_error`：不记锚点、不记账
5. `configureTokenManagement` 同时配置 `configureContextSources` 与 `configureExactCounter`

**`__init__.py`**：导出 4.2 全部规范名与语义别名 + `CATEGORY_NAMES`、`normalizeUsage`、`findLastUsageAnchor`、`UsageAnchor`、`shouldAutocompact`、`configureTokenManagement`、`getCostStats`/`getCountStats`；`resetForTests()` 依次复位 models 无状态、usage 无状态、estimate 无状态、context_usage、cost、count_tokens、tracking（含锚点表、client、缓存），幂等不抛异常。**不要导出名为 `cost`、`models`、`usage`、`estimate` 的对象**（会覆盖同名子模块，日志计划踩过）。

**测试 `tests/test_token_tracking.py`**（用 `tests/fakes.build_app`，回调里挂 `UsageAnchorHandler`，上下文来源按 fakes 配置：`system_prompt="sys"`、`tools=fakes.TOOLS`）

- `tools_then_done` 一轮后：内存锚点存在，`message_index == 3`（state = human, ai, tool, ai，最后一次调用发送了 3 条），`collectContextData` 的 `is_total_estimated is False`、`new_messages_count == 0`、`anchor.source == "callback"`
- 清掉内存锚点后 `collectContextData` 仍 `is_total_estimated is False`，`anchor.source == "derived"`
- 手工构造 `[human, ai(usage input=100), tool]`、内存里没有锚点 → `anchor.message_index == 1`、`new_messages_count == 1`、`messages_tokens == max(0, 100 - fixed) + Tf([tool])`
- 账本：一轮（两次模型调用，`tests/fakes.py` 的两种响应都带 usage）后 `by_kind["chat"]["requests"] == 2`；`tools_with_bad` 一轮抛错，但第一次调用的账已经记上（`requests == 1`）
- 默认路径零额外请求：`getCountStats()["requests"] == 0`
- `import token_management; token_management.resetForTests()` 不抛；导出名齐全

验证：`... -m pytest tests/test_token_tracking.py tests/test_exports.py -q`，并启用 conftest 里任务 0 注释掉的那段 fixture 后跑全量。

---

## 任务 8：接入 `server.py`（只允许这些改动）

1. import：`import token_management as tm`；把 `from agent_loop import app as agent` 改为 `from agent_loop import SYSTEM_PROMPT, TOOLS, app as agent, llm as agent_llm`
2. lifespan 的 `startup` 分支里加：

```python
    tm.configureTokenManagement(
        model_requested=MODEL_NAME.split(":", 1)[-1],      # "deepseek-chat"
        messages_provider=lambda sid: agent.get_state(_config(sid)).values.get("messages", []),
        system_prompt=SYSTEM_PROMPT,
        tools=TOOLS,
    )
    tm.configureExactCounter(openai_client=agent_llm.root_client)
```

3. `/chat`：`cfg.update(agent_logging.buildRunConfig(ctx))` 之后加一行 `cfg["callbacks"].append(tm.UsageAnchorHandler(req.session_id))`；`recordTurnEnd` 之前（`try` 内、`save_messages` 之后）加：

```python
                usage = tm.collectContextData(req.session_id, messages)
                agent_logging.logForDebugging(
                    f"context usage total={usage['total_tokens']} messages={usage['messages_tokens']} "
                    f"fixed={usage['fixed']} estimated={usage['is_total_estimated']}",
                    {"level": "info", "category": "context"},
                    session_id=req.session_id, turn_id=ctx.turn_id,
                )
```

   并在设置响应头处追加（用 `tm.buildContextUsage(usage)`）：`X-Context-Tokens` = `total_tokens`、`X-Context-Percent` = `percentage`（None → `"unknown"`）、`X-Context-Estimated` = `"true"/"false"`。估算模式下 `collectContextData` 抛错不得影响回复：用 try/except 包住，失败时 `logError(e, source="token_context")`、头不设
4. 新增四个接口（第 5 节表格）：

```python
@api.get("/context/{session_id}")
def context_usage(session_id: str):
    _ensure_restored(session_id)
    return tm.buildContextUsage(tm.collectContextData(session_id))

@api.post("/context/{session_id}/count")
def context_usage_exact(session_id: str):
    _ensure_restored(session_id)
    return tm.buildContextUsage(tm.collectContextData(session_id, exact=True))

@api.get("/cost/{session_id}")
def cost_session(session_id: str):
    return tm.ownCostLedger(session_id).snapshot()

@api.get("/cost")
def cost_all():
    return tm.globalCostLedger()
```

5. `reset`：不删账本，加一行注释说明。其余不动

验证：`& e:/Download/temp/bug_repair_agent/.venv/Scripts/python.exe -c "import server; print([r.path for r in server.api.routes if 'context' in r.path or 'cost' in r.path])"` 输出 4 个路径；`... -m pytest -q` 全绿

---

## 任务 9：全量回归 + 手工验收

**自动化**：`pytest -q` 全绿，用例数写进交付说明；`md5sum agent_loop.py session_store.py` 与执行前一致（`agent_loop.py` = `c73d4481e95931a7b53b09eb8f89c9a2`）。

**手工验收**（会真实调用 DeepSeek，约 6 次对话 + 若干免费的 count_tokens + 2 次计费的降级请求）

```powershell
cd e:\Download\temp\bug_repair_agent
$env:PYTHONIOENCODING = "utf-8"
& .venv\Scripts\python.exe run.py --debug            # 终端 A
# 终端 B
$b = [System.Text.Encoding]::UTF8.GetBytes('{"session_id":"tok-1","message":"我叫小明，请记住我的名字"}')
$r = Invoke-WebRequest -Uri http://127.0.0.1:8000/chat -Method Post -ContentType "application/json; charset=utf-8" -Body $b
$r.Headers["X-Context-Tokens"]; $r.Headers["X-Context-Percent"]; $r.Headers["X-Context-Estimated"]   # 首轮结束后锚点已存在：Estimated=False
$b = [System.Text.Encoding]::UTF8.GetBytes('{"session_id":"tok-1","message":"请帮我调用 tool1 处理一下 hello"}')
$r2 = Invoke-WebRequest -Uri http://127.0.0.1:8000/chat -Method Post -ContentType "application/json; charset=utf-8" -Body $b
$r2.Headers["X-Context-Tokens"]; $r2.Headers["X-Context-Percent"]     # 应大于首轮
Invoke-RestMethod -Uri http://127.0.0.1:8000/context/tok-1 | ConvertTo-Json -Depth 5     # categories 14 项；is_total_estimated=False；anchor.message_index = 消息数-1
Invoke-RestMethod -Uri http://127.0.0.1:8000/cost/tok-1 | ConvertTo-Json -Depth 5          # by_kind.chat.requests 与 transcript 里 assistant 条数一致；cache_read_tokens > 0
Invoke-RestMethod -Uri http://127.0.0.1:8000/context/tok-1/count -Method Post | ConvertTo-Json -Depth 5   # 免费精确模式：fixed 类别 is_estimated=False；count_method=count_tokens
Get-Content "$HOME\.bug_repair_agent\debug\latest" | ForEach-Object { Select-String -Path (Join-Path "$HOME\.bug_repair_agent\debug" $_) -Pattern "context usage" } | Select-Object -First 3
# Ctrl+C 停服 → 重启（不带 --debug）→ 同一会话再问一轮
Invoke-RestMethod -Uri http://127.0.0.1:8000/context/tok-1 | ConvertTo-Json -Depth 5     # anchor.source=derived，is_total_estimated=False
Invoke-RestMethod -Uri http://127.0.0.1:8000/cost/tok-1 | ConvertTo-Json -Depth 5          # 账本仍在，数值 ≥ 停服前
Invoke-RestMethod -Uri http://127.0.0.1:8000/cost | ConvertTo-Json -Depth 5               # 汇总
# 降级路径（计费，约 2 次 max_tokens=1 请求）：停服后带环境变量重启
$env:TOKEN_EXACT_METHOD = "fallback"
Invoke-RestMethod -Uri http://127.0.0.1:8000/context/tok-1/count -Method Post | ConvertTo-Json -Depth 5   # count_method=fallback；fixed 类别 is_estimated=False
Invoke-RestMethod -Uri http://127.0.0.1:8000/cost/tok-1 | ConvertTo-Json -Depth 5          # by_kind.count_tokens.requests > 0 且有 cost
```

最后核对：`/chat` 默认路径没有产生任何 `count_tokens`/`fallback` 请求（账本 `by_kind.count_tokens.requests` 只在调用 `/count` 后才变）；全部日志文件 `Select-String -SimpleMatch "sk-"` 无结果。

---

## 已知坑位（执行 AI 必读）

1. **DeepSeek 默认开思考模式**：CountTokens 请求里带 assistant 消息必须加 `"thinking": {"type": "disabled"}`，否则 400（已实测）。`messages` 至少一条，空列表 400
2. **两种格式计数不一致**：同一句话 Anthropic 格式 36、OpenAI 格式 10；一个工具在 Anthropic 格式里约 262 tokens。所以精确模式一律用差分计数，且不与 API Usage 锚点混算
3. **`input_tokens` 含缓存命中**：`cache_read` 是其中一部分。记账必须拆成 `input_uncached`、`cache_read`、`cache_creation`、`output` 四个桶，别把 `input_tokens` 整体按未命中价计
4. **实际模型 ≠ 请求模型**：请求 `deepseek-chat`，返回 `deepseek-flash`。查窗口/价格用 `response_metadata.model_name`，请求名只做别名兜底
5. **回调线程**：`on_llm_end` 可能在别的线程执行，锚点表和账本都要加锁
6. **锚点下标语义**：`message_index` 是「那次调用发送的 state 消息条数」，等于承载 Usage 的 AIMessage 在 state 列表里的下标；新消息从 `message_index + 1` 开始
7. **`max_tokens=1` 降级会计费**：绝不能出现在 `/chat` 默认路径里；每次都要记进账本 `kind=count_tokens`
8. **不要用 `zoneinfo`**：Windows 上没有 tzdata，峰谷判断用固定 UTC+8
9. **包级导出名不要与子模块同名**（`cost`、`models`、`usage`、`estimate`、`tracking`）；否则 `from . import x` 会拿到被导出的函数
10. **测试别 import `agent_loop`**：会触发 `load_dotenv` 和真实模型对象；需要的常量在测试里复制
11. `load_dotenv(override=True)` 会覆盖系统环境变量；验证 `TOKEN_EXACT_METHOD` 用当前 PowerShell 的 `$env:`，不要写进 `.env`
12. uvicorn 在 Ctrl+Break 下退出码是 3，属正常；判断优雅停服看 `Application shutdown complete`
13. `.env` 里的密钥绝对不能出现在任何代码、日志、测试、输出中；验证输出里出现 `sk-` 开头字符串视为泄漏，立即停止并提醒用户

## 不在本计划范围（除非用户追加要求）

- 上下文压缩本身（只提供 `shouldAutocompact` 判断；压缩发生时可复用 `agent_logging.recordCompactBoundary`）
- MCP / agents / memory files / skills 的实际内容（只保留类别与注册入口）
- 真实 Anthropic / Bedrock 环境联调（分支逻辑有测试，未在真实环境验证）
- 用 tiktoken 做更准的本地估算（venv 里已装，`llm.get_num_tokens_from_messages` 离线可用；规范要求的是 bytes/token，所以没采用）
- 法定节假日的峰谷判断
