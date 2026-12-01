# Langfuse：合并前后指标对比

> 目标：同一批场景在两个版本上各跑一遍，把**延迟 / token / 成本 / 工具错误率 / 质量分**
> 写进 Langfuse，按 `release` 对比；代码规模类指标不在这里（用 `scripts/metrics.py`）。

## 1. 前提

`.env` 里已有（缺一不可）：

```text
LANGFUSE_PUBLIC_KEY=pk-lf-...
LANGFUSE_SECRET_KEY=sk-lf-...
LANGFUSE_BASE_URL=https://us.cloud.langfuse.com
DEEPSEEK_API_KEY=sk-...          # Agent 与裁判都用它
```

直连连不上时脚本会**自动**回退到 `http://127.0.0.1:12450`，也可以显式指定：

```bash
python scripts/langfuse_compare.py --proxy http://127.0.0.1:12450
```

## 2. 一条命令

```bash
# 6 场景 × 3 轮 × 2 版本 = 36 次对话 + 裁判调用（约 4–6 分钟，约 ¥0.05–0.10）
python scripts/langfuse_compare.py --base main --head HEAD --repeat 3
```

脚本做的事：

1. `auth_check` 确认凭据可用（失败直接退出，不会白跑 36 次）
2. 两个 ref 各检出到 `.metrics/langfuse/worktrees/<ref>`（不切分支、不动工作区）
3. 把 `scripts/langfuse_eval_one.py` 复制进去，**各自跑自己的代码**
4. 每条 trace 打 `release=<ref>@<sha>`，回写 7 个 score
5. 回读 Langfuse 校验 36 条 trace 是否真的落库
6. 生成 `.metrics/langfuse/report.md` 与 `report.json`

## 3. Langfuse 里看什么

- **Tracing → 按 `release` 过滤**：两个版本的逐条对话，展开可看到 `CHAIN thought` /
  `GENERATION ChatDeepSeek` / `TOOL Read|Write|Edit` 的嵌套与各自耗时
- **Scores**（每条 trace 上）：`tool_correctness`、`correctness`、`case_passed`、
  `duration_ms`、`steps`、`tool_errors`、`cost_cny`
- **Dashboard**：按 release 分组看 p50/p95 延迟、平均分、成本趋势
- **Datasets**：`bug-repair-eval`（6 条固定场景），后续可用 `run_experiment` 做多版本对比

## 4. 幂等与校验语义

- `trace_id = create_trace_id(seed="<release>|<scenario>|<iteration>")`：同一用例重跑会命中
  同一条 trace，不会制造重复样本
- `score_id = "<trace_id>:<name>"`：重跑是**覆盖**而不是累加，均分不会被重复计数污染
- 校验区分三种情况，不会混淆：
  - `missing`：查询成功但查不到 → 真的没落库，退出码 1
  - `unverified`：查询本身超时/报错，重试 5 次仍无法确认 → 退出码 1，提示去查网络
  - 入库有延迟：第一次查不到会重试（4s × 5），避免把"还没入库"误判成"丢数据"

## 5. GitHub Actions

`.github/workflows/langfuse-eval.yml`（手动触发，避免 PR 每次都烧钱）：

```text
BASE_REF（默认 main） / head（默认触发分支） / repeat（默认 3）
```

需要的 secrets：`LANGFUSE_PUBLIC_KEY`、`LANGFUSE_SECRET_KEY`、`LANGFUSE_BASE_URL`、`DEEPSEEK_API_KEY`。
报告同时写进 Job Summary 并作为 artifact 上传。注意 `fetch-depth: 0` —— worktree 要能检出 base。

## 6. 加场景

改 `evaluation/scenarios.py`：`input` / `files` / `expected_tools` / `expected_output`。
两个版本必须用**同一份场景**才有可比性；脚本按 ref 各自检出，所以改动要进 base 分支才生效。

## 7. 已知限制

| 限制 | 说明 |
|---|---|
| 样本小 | 每场景 3 次，p95 只有参考意义；要下结论至少 10 次 |
| 延迟含网络 | 跨境 API 抖动大，两版差异小于 10% 时不要当作回归 |
| 成本口径 | 报告用仓库内价目表（人民币、峰谷价）计算；Langfuse 的 cost 列取决于项目币种与自定义模型价格，可能不一致，**以报告为准** |
| 裁判抖动 | GEval 0.9 与 1.0 之间属正常波动，单条差异要先看 trace 再定性 |
| 数据出境 | trace 含对话与工具结果，发往 Langfuse Cloud；如需脱敏在 `Langfuse(mask=...)` 处理 |
