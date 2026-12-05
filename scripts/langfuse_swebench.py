"""SWE-bench_Lite 端到端评测：生成补丁 -> 官方 Docker 判分 -> Langfuse。

判分完全使用官方 `swebench.harness.run_evaluation`，本脚本不实现另一套通过标准。

用法：
    # 1) agent 生成补丁（会 clone 仓库；GitHub 需要代理时传 --proxy）
    python scripts/langfuse_swebench.py generate \
        --instance-ids psf__requests-3362 --run-id swebench-smoke \
        --proxy http://127.0.0.1:12450

    # 2) 官方 harness 判分，并把 resolved/F2P/P2P 写回同一个 trace
    python scripts/langfuse_swebench.py grade --run-id swebench-smoke
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
import traceback
from contextlib import ExitStack
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "evaluation"))
sys.path.insert(0, str(ROOT / "scripts"))

try:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env", override=False)
except Exception:  # noqa: BLE001
    pass

# 与 Claude Code 的默认口径对齐：前台 2 分钟、上限 10 分钟；长测试自动转后台。
os.environ.setdefault("BUG_REPAIR_AGENT_SHELL_DEFAULT_TIMEOUT_MS", "120000")
os.environ.setdefault("BUG_REPAIR_AGENT_SHELL_MAX_TIMEOUT_MS", "600000")
os.environ.setdefault("BUG_REPAIR_AGENT_SHELL_AUTO_BACKGROUND_TIMEOUT_MS", "120000")

from swebench_adapter import (  # noqa: E402
    DEFAULT_MODEL_NAME,
    buildPrompt,
    extractPatch,
    force_rmtree,
    loadInstances,
    loadReport,
    prepareRepo,
    safeId,
    summarizeReport,
    writePredictions,
)
from langfuse_eval_one import _cost_of, _text_of, _usage_of  # noqa: E402


# ---------------------------------------------------------------- 轨迹 helper


def _reply_of(messages) -> str:
    for message in reversed(messages):
        if getattr(message, "type", None) == "ai" and not getattr(message, "tool_calls", None):
            text = _text_of(message.content)
            if text:
                return text
    return ""


def _tools_of(messages) -> list[dict]:
    calls: list[dict] = []
    for message in messages:
        for call in getattr(message, "tool_calls", None) or []:
            calls.append({"name": call.get("name"), "args": dict(call.get("args") or {})})
    return calls


def _tool_errors_of(messages) -> int:
    errors = 0
    for message in messages:
        if getattr(message, "type", None) != "tool":
            continue
        status = getattr(message, "status", None)
        text = _text_of(message.content)
        if status == "error" or text.lstrip().lower().startswith(("error", "permission")):
            errors += 1
    return errors


# 评测期间放行的命令白名单（真实会话里这些命令都走审批）。
# 每一行都要能解释：为什么评测需要它，以及它最多能做什么。
EVAL_ALLOW_RULES: tuple[tuple[str, str], ...] = (
    # 仓库内的 python 脚本 / 解释器（含 `./.venv/Scripts/python.exe` 这类带路径写法）
    ("Bash", "python*"),
    ("Bash", "*/python*"),
    # 直接调 pytest
    ("Bash", "pytest*"),
)


def _add_python_rule():
    """SWE-bench 里允许 agent 跑 python 与只读测试；真实会话里这类命令走审批。

    只加 allow 规则不够：`cd repo && python -m pytest tests/x.py` 的首段是 `cd`，
    规则匹配不到，而评测没有审批通道，ask 等于直接拒绝。
    所以同时打开 `test_runs_read_only`，让「只读测试」按只读放行。
    """
    try:
        import agent_loop
        from tool_runtime.permissions import PermissionRule

        rules = [PermissionRule("allow", tool, pattern) for tool, pattern in EVAL_ALLOW_RULES]
        for rule in rules:
            agent_loop.TOOL_RUNTIME.permissions.add_rule(rule)
        agent_loop.TOOL_RUNTIME.permissions.test_runs_read_only = True
        # 评测没有审批通道：只读探测命令与 eval_workspace 内的临时文件删除按放行处理。
        agent_loop.TOOL_RUNTIME.permissions.trusted_python = True
        agent_loop.TOOL_RUNTIME.permissions.delete_allow_root = str(ROOT / "eval_workspace")
        return rules
    except Exception as exc:  # noqa: BLE001
        print(f"[swebench] 放行 python 命令失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return None


def _remove_python_rule(rules) -> None:
    if not rules:
        return
    try:
        import agent_loop

        agent_loop.TOOL_RUNTIME.permissions.test_runs_read_only = False
        agent_loop.TOOL_RUNTIME.permissions.trusted_python = False
        agent_loop.TOOL_RUNTIME.permissions.delete_allow_root = None
        for rule in rules:
            try:
                agent_loop.TOOL_RUNTIME.permissions.rules.remove(rule)
            except ValueError:
                pass
    except Exception as exc:  # noqa: BLE001
        print(f"[swebench] 移除 python 放行规则失败：{type(exc).__name__}: {exc}", file=sys.stderr)

def _prependPythonPath(directory: str | None) -> str | None:
    """把解释器目录放到 PATH 最前面，返回旧 PATH 供还原。

    沙箱里的 `python` / `pytest` 都从 PATH 解析；不指定目录时行为完全不变。
    放行命令只解决了"能不能跑"，解释器里还得真的有 pytest —— 否则 agent 拿到的是
    `No module named pytest`，白跑一趟。
    """
    if not directory:
        return None
    target = Path(directory).expanduser()
    if not target.is_dir():
        print(f"[swebench] 解释器目录不存在，忽略：{target}", file=sys.stderr)
        return None
    old = os.environ.get("PATH", "")
    os.environ["PATH"] = str(target) + (os.pathsep + old if old else "")
    print(f"[swebench] PATH 前置解释器目录：{target}", flush=True)
    return old


def _restorePythonPath(old: str | None) -> None:
    if old is not None:
        os.environ["PATH"] = old

OUT_DIR = ROOT / ".metrics" / "swebench"
WORKSPACE_ROOT = ROOT / "eval_workspace" / "swebench"
IMAGE_MIRROR = "hub.rat.dev"


def _cleanup_workspaces(instances: list[dict]) -> None:
    """官方判分只依赖 predictions；仓库留着会被项目 pytest 误收集。"""
    for item in instances:
        force_rmtree(WORKSPACE_ROOT / safeId(item["instance_id"]))


# ---------------------------------------------------------------- agent


def _run_agent(prompt: str, session_id: str, handler, release: str, instance: dict, recursion_limit: int):
    import harness

    config = {
        "configurable": {"thread_id": session_id},
        "recursion_limit": recursion_limit,
        "callbacks": [handler] if handler is not None else [],
        "metadata": {
            "langfuse_session_id": session_id,
            "langfuse_tags": [
                release,
                "eval",
                "swebench-lite",
                f"repo:{instance['repo']}",
            ],
            "langfuse_trace_name": f"swebench:{instance['instance_id']}",
        },
    }
    result = harness.app.invoke({"messages": [("user", prompt)]}, config)
    return result["messages"]


def _touched_files(patch: str) -> tuple[list[str], list[str]]:
    files: list[str] = []
    for line in patch.splitlines():
        if line.startswith("+++ b/"):
            files.append(line[6:].strip())
    test_files = [
        path
        for path in files
        if path.startswith("tests/")
        or "/tests/" in path
        or path.rsplit("/", 1)[-1].startswith("test_")
    ]
    return files, sorted(set(test_files))


def _capture_partial_patch(record: dict, repo: Path, run_dir: Path) -> str:
    """agent 异常退出时保留工作区 diff；提取失败不影响本批其他实例。"""
    try:
        patch = extractPatch(repo)
    except Exception as exc:  # noqa: BLE001
        record["patch_error"] = f"{type(exc).__name__}: {exc}"[:300]
        return ""
    if not patch.strip():
        return ""
    patch_path = run_dir / f"{safeId(record['instance_id'])}.patch"
    patch_path.write_text(patch, encoding="utf-8")
    files, test_files = _touched_files(patch)
    record.update(
        {
            "patch": patch,
            "patch_path": str(patch_path),
            "files_touched": files,
            "test_files_touched": test_files,
        }
    )
    return patch


# ---------------------------------------------------------------- Langfuse


def _make_client(release: str | None, proxy: str | None):
    from langfuse import Langfuse

    if proxy:
        os.environ["HTTPS_PROXY"] = proxy
        os.environ["HTTP_PROXY"] = proxy
    client = Langfuse(release=release) if release else Langfuse()
    if not client.auth_check():
        raise SystemExit("Langfuse auth_check 失败：检查 key 与 LANGFUSE_BASE_URL")
    return client


def _put_score(client, trace_id: str, name: str, value: float) -> None:
    client.create_score(
        score_id=f"{trace_id}:{name}",
        trace_id=trace_id,
        name=name,
        value=float(value),
        data_type="NUMERIC",
    )


def _push_generation_scores(client, trace_id: str, record: dict) -> None:
    _put_score(client, trace_id, "patch_generated", 1.0 if record.get("patch") else 0.0)
    _put_score(client, trace_id, "patch_bytes", len(record.get("patch") or ""))
    _put_score(client, trace_id, "steps", record.get("steps", 0))
    _put_score(client, trace_id, "tool_calls", record.get("tool_calls", 0))
    _put_score(client, trace_id, "tool_errors", record.get("tool_errors", 0))
    _put_score(client, trace_id, "duration_ms", record.get("duration_ms", 0))
    _put_score(client, trace_id, "test_files_touched", len(record.get("test_files_touched") or []))
    if record.get("cost_cny") is not None:
        _put_score(client, trace_id, "cost_cny", record["cost_cny"])


def _push_grading_scores(
    client, trace_id: str, summary: dict, resolved: bool, partial: bool
) -> None:
    _put_score(client, trace_id, "case_passed", 1.0 if resolved else 0.0)
    _put_score(client, trace_id, "resolved_full", 1.0 if resolved else 0.0)
    _put_score(client, trace_id, "resolved_partial", 1.0 if partial else 0.0)
    _put_score(client, trace_id, "f2p_passed", summary["f2p_passed"])
    _put_score(client, trace_id, "f2p_total", summary["f2p_total"])
    _put_score(client, trace_id, "p2p_passed", summary["p2p_passed"])
    _put_score(client, trace_id, "p2p_total", summary["p2p_total"])


# ---------------------------------------------------------------- generate


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _generate(args) -> int:
    run_id = args.run_id or f"swebench-{time.strftime('%Y%m%d-%H%M%S')}"
    release = args.release or f"local-swebench-{run_id}"
    run_dir = OUT_DIR / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    # 给 agent 一个可写、可清理的临时目录（提示词会引导它把 scratch 放这里）
    (ROOT / "eval_workspace" / "scratch").mkdir(parents=True, exist_ok=True)

    existing_records: list[dict] = []
    trace_map_path = run_dir / "trace_map.json"
    if getattr(args, "resume", False) and trace_map_path.exists():
        try:
            existing_records = list(
                json.loads(trace_map_path.read_text(encoding="utf-8")).get("instances") or []
            )
        except Exception:  # noqa: BLE001
            existing_records = []

    # 显式给 instance ids 时不要被 --limit 默认值截断；--limit 只用于按 repo 批量选
    instances = loadInstances(
        args.instance_ids,
        args.repo,
        None if args.instance_ids else args.limit,
    )
    if not instances:
        print("没有匹配的 instance", file=sys.stderr)
        return 2

    client = None
    CallbackHandler = None
    TraceContext = None
    if not args.no_langfuse:
        from langfuse.langchain import CallbackHandler as _CallbackHandler
        from langfuse.types import TraceContext as _TraceContext

        missing = [
            key
            for key in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL")
            if not os.getenv(key)
        ]
        if missing:
            print("缺少 Langfuse 凭据：" + ", ".join(missing), file=sys.stderr)
            return 2
        # Langfuse 走直连；--proxy 只用于 git clone（本机 GitHub 需要代理）
        client = _make_client(release, None)
        CallbackHandler = _CallbackHandler
        TraceContext = _TraceContext

    try:
        import harness  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        print(f"加载 agent 失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    allow_rules = _add_python_rule()
    old_path = _prependPythonPath(getattr(args, "python_dir", None))
    records: list[dict] = existing_records
    try:
        for instance in instances:
            instance_id = instance["instance_id"]
            safe = safeId(instance_id)
            repo_rel = f"eval_workspace/swebench/{safe}/repo"
            repo_abs = ROOT / repo_rel
            session_id = f"{run_id}:{instance_id}:generate"
            trace_id = (
                client.create_trace_id(seed=f"{release}|{instance_id}|generate")
                if client is not None
                else f"local|{instance_id}|generate"
            )
            handler = None
            trace_context = None
            if client is not None:
                trace_context = TraceContext(trace_id=trace_id)
                handler = CallbackHandler(trace_context=trace_context)

            record = {
                "instance_id": instance_id,
                "repo": instance["repo"],
                "base_commit": instance["base_commit"],
                "image": instance.get("image"),
                "trace_id": trace_id,
                "session_id": session_id,
                "repo_path": str(repo_abs),
                "patch": "",
                "patch_path": "",
                "files_touched": [],
                "test_files_touched": [],
                "ok": False,
            }
            started = time.perf_counter()
            print(f"[swebench] {instance_id} clone …", flush=True)
            try:
                prepareRepo(instance, repo_abs, proxy=args.proxy)
                prompt = buildPrompt(instance, repo_rel)
                print(f"[swebench] {instance_id} agent …", flush=True)

                with ExitStack() as stack:
                    if client is not None:
                        stack.enter_context(
                            client.start_as_current_observation(
                                name=f"swebench:{instance_id}",
                                as_type="agent",
                                trace_context=trace_context,
                                input=instance["problem_statement"],
                                metadata={
                                    "instance_id": instance_id,
                                    "repo": instance["repo"],
                                    "base_commit": instance["base_commit"],
                                    "run_id": run_id,
                                    "release": release,
                                },
                                version=release,
                            )
                        )
                    messages = _run_agent(
                        prompt,
                        session_id,
                        handler,
                        release,
                        instance,
                        args.recursion_limit,
                    )
                    reply = _reply_of(messages)
                    tools_called = _tools_of(messages)
                    tool_errors = _tool_errors_of(messages)
                    if client is not None:
                        try:
                            client.update_current_span(
                                output=(reply or "(empty reply)")[:4000]
                            )
                        except Exception as exc:  # noqa: BLE001
                            record["span_error"] = str(exc)[:200]

                patch = extractPatch(repo_abs)
                patch_path = run_dir / f"{safe}.patch"
                patch_path.write_text(patch, encoding="utf-8")
                files, test_files = _touched_files(patch)
                usage = _usage_of(messages)
                cost, tier = _cost_of(usage)
                record.update(
                    {
                        "ok": True,
                        "reply": reply[:2000],
                        "patch": patch,
                        "patch_path": str(patch_path),
                        "files_touched": files,
                        "test_files_touched": test_files,
                        "tool_calls": len(tools_called),
                        "tool_errors": tool_errors,
                        "steps": len([m for m in messages if getattr(m, "type", None) == "ai"]),
                        "usage": usage,
                        "cost_cny": cost,
                        "tier": tier,
                    }
                )
            except Exception as exc:  # noqa: BLE001
                record.update(
                    {
                        "ok": False,
                        "error": f"{type(exc).__name__}: {exc}"[:500],
                        "traceback": traceback.format_exc()[-1500:],
                    }
                )
                if repo_abs.exists():
                    patch = _capture_partial_patch(record, repo_abs, run_dir)
                    if patch.strip():
                        record["patch_from_failure"] = True
            finally:
                record["duration_ms"] = int((time.perf_counter() - started) * 1000)
                if client is not None:
                    try:
                        _push_generation_scores(client, trace_id, record)
                        record["trace_url"] = client.get_trace_url(trace_id=trace_id)
                    except Exception as exc:  # noqa: BLE001
                        record["score_error"] = str(exc)[:200]
                records[:] = [
                    item for item in records if item.get("instance_id") != instance_id
                ]
                records.append(record)

            # 增量落盘：中途失败也保留已有 prediction
            writePredictions(
                run_dir / "predictions.jsonl",
                [
                    {
                        "instance_id": item["instance_id"],
                        "model_name_or_path": DEFAULT_MODEL_NAME,
                        "model_patch": item.get("patch") or "",
                    }
                    for item in records
                ],
            )
            _write_json(
                run_dir / "trace_map.json",
                {"run_id": run_id, "release": release, "instances": records},
            )
            print(
                f"[swebench] {instance_id} -> ok={record['ok']} "
                f"patch={len(record.get('patch') or '')}B "
                f"test_files={record.get('test_files_touched')} "
                f"{record['duration_ms']}ms",
                flush=True,
            )
    finally:
        _remove_python_rule(allow_rules)
        _restorePythonPath(old_path)
        if client is not None:
            try:
                client.flush()
            except Exception as exc:  # noqa: BLE001
                print(f"[swebench] flush 失败：{exc}", file=sys.stderr)

    _write_json(run_dir / "generation.json", {"run_id": run_id, "release": release, "records": records})
    print(f"\n[swebench] predictions: {run_dir / 'predictions.jsonl'}")
    print(f"[swebench] trace map:   {run_dir / 'trace_map.json'}")
    if not args.keep_workspace:
        _cleanup_workspaces(instances)
    return 0 if any(record.get("ok") for record in records) else 1


# ---------------------------------------------------------------- grade


def _docker_image_exists(image: str) -> bool:
    result = subprocess.run(
        ["docker", "image", "inspect", image],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return result.returncode == 0


def _ensure_images(instances: list[dict], mirror: str) -> None:
    for instance in instances:
        image = instance.get("image")
        if not image:
            continue
        if _docker_image_exists(image):
            print(f"[swebench] image 已存在：{image}", flush=True)
            continue
        source = f"{mirror}/{image}"
        print(f"[swebench] 拉取镜像：{source}", flush=True)
        pull = subprocess.run(
            ["docker", "pull", source],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if pull.returncode != 0:
            print(f"[swebench] 镜像拉取失败，继续让官方 harness 尝试：{(pull.stderr or '')[-500:]}", flush=True)
            continue
        subprocess.run(["docker", "tag", source, image], check=True)
        print(f"[swebench] 已标记为：{image}", flush=True)


def _find_report(run_dir: Path, run_id: str, instance_id: str) -> dict | None:
    bases = [
        run_dir / "logs" / "run_evaluation" / run_id,
        run_dir / "logs" / "evaluation" / run_id,
    ]
    for base in bases:
        if not base.exists():
            continue
        for path in base.rglob("report.json"):
            try:
                data = loadReport(path)
            except Exception:  # noqa: BLE001
                continue
            # 官方 5.x 的 report.json 是 {instance_id: {...}} 结构
            if isinstance(data, dict) and instance_id in data:
                return data[instance_id]
            if data.get("instance_id") == instance_id or path.parent.name == instance_id:
                return data
    return None


def _grade(args) -> int:
    run_dir = OUT_DIR / args.run_id
    trace_map_path = run_dir / "trace_map.json"
    predictions_path = Path(args.predictions) if args.predictions else run_dir / "predictions.jsonl"
    if not trace_map_path.exists():
        print(f"找不到 trace_map：{trace_map_path}", file=sys.stderr)
        return 2
    if not predictions_path.exists():
        print(f"找不到 predictions：{predictions_path}", file=sys.stderr)
        return 2

    trace_map = json.loads(trace_map_path.read_text(encoding="utf-8"))
    instances = trace_map.get("instances") or []
    instance_ids = [item["instance_id"] for item in instances]
    release = trace_map.get("release") or args.release
    run_id = trace_map.get("run_id") or args.run_id

    swebench_python = ROOT / ".venv-swebench" / "Scripts" / "python.exe"
    if not swebench_python.exists():
        print(f"缺少官方 harness venv：{swebench_python}", file=sys.stderr)
        return 2

    if not args.reuse_reports:
        if not args.skip_mirror:
            _ensure_images(instances, args.image_mirror)

        cmd = [
            str(swebench_python),
            "-m",
            "swebench.harness.run_evaluation",
            "--dataset_name",
            "SWE-bench/SWE-bench_Lite",
            "--split",
            "test",
            "--predictions_path",
            str(predictions_path.resolve()),
            "--instance_ids",
            *instance_ids,
            "--max_workers",
            str(args.max_workers),
            "--run_id",
            run_id,
            "--timeout",
            str(args.timeout),
        ]
        print("[swebench] 官方判分：" + " ".join(cmd), flush=True)
        harness_env = os.environ.copy()
        # Windows 默认按 GBK 读文件；官方 harness 读 UTF-8 的 predictions 会解码失败
        harness_env["PYTHONUTF8"] = "1"
        site_dir = ROOT / "evaluation" / "swebench_site"
        harness_env["PYTHONPATH"] = str(site_dir) + (
            os.pathsep + harness_env["PYTHONPATH"] if harness_env.get("PYTHONPATH") else ""
        )
        log_path = run_dir / "harness.log"
        with log_path.open("w", encoding="utf-8", newline="\n") as log:
            result = subprocess.run(
                cmd,
                cwd=str(run_dir),
                env=harness_env,
                stdout=log,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=args.harness_timeout,
            )
        tail = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]
        print("\n".join(tail), flush=True)
        if result.returncode != 0:
            print(f"[swebench] harness 退出码 {result.returncode}，日志：{log_path}", file=sys.stderr)
    else:
        print("[swebench] reuse-reports：跳过镜像检查与官方 harness", flush=True)

    client = None
    if not args.no_langfuse:
        from langfuse.langchain import CallbackHandler  # noqa: F401  (不实际使用，保持依赖检查)
        client = _make_client(release, args.proxy)

    graded: list[dict] = []
    for item in instances:
        instance_id = item["instance_id"]
        report = _find_report(run_dir, run_id, instance_id)
        if report is None:
            # 官方 harness 对空 patch 不生成 report，但会把它计入 empty patches。
            # 这里按官方语义记为 empty_patch + unresolved，而不是 harness 错误。
            if not (item.get("patch") or "").strip():
                summary = {
                    "resolved": False,
                    "f2p_passed": 0,
                    "f2p_total": 0,
                    "p2p_passed": 0,
                    "p2p_total": 0,
                    "f2p_failure": [],
                    "p2p_failure": [],
                }
                record = {**item, **summary, "resolved_partial": False, "empty_patch": True}
                graded.append(record)
                if client is not None:
                    try:
                        _push_grading_scores(client, item["trace_id"], summary, False, False)
                    except Exception as exc:  # noqa: BLE001
                        record["score_error"] = str(exc)[:300]
                continue
            graded.append(
                {
                    **item,
                    "grading_error": "官方 harness 没有生成 report.json",
                }
            )
            continue
        summary = summarizeReport(report)
        resolved = summary["resolved"]
        partial = (
            not resolved
            and summary["f2p_passed"] > 0
            and summary["f2p_passed"] < summary["f2p_total"]
            and summary["p2p_passed"] == summary["p2p_total"]
        )
        record = {**item, **summary, "resolved_partial": partial}
        graded.append(record)

        if client is not None:
            try:
                _push_grading_scores(client, item["trace_id"], summary, resolved, partial)
            except Exception as exc:  # noqa: BLE001
                record["score_error"] = str(exc)[:300]

    if client is not None:
        try:
            client.flush()
        except Exception as exc:  # noqa: BLE001
            print(f"[swebench] flush 失败：{exc}", file=sys.stderr)

    _write_json(run_dir / "grading.json", {"run_id": run_id, "release": release, "records": graded})
    _write_markdown(run_dir / "report.md", run_id, release, graded)
    print(f"\n[swebench] 判分结果：{run_dir / 'grading.json'}")
    print(f"[swebench] 报告：    {run_dir / 'report.md'}")
    if not args.keep_workspace:
        _cleanup_workspaces(instances)
    return 0 if all("grading_error" not in item for item in graded) else 1


def _write_markdown(path: Path, run_id: str, release: str, records: list[dict]) -> None:
    resolved = sum(1 for item in records if item.get("resolved"))
    empty = sum(1 for item in records if item.get("empty_patch"))
    unresolved = sum(
        1
        for item in records
        if not item.get("resolved")
        and not item.get("empty_patch")
        and "grading_error" not in item
    )
    errors = sum(1 for item in records if item.get("grading_error"))
    lines = [
        f"# SWE-bench_Lite：{run_id}",
        "",
        f"- release：`{release}`",
        f"- 用例：{len(records)}",
        f"- resolved：{resolved}/{len(records)}",
        f"- unresolved：{unresolved}",
        f"- empty patch：{empty}",
        f"- grading error：{errors}",
        "",
        "| instance | repo | resolved | F2P | P2P | patch(B) | trace |",
        "|---|---|---:|---:|---:|---:|---|",
    ]
    for item in records:
        link = item.get("trace_url") or ""
        cell = f"[打开]({link})" if link else "—"
        result = "EMPTY" if item.get("empty_patch") else ("YES" if item.get("resolved") else "NO")
        lines.append(
            f"| {item['instance_id']} | {item.get('repo', '')} | "
            f"{result} | "
            f"{item.get('f2p_passed', 0)}/{item.get('f2p_total', 0)} | "
            f"{item.get('p2p_passed', 0)}/{item.get('p2p_total', 0)} | "
            f"{len(item.get('patch') or '')} | {cell} |"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- CLI


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="SWE-bench_Lite + Langfuse")
    sub = parser.add_subparsers(dest="command", required=True)

    gen = sub.add_parser("generate", help="agent 生成补丁")
    gen.add_argument("--instance-ids", nargs="+", default=[])
    gen.add_argument("--repo", default=None)
    gen.add_argument("--limit", type=int, default=1)
    gen.add_argument("--run-id", default=None)
    gen.add_argument("--release", default=None)
    gen.add_argument("--proxy", default=os.environ.get("LANGFUSE_PROXY") or os.environ.get("HTTPS_PROXY"))
    gen.add_argument("--recursion-limit", type=int, default=80)
    gen.add_argument(
        "--python-dir",
        default=os.environ.get("BUG_REPAIR_AGENT_EVAL_PYTHON_DIR"),
        help="把该目录放到 PATH 最前，让沙箱里的 python/pytest 指向带 pytest 的解释器",
    )
    gen.add_argument("--no-langfuse", action="store_true")
    gen.add_argument("--keep-workspace", action="store_true")
    gen.add_argument("--resume", action="store_true", help="保留已有 trace_map，只补跑指定 instance")

    grade = sub.add_parser("grade", help="官方 harness 判分")
    grade.add_argument("--run-id", required=True)
    grade.add_argument("--release", default=None)
    grade.add_argument("--predictions", default=None)
    grade.add_argument("--proxy", default=os.environ.get("LANGFUSE_PROXY"))
    grade.add_argument("--no-langfuse", action="store_true")
    grade.add_argument("--max-workers", type=int, default=1)
    grade.add_argument("--timeout", type=int, default=1800)
    grade.add_argument("--harness-timeout", type=int, default=3600)
    grade.add_argument("--image-mirror", default=IMAGE_MIRROR)
    grade.add_argument("--skip-mirror", action="store_true")
    grade.add_argument("--keep-workspace", action="store_true")
    grade.add_argument("--reuse-reports", action="store_true", help="跳过 harness，复用已有 report.json")

    args = parser.parse_args(argv)
    if args.command == "generate":
        return _generate(args)
    if args.command == "grade":
        return _grade(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
