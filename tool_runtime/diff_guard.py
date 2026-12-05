"""Diff 守卫：可作为 PostToolUse 或 Stop hook 注册。

- PostToolUse：Write/Edit 之后检查 `git diff --numstat` 与 `git diff --check`，
  超阈值/空白错误返回 `blockingError`，dispatcher 会把工具结果标记为失败。
- Stop：turn 结束前再检查一次，超阈值返回 `decision="block"`，由 Stop hook 继续同一轮。
"""
from __future__ import annotations

import os
import subprocess


def _git(cwd, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def make_diff_guard(max_lines: int | None = None, *, check: bool = True):
    """构造一个 diff 守卫 hook；max_lines=0 表示不限制行数，只做 --check。"""
    if max_lines is None:
        raw = (os.environ.get("BUG_REPAIR_AGENT_DIFF_MAX_LINES") or "0").strip()
        try:
            max_lines = max(0, int(raw))
        except ValueError:
            max_lines = 0

    def hook(payload: dict):
        hook_name = str((payload or {}).get("hook") or "")
        if hook_name == "PostToolUse" and (payload or {}).get("tool_name") not in ("Write", "Edit"):
            return None
        cwd = (payload or {}).get("cwd")
        if not cwd:
            return None

        message = None
        if max_lines:
            numstat = _git(cwd, "diff", "--numstat")
            if numstat.returncode == 0:
                total = 0
                for line in numstat.stdout.splitlines():
                    parts = line.split("\t")
                    if len(parts) < 2:
                        continue
                    try:
                        total += int(parts[0]) + int(parts[1])
                    except ValueError:
                        continue  # 二进制文件显示为 "-"
                if total > max_lines:
                    message = (
                        f"Diff too large: {total} changed lines exceeds limit {max_lines}."
                    )
        if message is None and check:
            checked = _git(cwd, "diff", "--check")
            if checked.returncode != 0:
                detail = (checked.stderr or checked.stdout or "").strip()[:1000]
                message = "git diff --check failed" + (f": {detail}" if detail else ".")
        if not message:
            return None
        if hook_name == "Stop":
            return {"decision": "block", "reason": message}
        return {"blockingError": message}

    return hook
