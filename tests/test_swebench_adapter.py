"""SWE-bench 适配层单测：不联网、不跑 Docker、不调真实模型。"""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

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
