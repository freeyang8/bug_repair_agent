"""SWE-bench 适配层单测：不联网、不跑 Docker、不调真实模型。"""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "evaluation"))

import swebench_adapter as adapter  # noqa: E402


def _instance(**overrides):
    base = {
        "instance_id": "psf__requests-3362",
        "repo": "psf/requests",
        "base_commit": "36453b95b13079296776d11b09cab2567ea3e703",
        "problem_statement": "content/text vs iter_content",
        "patch": "SECRET_GOLD_PATCH",
        "test_patch": "SECRET_TEST_PATCH",
        "FAIL_TO_PASS": ["tests/test_x.py::test_x"],
        "PASS_TO_PASS": ["tests/test_x.py::test_y"],
    }
    base.update(overrides)
    return base


def test_prompt_contains_only_issue_and_repo():
    prompt = adapter.buildPrompt(_instance(), "eval_workspace/swebench/x/repo")
    assert "content/text vs iter_content" in prompt
    assert "eval_workspace/swebench/x/repo" in prompt
    assert "python -m pytest" in prompt
    assert "eval_workspace/scratch/" in prompt
    assert "SECRET_GOLD_PATCH" not in prompt
    assert "SECRET_TEST_PATCH" not in prompt
    assert "tests/test_x.py::test_x" not in prompt
    assert "tests/test_x.py::test_y" not in prompt


def test_safe_id_and_predictions(tmp_path):
    assert adapter.safeId("psf__requests-3362") == "psf__requests-3362"
    path = adapter.writePredictions(
        tmp_path / "predictions.jsonl",
        [
            {
                "instance_id": "psf__requests-3362",
                "model_name_or_path": "test-agent",
                "model_patch": "diff --git a/x b/x\n",
            }
        ],
    )
    line = json.loads(path.read_text(encoding="utf-8").strip())
    assert line == {
        "instance_id": "psf__requests-3362",
        "model_name_or_path": "test-agent",
        "model_patch": "diff --git a/x b/x\n",
    }


def test_summarize_report_counts_and_resolved():
    report = {
        "resolved": True,
        "tests_status": {
            "FAIL_TO_PASS": {"success": ["a", "b"], "failure": []},
            "PASS_TO_PASS": {"success": ["c"], "failure": ["d"]},
        },
    }
    summary = adapter.summarizeReport(report)
    assert summary["resolved"] is True
    assert summary["f2p_passed"] == 2
    assert summary["f2p_total"] == 2
    assert summary["p2p_passed"] == 1
    assert summary["p2p_total"] == 2


def test_extract_patch_from_git_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    target = repo / "example.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "example.py"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-q",
            "-m",
            "init",
        ],
        check=True,
    )

    target.write_text("VALUE = 2\n", encoding="utf-8")
    (repo / "new_file.py").write_text("X = 1\n", encoding="utf-8")
    patch = adapter.extractPatch(repo)
    assert "-VALUE = 1" in patch
    assert "+VALUE = 2" in patch
    assert "new_file.py" in patch


def _load_runner():
    spec = importlib.util.spec_from_file_location(
        "langfuse_swebench_script", ROOT / "scripts" / "langfuse_swebench.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["langfuse_swebench_script"] = module
    spec.loader.exec_module(module)
    return module


def test_touched_files_detects_tests():
    runner = _load_runner()
    patch = (
        "diff --git a/requests/models.py b/requests/models.py\n"
        "--- a/requests/models.py\n"
        "+++ b/requests/models.py\n"
        "@@ -1 +1 @@\n"
        "-a\n"
        "+b\n"
        "diff --git a/tests/test_requests.py b/tests/test_requests.py\n"
        "--- a/tests/test_requests.py\n"
        "+++ b/tests/test_requests.py\n"
        "@@ -1 +1 @@\n"
        "-a\n"
        "+b\n"
    )
    files, test_files = runner._touched_files(patch)
    assert files == ["requests/models.py", "tests/test_requests.py"]
    assert test_files == ["tests/test_requests.py"]


def test_generate_captures_partial_patch_when_agent_raises(tmp_path, monkeypatch):
    """agent 抛异常时，工作区已有改动也必须进 patch 和 predictions。"""
    runner = _load_runner()
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.setattr(runner, "OUT_DIR", tmp_path / "out")
    monkeypatch.setattr(runner, "WORKSPACE_ROOT", tmp_path / "ws")
    monkeypatch.setattr(runner, "_add_python_rule", lambda: None)
    monkeypatch.setattr(runner, "_remove_python_rule", lambda rule: None)

    instance = {
        "instance_id": "mwaskom__seaborn-2848",
        "repo": "mwaskom/seaborn",
        "base_commit": "abc123",
        "image": None,
        "problem_statement": "test issue",
        "patch": "SECRET_GOLD_PATCH",
    }
    monkeypatch.setattr(runner, "loadInstances", lambda *a, **k: [instance])

    def fake_prepare(instance, dest, proxy=None):
        repo = Path(dest)
        repo.mkdir(parents=True)
        target = repo / "example.py"
        target.write_text("VALUE = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo), "add", "example.py"], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "user.name=test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-q",
                "-m",
                "init",
            ],
            check=True,
        )
        target.write_text("VALUE = 2\n", encoding="utf-8")
        return repo

    monkeypatch.setattr(runner, "prepareRepo", fake_prepare)

    def fake_run_agent(*args, **kwargs):
        raise RuntimeError("GraphRecursionError: Recursion limit of 120 reached")

    monkeypatch.setattr(runner, "_run_agent", fake_run_agent)

    args = SimpleNamespace(
        run_id="partial",
        release="test",
        instance_ids=[instance["instance_id"]],
        repo=None,
        limit=None,
        no_langfuse=True,
        proxy=None,
        recursion_limit=120,
        keep_workspace=True,
        resume=False,
    )
    assert runner._generate(args) == 1

    run_dir = tmp_path / "out" / "partial"
    record = json.loads((run_dir / "generation.json").read_text(encoding="utf-8"))["records"][0]
    assert record["ok"] is False
    assert "Recursion limit" in record["error"]
    assert record.get("patch_from_failure") is True
    assert "-VALUE = 1" in record["patch"]
    assert "+VALUE = 2" in record["patch"]
    assert (run_dir / f"{record['instance_id']}.patch").read_text(encoding="utf-8").strip()

    prediction = json.loads(
        (run_dir / "predictions.jsonl").read_text(encoding="utf-8").strip()
    )
    assert "+VALUE = 2" in prediction["model_patch"]
    assert "SECRET_GOLD_PATCH" not in json.dumps(record)


