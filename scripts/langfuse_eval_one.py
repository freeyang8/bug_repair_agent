"""在**某个版本的工作区**里跑评测场景，并把结果写到 Langfuse。

这个脚本会被复制到 ref 对应的 worktree 里执行，所以：
  - 它只用该版本自己的 agent_loop / harness / scenarios（两版代码各自真实运行）
  - 不在 main 上新增依赖，也不读取调用方的 sys.path

每个（场景 × 轮次）产生一条 trace：
  trace_id 由 release|scenario|iteration 确定性生成（重跑不会产生重复 trace）
  trace 上带 release（客户端级）、运行元数据、以及 DeepEval 指标分数

用法（由 scripts/langfuse_compare.py 调用）：
    python scripts/langfuse_eval_one.py --release main@f22a154 --repeat 3 --out result.json
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "evaluation"))

os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "1")
# 本地直接跑时读 .env；在 worktree 里没有 .env，环境变量由调用方注入
try:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env", override=False)
except Exception:  # noqa: BLE001
    pass
os.environ.setdefault("BUG_REPAIR_AGENT_HOME", str(ROOT / ".metrics" / "lf_home"))


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(block.get("text") or "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
    return str(content or "")


def _usage_of(messages):
    """从 AI 消息累计真实 Usage（只认 API 返回值，不用本地估算）。"""
    total = {"input_tokens": 0, "output_tokens": 0, "cache_read": 0, "cache_creation": 0}
    try:
        from token_management.usage import normalizeUsage
    except Exception:
        return total
    for message in messages:
        if getattr(message, "type", None) != "ai":
            continue
        usage = getattr(message, "usage_metadata", None)
        if not usage:
            continue
        normalized = normalizeUsage(usage, getattr(message, "response_metadata", None))
        total["input_tokens"] += int(normalized.get("input_tokens") or 0)
        total["output_tokens"] += int(normalized.get("output_tokens") or 0)
        total["cache_read"] += int(normalized.get("cache_read") or 0)
        total["cache_creation"] += int(normalized.get("cache_creation") or 0)
    return total


def _cost_of(usage):
    """按该版本自带的价目表算成本（人民币）。价目表缺失就返回 None。"""
    try:
        from token_management.models import pricingFor, pricingTier

        pricing = pricingFor("deepseek-flash")
        if pricing is None:
            return None, pricingTier()
        scale = 1_000_000
        uncached = max(
            0,
            usage["input_tokens"] - usage["cache_read"] - usage["cache_creation"],
        )
        cost = (
            uncached / scale * pricing.input
            + usage["cache_read"] / scale * pricing.cache_read
            + usage["cache_creation"] / scale * pricing.cache_creation
            + usage["output_tokens"] / scale * pricing.output
        )
        return round(cost, 8), pricingTier()
    except Exception:
        return None, None


def run_case(app, scenario, release, session_id, handler):
    """跑一次场景，返回（回复, 工具调用, 错误数, 轮数, 消息）。"""
    config = {
        "configurable": {"thread_id": session_id},
        "recursion_limit": 12,
        "callbacks": [handler],
        "metadata": {
            "langfuse_session_id": session_id,
            "langfuse_tags": [release, "eval"],
            "langfuse_trace_name": f"eval:{scenario['id']}",
        },
    }
    result = app.invoke({"messages": [("user", scenario["input"])]}, config)
    messages = result["messages"]

    reply = ""
    for message in reversed(messages):
        if getattr(message, "type", None) == "ai" and not getattr(message, "tool_calls", None):
            reply = _text_of(message.content)
            if reply:
                break

    tool_calls = []
    tool_errors = 0
    for message in messages:
        for call in getattr(message, "tool_calls", None) or []:
            tool_calls.append({"name": call["name"], "args": dict(call.get("args") or {})})
        if getattr(message, "type", None) == "tool":
            status = getattr(message, "status", None)
            text = _text_of(message.content)
            if status == "error" or text.lstrip().lower().startswith(("error", "permission")):
                tool_errors += 1

    steps = len([m for m in messages if getattr(m, "type", None) == "ai"])
    return reply, tool_calls, tool_errors, steps, messages


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--release", required=True, help="release 标签，如 main@f22a154")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--out", required=True)
    parser.add_argument("--only", default=None, help="只跑某个场景 id（调试用）")
    args = parser.parse_args(argv)

    from langfuse import Langfuse
    from langfuse.langchain import CallbackHandler
    from langfuse.types import TraceContext
    from deepeval.test_case import LLMTestCase, ToolCall

    from scenarios import SCENARIOS, metricsFor
    import harness

    client = Langfuse(release=args.release)
    if not client.auth_check():
        print(json.dumps({"error": "langfuse auth_check failed"}))
        return 2

    records = []
    scenarios = [s for s in SCENARIOS if not args.only or s["id"] == args.only]
    for scenario in scenarios:
        for iteration in range(args.repeat):
            case_id = f"{scenario['id']}#{iteration}"
            trace_id = client.create_trace_id(
                seed=f"{args.release}|{scenario['id']}|{iteration}"
            )
            context = TraceContext(trace_id=trace_id)
            handler = CallbackHandler(trace_context=context)
            record = {
                "release": args.release,
                "scenario": scenario["id"],
                "iteration": iteration,
                "trace_id": trace_id,
                "session_id": f"{args.release}:{scenario['id']}:{iteration}",
            }
            started = time.perf_counter()
            print(f"[{args.release}] {case_id} …", flush=True)
            try:
                with client.start_as_current_observation(
                    name=f"eval:{scenario['id']}",
                    as_type="agent",
                    trace_context=context,
                    input=scenario["input"],
                    metadata={
                        "release": args.release,
                        "scenario": scenario["id"],
                        "iteration": iteration,
                    },
                    version=args.release,
                ):
                    with harness.workspace():
                        for path, content in (scenario.get("files") or {}).items():
                            harness.seed_file(path, content)
                        reply, calls, tool_errors, steps, messages = run_case(
                            harness.app,
                            scenario,
                            args.release,
                            f"{args.release}-{scenario['id']}-{iteration}",
                            handler,
                        )
                    # 根跨度要显式写 output，否则 trace 顶部会显示 undefined
                    client.update_current_span(output=reply or "(empty reply)")
                duration_ms = int((time.perf_counter() - started) * 1000)
                usage = _usage_of(messages)
                cost, tier = _cost_of(usage)

                test_case = LLMTestCase(
                    input=scenario["input"],
                    actual_output=reply,
                    expected_output=scenario["expected_output"],
                    tools_called=[ToolCall(name=c["name"], input_parameters=c["args"]) for c in calls],
                    expected_tools=scenario["expected_tools"],
                    flaky=False,
                )
                scores = {}
                for metric in metricsFor(scenario):
                    try:
                        metric.measure(test_case)
                        scores[metric.__class__.__name__] = {
                            "score": float(metric.score or 0.0),
                            "success": bool(metric.success),
                            "reason": (getattr(metric, "reason", None) or "")[:400],
                        }
                    except Exception as exc:  # 裁判失败不能吞掉整轮结果
                        scores[metric.__class__.__name__] = {
                            "score": 0.0,
                            "success": False,
                            "reason": f"metric error: {exc}"[:400],
                        }

                tool_score = scores.get("ToolCorrectnessMetric", {}).get("score", 0.0)
                quality_score = scores.get("GEval", {}).get("score", 0.0)
                record.update(
                    {
                        "ok": True,
                        "reply": reply[:2000],
                        "tool_calls": len(calls),
                        "tool_errors": tool_errors,
                        "steps": steps,
                        "duration_ms": duration_ms,
                        "usage": usage,
                        "cost_cny": cost,
                        "tier": tier,
                        "scores": scores,
                        "tool_score": tool_score,
                        "quality_score": quality_score,
                    }
                )

                # 把可聚合的指标回写成 trace score，Dashboard 可按 release 对比。
                # score_id 固定 => 同一条 trace 重跑时覆盖而不是累加，避免均分被重复计数污染
                try:
                    def put_score(name: str, value: float) -> None:
                        client.create_score(
                            score_id=f"{trace_id}:{name}",
                            trace_id=trace_id,
                            name=name,
                            value=float(value),
                            data_type="NUMERIC",
                        )

                    put_score("tool_correctness", tool_score)
                    put_score("correctness", quality_score)
                    put_score("tool_errors", tool_errors)
                    put_score("duration_ms", duration_ms)
                    put_score("steps", steps)
                    if cost is not None:
                        put_score("cost_cny", cost)
                    put_score(
                        "case_passed",
                        1.0
                        if (
                            scores.get("ToolCorrectnessMetric", {}).get("success")
                            and scores.get("GEval", {}).get("success")
                        )
                        else 0.0,
                    )
                except Exception as exc:
                    record["score_error"] = str(exc)[:200]

            except Exception as exc:  # noqa: BLE001 - 单条失败要留在报告里
                record.update(
                    {
                        "ok": False,
                        "error": f"{type(exc).__name__}: {exc}"[:400],
                        "traceback": traceback.format_exc()[-1200:],
                        "duration_ms": int((time.perf_counter() - started) * 1000),
                    }
                )
            records.append(record)
            print(
                f"[{args.release}] {case_id} -> ok={record.get('ok')} "
                f"tool={record.get('tool_score')} quality={record.get('quality_score')} "
                f"{record.get('duration_ms')}ms",
                flush=True,
            )

    client.flush()
    summary = {
        "release": args.release,
        "repeat": args.repeat,
        "cases": len(records),
        "ok": sum(1 for r in records if r.get("ok")),
        "duration_ms_median": statistics.median(
            [r.get("duration_ms", 0) for r in records]
        ) if records else 0,
        "records": records,
    }
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[{args.release}] 写入 {args.out}（{summary['ok']}/{summary['cases']} 成功）", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
