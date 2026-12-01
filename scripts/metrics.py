"""合并前后指标对比：把两个 git ref 并排检出到 worktree，各跑一遍同一套度量。

只读当前仓库，不切分支、不动工作区：
  - 每个 ref 检出到 `.metrics/worktrees/<ref>`（git worktree add --detach）
  - 静态指标直接读文件（AST），不做任何导入
  - 测试指标在该 worktree 里跑 pytest（用当前 venv 的解释器）
  - 运行时指标（路由数、工具数、导入耗时）在子进程里探测
  - 退出时只清理自己创建的 worktree

用法：
    python scripts/metrics.py                       # main vs 当前 HEAD
    python scripts/metrics.py --base main --head HEAD
    python scripts/metrics.py --skip-tests          # 只看静态指标
    python scripts/metrics.py --keep                # 保留 worktree 供人工排查

产物：`.metrics/report.md`、`.metrics/report.json`（都在 .gitignore 里）
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
METRICS_DIR = ROOT / ".metrics"
WORKTREES = METRICS_DIR / "worktrees"

SKIP_DIRS = {
    ".git", ".venv", "__pycache__", ".pytest_cache", ".metrics", ".deepeval",
    "node_modules", "sessions", "eval_workspace", ".screenshots",
}
SOURCE_DIRS = ("workspace", "tool_runtime", "agent_logging", "token_management", "compaction", "evaluation")


# ---------------------------------------------------------------- 小工具


def run(cmd, *, cwd, env=None, timeout=1800):
    return subprocess.run(
        cmd, cwd=str(cwd), capture_output=True, text=True, encoding="utf-8",
        errors="replace", env=env or os.environ.copy(), timeout=timeout,
    )


def clean_env(home: Path) -> dict:
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env["BUG_REPAIR_AGENT_HOME"] = str(home)
    env.setdefault("DEEPSEEK_API_KEY", "metrics-dummy-key")
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def python_exe() -> str:
    return sys.executable


def iter_py(root: Path):
    for path in root.rglob("*.py"):
        rel = path.relative_to(root)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        yield path


def iter_docs(root: Path):
    for path in root.rglob("*.md"):
        rel = path.relative_to(root)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        yield path


def code_lines(text: str) -> int:
    """非空且非纯注释的行数（粗略但稳定）。"""
    total = 0
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        total += 1
    return total


# ---------------------------------------------------------------- 静态指标


@dataclass
class FileStats:
    path: str
    lines: int
    code: int
    classes: int
    functions: int
    max_function_lines: int


def parse_file(path: Path) -> FileStats:
    text = path.read_text(encoding="utf-8", errors="replace")
    stats = FileStats(str(path), len(text.splitlines()), code_lines(text), 0, 0, 0)
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return stats
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            stats.classes += 1
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            stats.functions += 1
            end = getattr(node, "end_lineno", node.lineno)
            span = max(0, end - node.lineno + 1)
            stats.max_function_lines = max(stats.max_function_lines, span)
    return stats


def static_metrics(root: Path) -> dict:
    files = [parse_file(path) for path in iter_py(root)]
    files.sort(key=lambda item: -item.lines)

    def under(prefix: str) -> list[FileStats]:
        return [item for item in files if Path(item.path).relative_to(root).parts[:1] == (prefix,)]

    def sum_code(items) -> int:
        return sum(item.code for item in items)

    modules = {
        path.name
        for path in root.iterdir()
        if path.is_dir() and (path / "__init__.py").exists() and path.name not in SKIP_DIRS
    }
    docs = list(iter_docs(root))
    requirements = [path for path in root.glob("requirements*.txt")]
    dependency_lines = 0
    for path in requirements:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith(("#", "-r")):
                dependency_lines += 1

    todo = 0
    for path in list(iter_py(root)) + docs:
        text = path.read_text(encoding="utf-8", errors="replace")
        todo += len(re.findall(r"\b(TODO|FIXME|HACK|XXX)\b", text))

    exported = 0
    for path in iter_py(root):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "__all__":
                        if isinstance(node.value, (ast.List, ast.Tuple)):
                            exported += len(node.value.elts)

    return {
        "python_files": len(files),
        "python_lines": sum(item.lines for item in files),
        "python_code_lines": sum(item.code for item in files),
        "classes": sum(item.classes for item in files),
        "functions": sum(item.functions for item in files),
        "avg_function_lines": round(
            sum(item.code for item in files) / max(1, sum(item.functions for item in files)), 1
        ),
        "max_function_lines": max((item.max_function_lines for item in files), default=0),
        "largest_file": files[0].path.replace(str(root) + os.sep, "") if files else "-",
        "largest_file_lines": files[0].lines if files else 0,
        "packages": len(modules),
        "doc_lines": sum(len(p.read_text(encoding="utf-8", errors="replace").splitlines()) for p in docs),
        "doc_files": len(docs),
        "dependencies": dependency_lines,
        "todo_markers": todo,
        "exported_names": exported,
        "workspace_code_lines": sum_code(under("workspace")),
        "workspace_modules": len(under("workspace")),
        "tool_runtime_code_lines": sum_code(under("tool_runtime")),
        "test_code_lines": sum(item.code for item in files if "tests" in Path(item.path).relative_to(root).parts),
        "source_code_lines": sum(
            item.code for item in files
            if Path(item.path).relative_to(root).parts[0] in SOURCE_DIRS
        ),
    }


# ---------------------------------------------------------------- 测试指标

PYTEST_SUMMARY = re.compile(r"(\d+) (passed|failed|skipped|errors?|xfailed|xpassed)")
DURATION = re.compile(r"in ([\d.]+)s")
COV_ROW = re.compile(r"^(\S+\.py)\s+(\d+)\s+(\d+)\s+(\d+)%")


def parse_coverage(output: str) -> dict | None:
    """把 coverage 的 term 表按顶层包聚合成百分比。"""
    packages: dict[str, list[int]] = {}
    total = None
    for line in (output or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("TOTAL"):
            parts = stripped.split()
            if parts and parts[-1].endswith("%"):
                total = parts[-1]
            continue
        match = COV_ROW.match(stripped)
        if not match:
            continue
        name, stmts, miss = match.group(1), int(match.group(2)), int(match.group(3))
        top = re.split(r"[\\/]", name)[0]
        if top.endswith(".py"):
            top = "(root)"
        bucket = packages.setdefault(top, [0, 0])
        bucket[0] += stmts
        bucket[1] += miss
    if total is None and not packages:
        return None
    percentages = {
        name: round(100 * (1 - miss / stmts), 1) if stmts else 0.0
        for name, (stmts, miss) in packages.items()
    }
    return {
        "total": float(total.rstrip("%")) if total else None,
        "packages": percentages,
    }


def test_metrics(root: Path, home: Path, with_coverage: bool) -> dict:
    # pytest 的 --basetemp 只建最后一级目录，父目录必须先存在
    home.mkdir(parents=True, exist_ok=True)
    env = clean_env(home)
    base = [python_exe(), "-m", "pytest", "-q", "-p", "no:cacheprovider",
            f"--basetemp={home / 'pytest'}"]

    collected = run(base + ["--collect-only"], cwd=root, env=env, timeout=600)
    cases = len([line for line in (collected.stdout or "").splitlines() if "::" in line])

    cmd = list(base)
    if with_coverage:
        packages = [
            name for name in ("workspace", "tool_runtime", "agent_logging", "token_management", "compaction")
            if (root / name).is_dir()
        ]
        if packages:
            cmd += [f"--cov={name}" for name in packages]
            cmd += ["--cov-report=term"]
    started = time.perf_counter()
    result = run(cmd, cwd=root, env=env, timeout=1800)
    elapsed = time.perf_counter() - started
    output = (result.stdout or "") + (result.stderr or "")

    counts = {"passed": 0, "failed": 0, "skipped": 0, "error": 0}
    for number, kind in PYTEST_SUMMARY.findall(output):
        key = "error" if kind.startswith("error") else kind
        if key in counts:
            counts[key] = max(counts[key], int(number))
    match = DURATION.search(output)
    total_line = ""
    for line in output.splitlines():
        if re.search(r"\d+ (passed|failed|error)", line):
            total_line = line.strip()
    if not total_line:
        tail = [line.strip() for line in output.splitlines() if line.strip()][-3:]
        total_line = " | ".join(tail)

    coverage = parse_coverage(output) if with_coverage else None
    return {
        "cases": int(cases or 0),
        "passed": counts["passed"],
        "failed": counts["failed"],
        "skipped": counts["skipped"],
        "exit_code": result.returncode,
        "duration_s": round(float(match.group(1)) if match else elapsed, 2),
        "summary": total_line,
        "coverage": coverage,
    }


# ---------------------------------------------------------------- 运行时指标

PROBE = r"""
import json, time
t0 = time.perf_counter()
import server
import_ms = (time.perf_counter() - t0) * 1000

