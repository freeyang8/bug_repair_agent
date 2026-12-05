"""SWE-bench_Lite 适配层：官方数据集 -> 仓库工作区 / predictions。

判分标准完全交给官方 `swebench.harness.run_evaluation`，这里只负责：
  - 读取官方 dataset 字段
  - 按 base_commit 准备仓库
  - 生成只包含 problem_statement 的 agent 输入
  - 从 agent 改过的仓库里提取 git diff
  - 解析官方 report.json
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Iterable, Sequence

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATASET_NAME = "SWE-bench/SWE-bench_Lite"
DEFAULT_MODEL_NAME = "deepseek-flash-agent"

# clone / checkout 一律固定 LF。本机全局 core.autocrlf=true 时，checkout 会把工作区
# 写成 CRLF，而 diff 按字节比较，会造成整文件 hunk；repo 级 config 也让 agent 自己
# 的 git diff 不再被换行符污染。
GIT_LF_ARGS = ("-c", "core.autocrlf=false", "-c", "core.eol=lf")

# 克隆重试：DNS/网络抖动时同一轮内的两次尝试会一起失败，分轮退避重试更稳
CLONE_ROUNDS = 3
CLONE_RETRY_DELAY_S = 2.0


def loadInstances(
    instanceIds: Sequence[str] | None = None,
    repo: str | None = None,
    limit: int | None = None,
) -> list[dict]:
    """读取官方 test split；只按 instance_id / repo / limit 过滤。"""
    from datasets import load_dataset

    dataset = load_dataset(DATASET_NAME, split="test")
    wanted = {str(item) for item in (instanceIds or [])}
    rows: list[dict] = []
    for row in dataset:
        if wanted and row["instance_id"] not in wanted:
            continue
        if repo and row["repo"] != repo:
            continue
        rows.append(dict(row))
        if limit is not None and len(rows) >= limit:
            break
    return rows


def safeId(instanceId: str) -> str:
    return str(instanceId).replace("/", "__").replace(":", "_")


def force_rmtree(path: str | Path) -> None:
    """删除目录；Windows 上 git pack 文件是只读的，普通 rmtree 会 PermissionError。"""
    import stat

    target = Path(path)
    if not target.exists():
        return

    def _onexc(func, current, exc):  # noqa: ANN001
        try:
            os.chmod(current, stat.S_IWRITE)
            func(current)
        except Exception:  # noqa: BLE001
            pass

    shutil.rmtree(target, onexc=_onexc)


def buildPrompt(instance: dict, repoRelative: str) -> str:
    """只给 issue 和仓库；绝不包含 patch / test_patch / FAIL_TO_PASS / PASS_TO_PASS。"""
    return f"""你是一个软件工程 agent。请修复下面这个 GitHub issue。

仓库路径：{repoRelative}

要求：
1. 先阅读仓库代码，定位问题，然后直接修改源码；
2. 只改必要的源码文件，不要修改 tests/ 下的测试文件；
3. 不要读取、创建或修改任何 benchmark 元数据（patch、test_patch、FAIL_TO_PASS、PASS_TO_PASS）；
4. 不要联网下载依赖，也不要执行长时间运行的命令；
5. 完成后用一句话说明改了哪些文件，不要输出完整 diff；
6. 运行 Python/测试统一使用 PATH 中的 `python` / `python -m pytest`，不要用 `py`、`python3`
   或其它绝对路径解释器（PATH 已指向带 pytest 的评测 venv）；
7. 临时文件放在 `eval_workspace/scratch/`，结束前用 `rm` 清理；不要用 Write 写占位内容
   模拟删除，也不要把临时测试文件留在仓库内。

