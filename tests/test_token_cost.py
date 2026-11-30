"""成本账本：四桶计价、峰谷、只认 API Usage、落盘与汇总。"""
import pytest

from token_management.cost import (
    _resetCostForTests,
    computePluginTokenCost,
    globalCostLedger,
    ownCostLedger,
    recordCostState,
)
from token_management.models import BEIJING_TZ, pricingFor
from token_management.usage import normalizeUsage
from datetime import datetime

OFF_PEAK_AT = datetime(2026, 11, 29, 10, 0, tzinfo=BEIJING_TZ)  # 周日
PEAK_AT = datetime(2026, 11, 25, 10, 0, tzinfo=BEIJING_TZ)  # 周三 10:00


def _usage(input_tokens=345, output_tokens=22, cache_read=128, model="deepseek-flash"):
    return normalizeUsage(
        {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "input_token_details": {"cache_read": cache_read},
        },
        {"model_name": model},
    )


def test_compute_cost_four_buckets_off_peak():
    cost = computePluginTokenCost(
        _usage(), pricingFor("deepseek-flash", OFF_PEAK_AT), at=OFF_PEAK_AT
    )
    assert cost["tier"] == "off_peak"
    assert cost["input_cost"] == pytest.approx(217 / 1_000_000 * 1.0)
    assert cost["cache_read_cost"] == pytest.approx(128 / 1_000_000 * 0.02)
    assert cost["cache_creation_cost"] == pytest.approx(0.0)
    assert cost["output_cost"] == pytest.approx(22 / 1_000_000 * 4.0)
    assert cost["total_cost"] == pytest.approx(
        cost["input_cost"] + cost["cache_read_cost"] + cost["output_cost"]
    )
    assert cost["pricing_missing"] is False


def test_peak_costs_twice_off_peak():
    usage = _usage()
    off = computePluginTokenCost(usage, pricingFor("deepseek-flash", OFF_PEAK_AT), at=OFF_PEAK_AT)
    peak = computePluginTokenCost(usage, pricingFor("deepseek-flash", PEAK_AT), at=PEAK_AT)
    assert peak["tier"] == "peak"
    assert peak["total_cost"] == pytest.approx(off["total_cost"] * 2)


def test_record_cost_accumulates_four_buckets():
    recordCostState("cost-1", _usage(345, 22, 128))
    recordCostState("cost-1", _usage(380, 37, 128))
    snapshot = ownCostLedger("cost-1").snapshot()
    totals = snapshot["totals"]
    assert totals["requests"] == 2
    assert totals["input_tokens"] == 725
    assert totals["output_tokens"] == 59
    assert totals["cache_read_tokens"] == 256
    assert totals["input_uncached_tokens"] == (345 - 128) + (380 - 128)
    assert totals["cost"] > 0
    assert snapshot["by_kind"]["chat"]["requests"] == 2
    assert snapshot["by_model"]["deepseek-flash"]["requests"] == 2


def test_count_tokens_kind_is_separate():
    recordCostState(
        "cost-2", {"input_tokens": 10, "output_tokens": 1}, kind="count_tokens", model="deepseek-flash"
    )
    snapshot = ownCostLedger("cost-2").snapshot()
    assert snapshot["by_kind"]["count_tokens"]["requests"] == 1
    assert snapshot["by_kind"]["chat"]["requests"] == 0
    assert snapshot["totals"]["requests"] == 1
    assert snapshot["totals"]["cost"] > 0


def test_estimated_input_is_rejected():
    with pytest.raises(ValueError):
        recordCostState("cost-3", {"input_tokens": "estimated", "output_tokens": 1})
    with pytest.raises(ValueError):
        recordCostState("cost-3", {"input_tokens": 10, "output_tokens": 1, "source": "local_estimate"})
    with pytest.raises(ValueError):
        recordCostState("cost-3", {"input_tokens": 10.5, "output_tokens": 1})
    # 一次都不该记上
    assert ownCostLedger("cost-3").snapshot()["totals"]["requests"] == 0


def test_unknown_model_keeps_tokens_but_no_price():
    event = recordCostState("cost-4", _usage(100, 10, 0, model="gpt-x"))
    assert event["pricing_missing"] is True
    assert event["total_cost"] is None
    assert event["input_tokens"] == 100
    snapshot = ownCostLedger("cost-4").snapshot()
    assert snapshot["totals"]["input_tokens"] == 100
    assert snapshot["totals"]["unpriced_requests"] == 1


def test_ledger_persists_across_reset():
    recordCostState("cost-5", _usage(200, 20, 0))
    before = ownCostLedger("cost-5").snapshot()
    _resetCostForTests()
    after = ownCostLedger("cost-5").snapshot()
    assert after["totals"] == before["totals"]
    assert after["by_model"] == before["by_model"]


def test_global_ledger_sums_sessions():
    recordCostState("cost-a", _usage(100, 10, 0))
    recordCostState("cost-b", _usage(200, 20, 0))
    _resetCostForTests()  # 强制从磁盘读
    summary = globalCostLedger()
    assert summary["sessions"] >= 2
    assert {"cost-a", "cost-b"} <= set(summary["session_ids"])
    assert summary["totals"]["input_tokens"] == 300
    assert summary["totals"]["output_tokens"] == 30


def test_ledger_file_name_is_sanitized():
    recordCostState("../../evil name", _usage(10, 1, 0))
    ledger = ownCostLedger("../../evil name")
    assert ledger.snapshot()["totals"]["requests"] == 1
    assert ledger.snapshot()["session_id"] == "../../evil name"
