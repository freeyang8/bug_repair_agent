"""Langfuse 对比脚本的纯函数与校验逻辑（不联网）。"""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "langfuse_compare_script", ROOT / "scripts" / "langfuse_compare.py"
)
compare = importlib.util.module_from_spec(_spec)
sys.modules["langfuse_compare_script"] = compare
_spec.loader.exec_module(compare)


def record(**overrides):
    base = {
        "release": "r1",
        "scenario": "write_basic",
        "iteration": 0,
        "trace_id": "t",
        "ok": True,
        "tool_score": 1.0,
        "quality_score": 1.0,
        "duration_ms": 1000,
        "steps": 2,
        "tool_calls": 1,
        "tool_errors": 0,
        "usage": {"input_tokens": 100, "output_tokens": 10},
        "cost_cny": 0.001,
        "tier": "peak",
        "scores": {
            "ToolCorrectnessMetric": {"success": True},
            "GEval": {"success": True},
        },
    }
    base.update(overrides)
    return base


def test_load_env_file_strips_quotes_and_skips_comments(tmp_path):
    path = tmp_path / ".env"
    path.write_text(
        "# 注释\nLANGFUSE_BASE_URL=\"https://x.example\"\nSECRET='abc'\nEMPTY=\n",
        encoding="utf-8",
    )
    values = compare.load_env_file(path)
    assert values == {"LANGFUSE_BASE_URL": "https://x.example", "SECRET": "abc"}


def test_percentile_and_mean():
    assert compare.percentile([10, 20, 30, 40], 0.5) == compare.percentile([10, 20, 30, 40], 0.5)
    assert compare.percentile([], 0.95) == 0.0
    assert compare.mean([]) == 0.0
    assert compare.mean([1, 2, 3]) == 2.0


def test_summarize_computes_rates_and_costs():
    records = [
        record(duration_ms=1000, tool_errors=1, tool_calls=2),
        record(duration_ms=3000, tool_errors=0, tool_calls=2, quality_score=0.5,
               scores={"ToolCorrectnessMetric": {"success": True}, "GEval": {"success": False}}),
        record(ok=False, error="boom"),
    ]
    summary = compare.summarize(records)

    assert summary["cases"] == 3
    assert summary["ok"] == 2
    assert summary["failed"] == 1
    assert summary["passed"] == 1
    assert summary["pass_rate"] == 0.5
    assert summary["tool_error_rate"] == 0.25  # 1 次错误 / 4 次调用
    assert summary["input_tokens"] == 200
    assert summary["cost_cny"] == 0.002
    assert summary["duration_p50"] == 1000.0


def test_summarize_handles_missing_cost():
    summary = compare.summarize([record(cost_cny=None)])
    assert summary["cost_cny"] is None
    assert summary["cost_per_case"] is None


def test_delta_marks_direction():
    assert compare.delta(100, 100) == "0"
    assert "▲" in compare.delta(1.0, 1.2)          # 分数变高是好事
    assert "▼" in compare.delta(100.0, 120.0, higher_is_better=False)  # 延迟变高是坏事
    assert compare.delta(None, 1) == "—"


def test_render_lists_both_releases_and_links():
    before = compare.summarize([record(release="main@1")])
    after = compare.summarize([record(release="head@2")])
    meta = {
        "base_release": "main@1",
        "head_release": "head@2",
        "repeat": 1,
        "generated_at": "now",
        "host": "https://example",
        "records": [
            record(release="main@1", trace_url="https://example/t1"),
            record(release="head@2", trace_url="https://example/t2"),
        ],
    }
    text = compare.render("main", "head", before, after, meta)
    assert "main@1" in text and "head@2" in text
    assert "https://example/t1" in text
    assert "| 版本 | 场景 |" in text


# ---------------------------------------------------------------- trace 校验


class _Page:
    def __init__(self, data):
        self.data = data


class FakeClient:
    """按 trace_id 返回预设序列：对象列表 / 空 / 异常。"""

    def __init__(self, outcomes):
        self.outcomes = outcomes
        self.calls = 0

    @property
    def api(self):
        return self

    @property
    def observations(self):
        return self

    def get_many(self, trace_id=None, limit=1):
        self.calls += 1
        outcome = self.outcomes.get(trace_id)
        if isinstance(outcome, list) and outcome and isinstance(outcome[0], (list, Exception)):
            return self._apply(outcome.pop(0))
        return self._apply(outcome)

    @staticmethod
    def _apply(outcome):
        if isinstance(outcome, Exception):
            raise outcome
        return _Page(outcome or [])


def test_verify_all_present():
    client = FakeClient({"a": [object()], "b": [object()]})
    result = compare.verify_traces(
        client, [record(trace_id="a"), record(trace_id="b")], attempts=1, delay=0
    )
    assert result["missing"] == []
    assert result["unverified"] == []
    assert result["checked"] == 2


def test_verify_distinguishes_missing_and_query_failure():
    client = FakeClient({"gone": [], "flaky": TimeoutError("read timeout")})
    result = compare.verify_traces(
        client, [record(trace_id="gone"), record(trace_id="flaky")], attempts=2, delay=0
    )
    assert result["missing"] == ["gone"]
    assert len(result["unverified"]) == 1
    assert "TimeoutError" in result["unverified"][0]


def test_verify_retries_until_trace_appears():
    """入库有延迟：第一次查不到，重试后出现，不能判成缺失。"""
    client = FakeClient({"late": [[], [object()]]})
    result = compare.verify_traces(
        client, [record(trace_id="late")], attempts=3, delay=0
    )
    assert result["missing"] == []
    assert client.calls >= 2