data = {"import_ms": round(import_ms, 1)}
routes = sorted({r.path for r in server.api.routes if getattr(r, "path", "").startswith("/")})
data["routes"] = len(routes)
data["workspace_routes"] = len([p for p in routes if p.startswith("/workspace")])

from tool_runtime import build_default_runtime
runtime = build_default_runtime(cwd=".")
data["tools"] = len(runtime.registry.all())

try:
    from tool_runtime.types import PERMISSION_MODES as MODES
except ImportError:
    from tool_runtime import PERMISSION_MODES as MODES
data["permission_modes"] = len(MODES)

try:
    from workspace.boundary import DEFAULT_SENSITIVE_PATTERNS as PATTERNS
except Exception:
    from tool_runtime.permissions import DEFAULT_SENSITIVE_PATTERNS as PATTERNS
data["sensitive_patterns"] = len(PATTERNS)

try:
    import workspace
    data["workspace_api"] = len([n for n in workspace.__all__ if n[0].isupper() or n.islower()])
except Exception:
    data["workspace_api"] = 0
print("PROBE" + json.dumps(data))
"""


def probe_metrics(root: Path, home: Path) -> dict:
    result = run([python_exe(), "-c", PROBE], cwd=root, env=clean_env(home), timeout=300)
    for line in (result.stdout or "").splitlines():
        if line.startswith("PROBE"):
            return json.loads(line[5:])
    return {"error": (result.stderr or "").strip().splitlines()[-1:] or ["probe failed"]}


# ---------------------------------------------------------------- worktree


def safe_name(ref: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "-", ref)


def add_worktree(ref: str, rev: str) -> Path:
    WORKTREES.mkdir(parents=True, exist_ok=True)
    path = WORKTREES / safe_name(ref)
    if path.exists():
        remove_worktree(path)
    result = run(["git", "worktree", "add", "--detach", str(path), rev], cwd=ROOT)
    if result.returncode != 0:
        raise SystemExit(f"git worktree add 失败（{ref}）：{result.stderr.strip()}")
    return path


def remove_worktree(path: Path) -> None:
    """只删自己建在 .metrics/worktrees 下的目录。"""
    path = path.resolve()
    if WORKTREES.resolve() not in path.parents:
        return
    run(["git", "worktree", "remove", "--force", str(path)], cwd=ROOT)
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
    run(["git", "worktree", "prune"], cwd=ROOT)


# ---------------------------------------------------------------- 报告


@dataclass
class Section:
    title: str
    rows: list = field(default_factory=list)

    def add(self, label: str, before, after, *, percent=True, inverse=False, note: str = ""):
        self.rows.append(
            {"label": label, "before": before, "after": after,
             "percent": percent, "inverse": inverse, "note": note}
        )


def delta_text(row: dict) -> str:
    before, after = row["before"], row["after"]
    if before is None or after is None:
        return "—"
    if isinstance(before, str) or isinstance(after, str):
        return "变化" if before != after else "不变"
    if isinstance(before, float) or isinstance(after, float):
        diff = round(float(after) - float(before), 2)
        if diff == 0:
            return "0"
        if row["percent"] and before:
            return f"{diff:+.2f} ({diff / float(before) * 100:+.0f}%)"
        return f"{diff:+.2f}"
    diff = after - before
    if diff == 0:
        return "0"
    if row["percent"] and before:
        pct = diff / before * 100
        return f"{diff:+,} ({pct:+.0f}%)"
    return f"{diff:+,}"


def render(sections: list[Section], base: str, head: str, meta: dict) -> str:
    lines = [
        f"# 指标对比：{base} → {head}",
        "",
        f"- 基准：`{base}` @ `{meta['base_rev']}`",
        f"- 对比：`{head}` @ `{meta['head_rev']}`",
        f"- 生成时间：{meta['generated_at']}",
        "",
    ]
    for section in sections:
        lines += [f"## {section.title}", "", "| 指标 | 合并前 | 合并后 | 变化 |", "|---|---:|---:|---:|"]
        for row in section.rows:
            note = f" {row['note']}" if row["note"] else ""
            lines.append(
                f"| {row['label']}{note} | {fmt(row['before'])} | {fmt(row['after'])} | {delta_text(row)} |"
            )
        lines.append("")
    return "\n".join(lines)


def fmt(value) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        return f"{value:,.2f}"
    return str(value)


def diff_metrics(base_rev: str, head_rev: str) -> dict:
    result = run(["git", "diff", "--shortstat", f"{base_rev}...{head_rev}"], cwd=ROOT)
    stats = {"files_changed": 0, "insertions": 0, "deletions": 0, "raw": result.stdout.strip()}
    for number, word in re.findall(r"(\d+) (files?|insertions?|deletions?)", result.stdout or ""):
        key = {"file": "files_changed", "files": "files_changed",
               "insertion": "insertions", "insertions": "insertions",
               "deletion": "deletions", "deletions": "deletions"}[word]
        stats[key] = int(number)
    commits = run(["git", "rev-list", "--count", f"{base_rev}..{head_rev}"], cwd=ROOT)
    stats["commits"] = int((commits.stdout or "0").strip() or 0)
    return stats


# ---------------------------------------------------------------- 主流程


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="合并前后项目指标对比（worktree 并排检出）")
    parser.add_argument("--base", default="main", help="合并前 ref（默认 main）")
    parser.add_argument("--head", default="HEAD", help="合并后 ref（默认 HEAD）")
    parser.add_argument("--skip-tests", action="store_true", help="跳过 pytest（只跑静态与探测）")
    parser.add_argument("--skip-probe", action="store_true", help="跳过运行时探测（不导入 server）")
    parser.add_argument("--keep", action="store_true", help="保留 worktree")
    parser.add_argument("--out-dir", default=str(METRICS_DIR))
    args = parser.parse_args(argv)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    home = out_dir / "home"

    def rev(ref: str) -> str:
        got = run(["git", "rev-parse", "--short", ref], cwd=ROOT)
        if got.returncode != 0:
            raise SystemExit(f"找不到 ref：{ref}")
        return got.stdout.strip()

    base_rev, head_rev = rev(args.base), rev(args.head)
    with_coverage = run([python_exe(), "-c", "import pytest_cov"], cwd=ROOT).returncode == 0

    measurements = {}
    worktrees = []
    try:
        for label, ref in ((args.base, args.base), (args.head, args.head)):
            path = add_worktree(ref, rev(ref))
            worktrees.append(path)
            print(f"[metrics] {ref}: {path}", flush=True)
            data = {"static": static_metrics(path)}
            if not args.skip_tests:
                print(f"[metrics] {ref}: 跑测试…", flush=True)
                data["tests"] = test_metrics(path, home / safe_name(ref), with_coverage)
            if not args.skip_probe:
                data["probe"] = probe_metrics(path, home / safe_name(ref))
            measurements[ref] = data
    finally:
        if not args.keep:
            for path in worktrees:
                remove_worktree(path)

    before, after = measurements[args.base], measurements[args.head]
    change = diff_metrics(base_rev, head_rev)

    sections: list[Section] = []

    scale = Section("规模与变更")
    scale.add("提交数（base..head）", 0, change["commits"], percent=False)
    scale.add("变更文件数", 0, change["files_changed"], percent=False)
    scale.add("新增行", 0, change["insertions"], percent=False)
    scale.add("删除行", 0, change["deletions"], percent=False)
    scale.add("Python 文件数", before["static"]["python_files"], after["static"]["python_files"])
    scale.add("Python 代码行", before["static"]["python_code_lines"], after["static"]["python_code_lines"])
    scale.add("包（含 __init__ 的目录）", before["static"]["packages"], after["static"]["packages"], percent=False)
    sections.append(scale)

    structure = Section("结构复杂度")
    for key, label in (
        ("classes", "类数量"),
        ("functions", "函数/方法数量"),
        ("avg_function_lines", "平均函数体行数"),
        ("max_function_lines", "最长函数（行）", ),
        ("largest_file_lines", "最大文件（行）"),
        ("exported_names", "__all__ 导出名"),
    ):
        structure.add(label, before["static"][key], after["static"][key])
    structure.add("最大文件", before["static"]["largest_file"], after["static"]["largest_file"], percent=False)
    sections.append(structure)

    if "tests" in before and "tests" in after:
        def cov(data: dict, package: str | None = None):
            payload = data["tests"].get("coverage")
            if not payload:
                return None
            if package is None:
                return payload.get("total")
            return (payload.get("packages") or {}).get(package)

        tests = Section("测试")
        tests.add("用例数", before["tests"]["cases"], after["tests"]["cases"])
        tests.add("通过", before["tests"]["passed"], after["tests"]["passed"])
        tests.add("跳过", before["tests"]["skipped"], after["tests"]["skipped"])
        tests.add("失败", before["tests"]["failed"], after["tests"]["failed"], inverse=True)
        tests.add("套件耗时（秒）", before["tests"]["duration_s"], after["tests"]["duration_s"], inverse=True)
        tests.add("行覆盖率 全部（%）", cov(before), cov(after), note="需 pytest-cov")
        tests.add("行覆盖率 tool_runtime（%）", cov(before, "tool_runtime"), cov(after, "tool_runtime"))
        tests.add("行覆盖率 workspace（%）", cov(before, "workspace"), cov(after, "workspace"))
        sections.append(tests)

    if "probe" in before and "probe" in after:
        runtime = Section("接口与运行时")
        runtime.add("HTTP 路由数", before["probe"].get("routes"), after["probe"].get("routes"), percent=False)
        runtime.add("/workspace 路由", before["probe"].get("workspace_routes"), after["probe"].get("workspace_routes"), percent=False)
        runtime.add("注册工具数", before["probe"].get("tools"), after["probe"].get("tools"), percent=False)
        runtime.add("权限模式数", before["probe"].get("permission_modes"), after["probe"].get("permission_modes"), percent=False)
        runtime.add("敏感路径模式数", before["probe"].get("sensitive_patterns"), after["probe"].get("sensitive_patterns"), percent=False)
        runtime.add("import server（ms）", before["probe"].get("import_ms"), after["probe"].get("import_ms"), inverse=True)
        sections.append(runtime)

    security = Section("Workspace 与安全面")
    security.add("workspace 文件数", before["static"]["workspace_modules"], after["static"]["workspace_modules"], percent=False)
    security.add("workspace 代码行", before["static"]["workspace_code_lines"], after["static"]["workspace_code_lines"])
    security.add("文档行数", before["static"]["doc_lines"], after["static"]["doc_lines"])
    security.add("依赖条目", before["static"]["dependencies"], after["static"]["dependencies"], percent=False)
    security.add("TODO/FIXME", before["static"]["todo_markers"], after["static"]["todo_markers"], inverse=True)
    sections.append(security)

    meta = {
        "base_rev": base_rev,
        "head_rev": head_rev,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    report = render(sections, args.base, args.head, meta)
    (out_dir / "report.md").write_text(report + "\n", encoding="utf-8")
    (out_dir / "report.json").write_text(
        json.dumps({"meta": meta, "measurements": measurements, "change": change}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print()
    print(report)
    print(f"\n[metrics] 已写入 {out_dir / 'report.md'} 与 {out_dir / 'report.json'}")
    if not with_coverage:
        print("[metrics] 覆盖率未启用：pip install pytest-cov 后重跑即可")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