Issue:
{instance['problem_statement']}
"""


def _run(cmd: list[str], *, env: dict | None = None, timeout: float = 600) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(part) for part in cmd],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def prepareRepo(instance: dict, dest: str | Path, proxy: str | None = None) -> Path:
    """clone 仓库并 checkout 到 base_commit；失败抛异常。"""
    target = Path(dest)
    if target.exists():
        force_rmtree(target)
    target.parent.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    if proxy:
        # 只给 HTTPS/HTTP 用代理；ALL_PROXY 会让部分 git/curl 组合走错协议
        env["HTTPS_PROXY"] = proxy
        env["HTTP_PROXY"] = proxy

    url = f"https://github.com/{instance['repo']}.git"
    attempts = [
        (["git", *GIT_LF_ARGS, "clone", "--quiet", "--filter=blob:none", url, str(target)], 180),
        (["git", *GIT_LF_ARGS, "clone", "--quiet", url, str(target)], 300),
    ]
    last_error = ""
    cloned = False
    for round_index in range(CLONE_ROUNDS):
        for attempt, timeout in attempts:
            if target.exists():
                force_rmtree(target)
            result = _run(attempt, env=env, timeout=timeout)
            if result.returncode == 0:
                cloned = True
                break
            last_error = (result.stderr or result.stdout or "").strip()[-800:]
        if cloned:
            break
        if round_index < CLONE_ROUNDS - 1:
            time.sleep(CLONE_RETRY_DELAY_S * (round_index + 1))
    if not cloned:
        raise RuntimeError(f"git clone 失败：{last_error}")

    # repo 级配置：agent 自己跑 git diff/status 时也不会看到换行符噪声
    for key, value in (("core.autocrlf", "false"), ("core.eol", "lf")):
        _run(["git", "-C", str(target), "config", key, value], env=env, timeout=60)

    checkout = _run(
        ["git", "-C", str(target), *GIT_LF_ARGS, "checkout", "--quiet", instance["base_commit"]],
        env=env,
        timeout=300,
    )
    if checkout.returncode != 0:
        raise RuntimeError(f"git checkout {instance['base_commit']} 失败：{checkout.stderr[-800:]}")

    head = _run(["git", "-C", str(target), "rev-parse", "HEAD"], env=env, timeout=60).stdout.strip()
    if not head.startswith(instance["base_commit"][:12]):
        raise RuntimeError(f"HEAD 不是 base_commit：{head} != {instance['base_commit']}")
    return target


def extractPatch(repo: str | Path, timeout: float = 120) -> str:
    """提取相对 base_commit 的 diff；未跟踪的新文件用 add -N 纳入。"""
    root = Path(repo)
    add = _run(["git", "-C", str(root), "add", "-N", "."], timeout=timeout)
    if add.returncode != 0:
        raise RuntimeError(f"git add -N 失败：{add.stderr[-800:]}")
    diff = _run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "core.autocrlf=false",
            "diff",
            "--binary",
        ],
        timeout=timeout,
    )
    if diff.returncode != 0:
        raise RuntimeError(f"git diff 失败：{diff.stderr[-800:]}")
    return diff.stdout


def writePredictions(path: str | Path, records: Iterable[dict]) -> Path:
    """写官方要求的 predictions.jsonl。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="\n") as handle:
        for record in records:
            handle.write(
                json.dumps(
                    {
                        "instance_id": record["instance_id"],
                        "model_name_or_path": record.get("model_name_or_path", DEFAULT_MODEL_NAME),
                        "model_patch": record.get("model_patch", ""),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
    return target


def summarizeReport(report: dict) -> dict:
    """把官方 report.json 的 tests_status 转成可写 score 的计数。"""
    tests = report.get("tests_status") or {}
    f2p = tests.get("FAIL_TO_PASS") or {}
    p2p = tests.get("PASS_TO_PASS") or {}
    f2p_success = list(f2p.get("success") or [])
    f2p_failure = list(f2p.get("failure") or [])
    p2p_success = list(p2p.get("success") or [])
    p2p_failure = list(p2p.get("failure") or [])
    return {
        "resolved": bool(report.get("resolved")),
        "f2p_passed": len(f2p_success),
        "f2p_total": len(f2p_success) + len(f2p_failure),
        "p2p_passed": len(p2p_success),
        "p2p_total": len(p2p_success) + len(p2p_failure),
        "f2p_failure": f2p_failure,
        "p2p_failure": p2p_failure,
    }


def loadReport(path: str | Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))
