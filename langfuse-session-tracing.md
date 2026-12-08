# Langfuse 会话追踪重建

## 目标

用户通过网页对话窗口发送一条消息时，Langfuse 必须生成一条 trace；同一会话的多轮 trace 以 `session_id` 聚合，并包含该轮输入、最终输出、模型/工具子 observation 及状态。

## 当前进度

- [x] 删除旧的 `feat/langfuse-session-tracing` 分支，并创建 `fix/langfuse-chat-tracing`。
- [x] 确认旧分支只调整依赖，没有实现任何 trace。
- [x] 勘查链路：前端调用 `POST /chat`；后端 `startTurn` / `turnScope` 定义每轮边界，并向 LangChain 配置回调。
- [x] 确认 SDK 5.2.0：`propagate_attributes(session_id=...)` 做会话聚合，`langfuse.langchain.CallbackHandler` 捕获模型和工具子节点。
- [x] 实现 root observation 与 LangChain 回调接入；观测层异常不会中断聊天。
- [x] 隔离测试覆盖成功、异常、无密钥和显式关闭路径；聚焦测试在 Python 3.12 / CPU 环境通过：`20 passed`。
- [x] 真实 `POST /chat` 路径测试已通过：root trace 写入输入与输出、带有 `session_id`，且 LangChain callback 确实进入 agent 配置（`5 passed`）。
- [x] 完整回归测试通过：`1076 passed, 9 skipped in 34.07s`；跳过数与项目基线一致（新增 5 项追踪测试）。
- [x] API 契约检查通过：24 个前端调用、43 个后端操作，OpenAPI 快照无漂移。

## 验证记录

| 检查 | 命令 | 结果 |
| --- | --- | --- |
| 聚焦测试 | `./.venv/Scripts/python.exe -m pytest -q tests/test_langfuse_tracing.py tests/test_instrument.py tests/test_server_ui.py` | `20 passed` |
| `/chat` 接入测试 | `./.venv/Scripts/python.exe -m pytest -q tests/test_langfuse_tracing.py` | `5 passed` |
| 完整回归 | `./.venv/Scripts/python.exe -m pytest -q` | `1076 passed, 9 skipped` |
| API 契约 | `./.venv/Scripts/python.exe scripts/api_contract.py` | `API contract OK` |

所有验证均在本机 Python 3.12 的 CPU 环境完成；本次未使用 GPU。

## 实现思路

1. 每个 `POST /chat` 创建名为 `chat`、类型为 `chain` 的 root observation。
2. root input 写用户消息，成功后写最终回复；异常时标记 error。
3. 以 `session_id` 聚合多轮；`turn_id` 和客户端 `X-Trace-Id` 保留为 metadata，既有响应头不变。
4. root 激活期间加入 Langfuse 的 LangChain callback，使模型、工具和图步骤关联到同一 trace。
5. 仅在两个密钥均存在且 `LANGFUSE_TRACING` 不为 `0/false/no/off` 时开启。缺配置或观测代码异常均不影响聊天。
6. 服务退出时再关闭 SDK exporter；每轮不做同步网络 flush，避免观测平台拖慢对话。

## 配置与隐私

```env
LANGFUSE_PUBLIC_KEY=pk-lf-...
LANGFUSE_SECRET_KEY=sk-lf-...
LANGFUSE_BASE_URL=https://cloud.langfuse.com
LANGFUSE_TRACING=1
```

Trace 会包含用户消息、模型回复和工具相关内容；请只连接符合数据处理要求的 Langfuse 项目。
