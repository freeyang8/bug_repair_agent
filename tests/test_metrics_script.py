"""指标脚本的纯函数：口径（代码行/覆盖率/变化）不能随手改。"""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("metrics_script", ROOT / "scripts" / "metrics.py")
metrics = importlib.util.module_from_spec(_spec)
sys.modules["metrics_script"] = metrics  # dataclass 需要能按模块名反查
_spec.loader.exec_module(metrics)


def test_code_lines_skips_blank_and_comments_only():
    text = "import os\n\n# 注释\n   \ndef f():\n    return 1  # 行尾注释算代码\n"
    assert metrics.code_lines(text) == 3


def test_delta_text_integer_and_percent():
    assert metrics.delta_text({"before": 100, "after": 150, "percent": True, "inverse": False}) == "+50 (+50%)"
    assert metrics.delta_text({"before": 10, "after": 10, "percent": True, "inverse": False}) == "0"


def test_delta_text_float_is_rounded():
    text = metrics.delta_text({"before": 12.6, "after": 12.4, "percent": True, "inverse": False})
    assert text == "-0.20 (-2%)"


def test_delta_text_string_compares():
    assert metrics.delta_text({"before": "a", "after": "b", "percent": False, "inverse": False}) == "变化"
    assert metrics.delta_text({"before": "a", "after": "a", "percent": False, "inverse": False}) == "不变"


def test_parse_coverage_groups_by_package():
    output = """
Name                       Stmts   Miss  Cover
----------------------------------------------
workspace\\manager.py         200     20    90%
workspace\\paths.py            50      0   100%
tool_runtime\\paths.py          40      4    90%
----------------------------------------------
TOTAL                        290     24    92%
"""
    parsed = metrics.parse_coverage(output)
    assert parsed["total"] == 92.0
    assert parsed["packages"]["workspace"] == 92.0
    assert parsed["packages"]["tool_runtime"] == 90.0


def test_parse_coverage_without_table_returns_none():
    assert metrics.parse_coverage("no coverage here") is None


def test_safe_name_for_worktree():
    assert metrics.safe_name("feature/a b") == "feature-a-b"
    assert "/" not in metrics.safe_name("origin/main")


def test_iter_py_skips_runtime_dirs(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / ".metrics").mkdir()
    (tmp_path / ".metrics" / "junk.py").write_text("y = 2\n", encoding="utf-8")
    found = [path.name for path in metrics.iter_py(tmp_path)]
    assert found == ["mod.py"]