# ---------------------------------------------------------------- 评测白名单


def test_eval_allowlist_lets_read_only_tests_run(tmp_path):
    """评测里没有审批通道：只读测试必须落到 allow，否则 ask 等于拒绝。"""
    from tool_runtime.permissions import PermissionManager, PermissionRule
    from tool_runtime.types import ToolContext

    runner = _load_runner()
    rules = [PermissionRule("allow", tool, pattern) for tool, pattern in runner.EVAL_ALLOW_RULES]
    context = ToolContext(cwd=tmp_path, permission_mode="acceptEdits")
    (tmp_path / "tests").mkdir()

    manager = PermissionManager(rules=rules, test_runs_read_only=True)
    for command in (
        "python -m pytest tests/test_x.py",
        "cd tests && python -m pytest test_x.py",
        "pytest tests/test_x.py -q 2>&1 | tail -20",
    ):
        assert manager.check_command("Bash", (), command, context).allowed, command

    # 开关没打开时，cd 链式写法仍然要审批（说明开关是真的在起作用）
    plain = PermissionManager(rules=rules)
    assert plain.check_command(
        "Bash", (), "cd tests && python -m pytest test_x.py", context
    ).needs_approval


def test_prepend_python_path_is_restorable(tmp_path, monkeypatch):
    runner = _load_runner()
    monkeypatch.setenv("PATH", "C:/existing")

    assert runner._prependPythonPath(None) is None
    assert runner._prependPythonPath(str(tmp_path / "missing")) is None

    old = runner._prependPythonPath(str(tmp_path))
    assert old == "C:/existing"
    import os

    assert os.environ["PATH"].split(os.pathsep)[0] == str(tmp_path)
    runner._restorePythonPath(old)
    assert os.environ["PATH"] == "C:/existing"


# ---------------------------------------------------------------- 克隆重试 / 换行符


def test_prepare_repo_retries_transient_clone_failures(tmp_path, monkeypatch):
    instance = {"repo": "pallets/flask", "base_commit": "0123456789abcdef"}
    target = tmp_path / "repo"
    clone_calls: list[list[str]] = []
    all_calls: list[list[str]] = []
    sleeps: list[float] = []

    def fake_run(cmd, *, env=None, timeout=600):
        parts = [str(part) for part in cmd]
        all_calls.append(parts)
        if "clone" in parts:
            clone_calls.append(parts)
            if len(clone_calls) < 3:
                return SimpleNamespace(
                    returncode=1,
                    stdout="",
                    stderr="fatal: unable to access ... Could not resolve host: github.com",
                )
            target.mkdir(parents=True, exist_ok=True)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "checkout" in parts:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "rev-parse" in parts:
            return SimpleNamespace(
                returncode=0, stdout=instance["base_commit"] + "\n", stderr=""
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(adapter, "_run", fake_run)
    monkeypatch.setattr(adapter.time, "sleep", lambda seconds: sleeps.append(seconds))

    assert adapter.prepareRepo(instance, target) == target
    assert len(clone_calls) == 3  # 第一轮两次尝试全失败，第二轮第一次成功
    assert sleeps == [adapter.CLONE_RETRY_DELAY_S]

    # clone / checkout 都固定 LF，避免全局 autocrlf 把工作区写成 CRLF
    assert clone_calls[0][:5] == ["git", "-c", "core.autocrlf=false", "-c", "core.eol=lf"]
    configs = [call for call in all_calls if "config" in call]
    assert any(call[-2:] == ["core.autocrlf", "false"] for call in configs)
    assert any(call[-2:] == ["core.eol", "lf"] for call in configs)
    checkout = next(call for call in all_calls if "checkout" in call)
    assert "core.autocrlf=false" in checkout


def test_prepare_repo_raises_after_all_clone_retries(tmp_path, monkeypatch):
    instance = {"repo": "pallets/flask", "base_commit": "0123456789abcdef"}
    clone_calls: list[list[str]] = []

    def fake_run(cmd, *, env=None, timeout=600):
        parts = [str(part) for part in cmd]
        if "clone" in parts:
            clone_calls.append(parts)
        return SimpleNamespace(
            returncode=1, stdout="", stderr="Could not resolve host: github.com"
        )

    monkeypatch.setattr(adapter, "_run", fake_run)
    monkeypatch.setattr(adapter.time, "sleep", lambda seconds: None)

    try:
        adapter.prepareRepo(instance, tmp_path / "repo")
    except RuntimeError as exc:
        assert "git clone 失败" in str(exc)
    else:  # pragma: no cover - 失败路径必须抛错
        raise AssertionError("prepareRepo should raise after all clone retries")

    assert len(clone_calls) == adapter.CLONE_ROUNDS * 2
