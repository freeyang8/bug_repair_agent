"""合并前后对比（Langfuse 版）：两个 ref 各跑一遍同一套场景，指标写进 Langfuse。

流程：
  1. 读 `.env`（不打印密钥），auth_check 确认凭据可用；必要时走代理
  2. 每个 ref 检出到独立 worktree，把 `scripts/langfuse_eval_one.py` 复制进去
  3. 两个版本各自真实运行（各自的 agent_loop / 工具 / 提示词），trace 打 release 标签
  4. 回读 Langfuse 校验 trace 是否真的落库（数量不符直接失败，不给"空 Dashboard"留余地）
  5. 生成本地对比表（延迟 / token / 成本 / 工具错误率 / 分数）+ 每个用例的 trace 链接

用法：
    python scripts/langfuse_compare.py                       # main vs HEAD
    python scripts/langfuse_compare.py --base main --head feat/workspace-context
    python scripts/langfuse_compare.py --repeat 3 --proxy http://127.0.0.1:12450
    python scripts/langfuse_compare.py --skip-run --from-json .metrics/langfuse/*.json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / ".metrics" / "langfuse"
WORKTREES = OUT_DIR / "worktrees"
RUNNER = ROOT / "scripts" / "langfuse_eval_one.py"


# ---------------------------------------------------------------- 环境


def load_env_file(path: Path) -> dict:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, raw = line.partition("=")
        value = raw.strip().strip('"').strip("'")
        if value:
            values[key.strip()] = value
    return values


def build_env(base_env: dict, proxy: str | None) -> dict:
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.update(base_env)
    if "LANGFUSE_BASE_URL" in base_env:
        env.setdefault("LANGFUSE_HOST", base_env["LANGFUSE_BASE_URL"])
    if proxy:
        env["HTTPS_PROXY"] = proxy
        env["HTTP_PROXY"] = proxy
    env["PYTHONIOENCODING"] = "utf-8"
    env["DEEPEVAL_TELEMETRY_OPT_OUT"] = "1"
    env["DEEPEVAL_DISABLE_DOTENV"] = "1"
    return env


def make_client(env: dict, proxy: str | None = None):
    from langfuse import Langfuse

    os.environ.update(
        {
            k: env[k]
            for k in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL")
            if k in env
        }
    )
    if "LANGFUSE_BASE_URL" in env:
        os.environ.setdefault("LANGFUSE_HOST", env["LANGFUSE_BASE_URL"])
    if proxy:
        os.environ["HTTPS_PROXY"] = proxy
        os.environ["HTTP_PROXY"] = proxy
    return Langfuse()


def check_auth(env: dict, proxy: str | None) -> tuple[bool, str]:
    try:
        client = make_client(env, proxy)
        if client.auth_check():
            return True, "ok"
        return False, "auth_check 返回 False（key 或 host 不匹配）"
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"[:300]


# ---------------------------------------------------------------- worktree


def run(cmd, *, cwd, env, timeout=3600):
    return subprocess.run(
        [str(part) for part in cmd],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def git(*args, cwd=ROOT) -> str:
    result = run(["git", *args], cwd=cwd, env=os.environ.copy())
    if result.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} 失败：{result.stderr.strip()}")
    return result.stdout.strip()


def safe_name(ref: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "-", ref)


def add_worktree(ref: str, rev: str) -> Path:
    WORKTREES.mkdir(parents=True, exist_ok=True)
    path = WORKTREES / safe_name(ref)
    if path.exists():
        remove_worktree(path)
    git("worktree", "add", "--detach", str(path), rev)
    target = path / "scripts" / "langfuse_eval_one.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(RUNNER, target)
    return path


def remove_worktree(path: Path) -> None:
    path = path.resolve()
    if WORKTREES.resolve() not in path.parents:
        return
    run(["git", "worktree", "remove", "--force", str(path)], cwd=ROOT, env=os.environ.copy())
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
    run(["git", "worktree", "prune"], cwd=ROOT, env=os.environ.copy())


# ---------------------------------------------------------------- 数据集


def ensure_dataset(client, scenarios: list[dict], dataset_name: str) -> str:
    """把场景写成 dataset（幂等）。失败只警告，不影响对比。"""
    try:
        client.create_dataset(
            name=dataset_name,
            description="bug_repair_agent 合并前后对比用的固定场景集",
        )
    except Exception:
        pass
    for scenario in scenarios:
        try:
            client.create_dataset_item(
                dataset_name=dataset_name,
                id=scenario["id"],
                input=scenario["input"],
                expected_output=scenario["expected_output"],
                metadata={"expected_tools": [c.name for c in scenario["expected_tools"]]},
            )
        except Exception:
            continue
    return dataset_name


# ---------------------------------------------------------------- 校验


def verify_traces(client, records: list[dict], *, attempts: int = 5, delay: float = 4.0) -> dict:
    """回读每条 trace 是否存在。

    区分两种情况，不能混为一谈：
      - missing     ：查询成功但查不到（真的没落库）
      - unverified  ：查询本身失败（超时/网络），重试后仍无法确认
    入库有延迟，所以先重试再判定。
    """
    pending = {r["trace_id"]: None for r in records if r.get("trace_id")}
    status: dict[str, str] = {}
    for attempt in range(1, attempts + 1):
        for trace_id in list(pending):
            try:
                page = client.api.observations.get_many(trace_id=trace_id, limit=1)
                rows = list(page.data or []) if hasattr(page, "data") else []
                if rows:
                    pending.pop(trace_id, None)
                    status.pop(trace_id, None)
                else:
                    status[trace_id] = "not_found"
            except Exception as exc:  # noqa: BLE001 - 网络问题要继续重试
                status[trace_id] = type(exc).__name__
        if not pending:
            break
        if attempt < attempts:
            print(
                f"[compare] trace 校验第 {attempt} 轮：仍有 {len(pending)} 条未确认，"
                f"{delay:.0f}s 后重试",
                flush=True,
            )
            time.sleep(delay)

    missing = [tid for tid in pending if status.get(tid) == "not_found"]
    unverified = [
        f"{tid} ({status.get(tid, 'unknown')})" for tid in pending if status.get(tid) != "not_found"
    ]
    return {
        "checked": len(records),
        "missing": missing,
        "unverified": unverified,
        "attempts": attempts,
    }


# ---------------------------------------------------------------- 汇总


def mean(values) -> float:
    numbers = [float(v) for v in values if v is not None]
    return round(statistics.fmean(numbers), 4) if numbers else 0.0


def percentile(values, ratio: float) -> float:
    numbers = sorted(float(v) for v in values if v is not None)
    if not numbers:
        return 0.0
    index = min(len(numbers) - 1, int(round((len(numbers) - 1) * ratio)))
    return round(numbers[index], 1)


def summarize(records: list[dict]) -> dict:
    ok = [r for r in records if r.get("ok")]
    tool = [r.get("tool_score") for r in ok]
    quality = [r.get("quality_score") for r in ok]
    durations = [r.get("duration_ms") for r in ok]
    passed = sum(
        1
        for r in ok
        if (r.get("scores", {}).get("ToolCorrectnessMetric", {}).get("success")
            and r.get("scores", {}).get("GEval", {}).get("success"))
    )
    total_calls = sum(int(r.get("tool_calls") or 0) for r in ok)
    total_errors = sum(int(r.get("tool_errors") or 0) for r in ok)
    cost = [r.get("cost_cny") for r in ok if r.get("cost_cny") is not None]
    return {
        "cases": len(records),
        "ok": len(ok),
        "failed": len(records) - len(ok),
        "passed": passed,
        "pass_rate": round(passed / len(ok), 3) if ok else 0.0,
        "tool_score": mean(tool),
        "quality_score": mean(quality),
        "duration_p50": percentile(durations, 0.50),
        "duration_p95": percentile(durations, 0.95),
        "duration_mean": mean(durations),
        "steps_mean": mean([r.get("steps") for r in ok]),
        "tool_calls_mean": mean([r.get("tool_calls") for r in ok]),
        "tool_error_rate": round(total_errors / total_calls, 3) if total_calls else 0.0,
        "input_tokens": sum(int((r.get("usage") or {}).get("input_tokens") or 0) for r in ok),
        "output_tokens": sum(int((r.get("usage") or {}).get("output_tokens") or 0) for r in ok),
        "cost_cny": round(sum(cost), 6) if cost else None,
        "cost_per_case": round(sum(cost) / len(cost), 6) if cost else None,
        "tier": next((r.get("tier") for r in ok if r.get("tier")), None),
    }


def fmt(value, digits: int = 2) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        return f"{value:,.{digits}f}"
    return str(value)


def delta(before, after, *, digits: int = 2, higher_is_better: bool = True) -> str:
    if before is None or after is None:
        return "—"
    diff = after - before
    if abs(diff) < 10 ** (-digits) / 2:
        return "0"
    arrow = ""
    if isinstance(before, (int, float)) and isinstance(after, (int, float)):
        improvement = diff > 0 if higher_is_better else diff < 0
        arrow = " ▲" if improvement else " ▼"
    pct = f" ({diff / before * 100:+.0f}%)" if before else ""
    return f"{diff:+.{digits}f}{pct}{arrow}"


def render(base: str, head: str, before: dict, after: dict, meta: dict) -> str:
    rows = [
        ("用例数", before["cases"], after["cases"], 0, True),
        ("成功执行", before["ok"], after["ok"], 0, True),
        ("通过（两项指标都达标）", before["passed"], after["passed"], 0, True),
        ("通过率", before["pass_rate"], after["pass_rate"], 3, True),
        ("工具正确性 均分", before["tool_score"], after["tool_score"], 4, True),
        ("答案正确性 均分", before["quality_score"], after["quality_score"], 4, True),
        ("延迟 p50（ms）", before["duration_p50"], after["duration_p50"], 1, False),
        ("延迟 p95（ms）", before["duration_p95"], after["duration_p95"], 1, False),
        ("平均 LLM 轮数", before["steps_mean"], after["steps_mean"], 2, False),
        ("平均工具调用数", before["tool_calls_mean"], after["tool_calls_mean"], 2, False),
        ("工具错误率", before["tool_error_rate"], after["tool_error_rate"], 3, False),
        ("输入 tokens", before["input_tokens"], after["input_tokens"], 0, False),
        ("输出 tokens", before["output_tokens"], after["output_tokens"], 0, False),
        ("成本（CNY）", before["cost_cny"], after["cost_cny"], 6, False),
        ("单例成本（CNY）", before["cost_per_case"], after["cost_per_case"], 6, False),
    ]
    lines = [
        f"# Langfuse 合并前后对比：{base} → {head}",
        "",
        f"- 合并前 release：`{meta['base_release']}`",
        f"- 合并后 release：`{meta['head_release']}`",
        f"- 每场景重复：{meta['repeat']} 次",
        f"- 生成时间：{meta['generated_at']}",
        f"- Langfuse：{meta['host']}",
        "",
        "| 指标 | 合并前 | 合并后 | 变化 |",
        "|---|---:|---:|---:|",
    ]
    for label, before_value, after_value, digits, better_high in rows:
        lines.append(
            f"| {label} | {fmt(before_value, digits)} | {fmt(after_value, digits)} | "
            f"{delta(before_value, after_value, digits=digits, higher_is_better=better_high)} |"
        )
    lines += [
        "",
        "> 成本按仓库内价目表（人民币，峰谷价）计算，与 Langfuse 的计费币种无关；",
        "> token 只认 API 返回的 Usage，不用本地估算。",
        "> ▲ 变好、▼ 变差（延迟 / token / 成本越低越好，分数越高越好）。",
        "",
        "## 逐用例结果",
        "",
        "| 版本 | 场景 | 轮次 | 工具分 | 质量分 | 延迟(ms) | trace |",
        "|---|---|---:|---:|---:|---:|---|",
    ]
    for record in meta["records"]:
        link = record.get("trace_url") or ""
        cell = f"[打开]({link})" if link else "—"
        lines.append(
            f"| {record.get('release', '')} | {record['scenario']} | {record['iteration']} | "
            f"{fmt(record.get('tool_score'), 2)} | {fmt(record.get('quality_score'), 2)} | "
            f"{fmt(record.get('duration_ms'), 0)} | {cell} |"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------- 主流程


def run_release(ref: str, rev: str, release: str, repeat: int, env: dict, keep: bool) -> dict:
    path = add_worktree(ref, rev)
    try:
        out = OUT_DIR / f"{safe_name(ref)}.json"
        cmd = [
            sys.executable, str(path / "scripts" / "langfuse_eval_one.py"),
            "--release", release, "--repeat", str(repeat), "--out", str(out),
        ]
        print(f"[compare] 运行 {release} …", flush=True)
        started = time.perf_counter()
        result = subprocess.run(
            cmd, cwd=str(path), env=env, text=True, encoding="utf-8", errors="replace",
            timeout=7200,
        )
        print(f"[compare] {release} 退出码 {result.returncode}，"
              f"{time.perf_counter() - started:.0f}s", flush=True)
        if not out.exists():
            raise SystemExit(f"{release} 没有产出结果文件，见上面的输出")
        return json.loads(out.read_text(encoding="utf-8"))
    finally:
        if not keep:
            remove_worktree(path)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Langfuse 合并前后指标对比")
    parser.add_argument("--base", default="main")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--proxy", default=os.environ.get("LANGFUSE_PROXY"))
    parser.add_argument("--dataset", default="bug-repair-eval")
    parser.add_argument("--skip-dataset", action="store_true")
    parser.add_argument("--skip-verify", action="store_true")
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--skip-run", action="store_true", help="用已有 JSON 重新出报告")
    args = parser.parse_args(argv)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    needed = ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL")
    # 本地读 .env；CI 里没有 .env，直接用 workflow 注入的环境变量
    credentials = {key: os.environ[key] for key in needed if os.environ.get(key)}
    credentials.update(load_env_file(ROOT / ".env"))
    missing = [key for key in needed if not credentials.get(key)]
    if missing:
        raise SystemExit(f"缺少凭据：{', '.join(missing)}（写入 .env 或设为环境变量）")
    host = credentials["LANGFUSE_BASE_URL"]

    env = build_env(credentials, args.proxy)
    ok, detail = check_auth(env, args.proxy)
    if not ok and not args.proxy:
        print(f"[compare] 直连失败（{detail}），尝试代理 http://127.0.0.1:12450", flush=True)
        args.proxy = "http://127.0.0.1:12450"
        env = build_env(credentials, args.proxy)
        ok, detail = check_auth(env, args.proxy)
    if not ok:
        raise SystemExit(f"Langfuse 不可用：{detail}")
    print(f"[compare] Langfuse 就绪：{host}", flush=True)

    client = make_client(env, args.proxy)
    base_rev = git("rev-parse", "--short", args.base)
    head_rev = git("rev-parse", "--short", args.head)
    base_release = f"{safe_name(args.base)}@{base_rev}"
    head_release = f"{safe_name(args.head)}@{head_rev}"

    if not args.skip_run:
        sys.path.insert(0, str(ROOT / "evaluation"))
        try:
            from scenarios import SCENARIOS  # 只用来建 dataset，不执行

            if not args.skip_dataset:
                ensure_dataset(client, SCENARIOS, args.dataset)
        except Exception as exc:  # noqa: BLE001
            print(f"[compare] 建 dataset 跳过：{exc}", flush=True)

    if args.skip_run:
        before = json.loads((OUT_DIR / f"{safe_name(args.base)}.json").read_text(encoding="utf-8"))
        after = json.loads((OUT_DIR / f"{safe_name(args.head)}.json").read_text(encoding="utf-8"))
    else:
        before = run_release(args.base, base_rev, base_release, args.repeat, env, args.keep)
        after = run_release(args.head, head_rev, head_release, args.repeat, env, args.keep)

    for record in before["records"] + after["records"]:
        try:
            record["trace_url"] = client.get_trace_url(trace_id=record["trace_id"])
        except Exception:
            record["trace_url"] = None

    verification = {"checked": 0, "missing": [], "unverified": []}
    if not args.skip_verify:
        verification = verify_traces(client, before["records"] + after["records"])
        print(
            f"[compare] trace 校验：检查 {verification['checked']} 条，"
            f"确实缺失 {len(verification['missing'])} 条，"
            f"无法确认 {len(verification['unverified'])} 条",
            flush=True,
        )

    summary_before = summarize(before["records"])
    summary_after = summarize(after["records"])
    meta = {
        "base_release": base_release,
        "head_release": head_release,
        "repeat": args.repeat,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "host": host,
        "records": before["records"] + after["records"],
        "verification": verification,
    }
    report = render(args.base, args.head, summary_before, summary_after, meta)
    md = OUT_DIR / "report.md"
    md.write_text(report + "\n", encoding="utf-8")
    (OUT_DIR / "report.json").write_text(
        json.dumps(
            {
                "meta": {k: v for k, v in meta.items() if k != "records"},
                "before": summary_before,
                "after": summary_after,
                "records": meta["records"],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    print()
    print(report)
    print(f"\n[compare] 已写入 {md}")

    if verification["missing"]:
        print(
            f"[compare] 有 {len(verification['missing'])} 条 trace 确实未落库，见 report.json",
            flush=True,
        )
        return 1
    if verification["unverified"]:
        print(
            f"[compare] 有 {len(verification['unverified'])} 条 trace 查询失败、无法确认是否落库："
            f"{verification['unverified'][:3]}",
            flush=True,
        )
        return 1
    if summary_after["failed"]:
        print(f"[compare] 合并后有 {summary_after['failed']} 条用例执行失败", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
