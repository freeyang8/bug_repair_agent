"""模型表：别名、窗口、峰谷价格。数值与官方价格逐项对齐。"""
from datetime import datetime, timedelta, timezone

from token_management.models import (
    BEIJING_TZ,
    MODEL_ALIASES,
    MODEL_TABLE,
    PRICE_PER_TOKENS,
    ModelInfo,
    Pricing,
    canonicalModelName,
    contextWindowFor,
    maxOutputFor,
    pricingFor,
    pricingTier,
    resolveModel,
)


def _bj(*args) -> datetime:
    return datetime(*args, tzinfo=BEIJING_TZ)


def test_resolve_alias_and_table():
    flash = resolveModel("deepseek-flash")
    assert flash is not None
    assert flash.context_window == 1_000_000
    assert flash.max_output == 384_000
    assert resolveModel("deepseek-chat") is flash
    assert resolveModel("deepseek-reasoner") is flash
    assert resolveModel("deepseek-v4-flash") is flash
    assert resolveModel("deepseek:deepseek-chat") is flash
    assert resolveModel("gpt-x") is None
    assert resolveModel(None) is None
    assert resolveModel("") is None


def test_unknown_model_has_no_window():
    assert contextWindowFor("gpt-x") is None
    assert maxOutputFor("gpt-x") is None
    assert contextWindowFor("deepseek-chat") == 1_000_000


def test_pricing_tier_weekday_boundaries():
    # 2026-11-25 是周三
    assert pricingTier(_bj(2026, 11, 25, 10, 0)) == "peak"
    assert pricingTier(_bj(2026, 11, 25, 13, 0)) == "off_peak"
    assert pricingTier(_bj(2026, 11, 25, 18, 0, 0)) == "off_peak"
    assert pricingTier(_bj(2026, 11, 25, 8, 59)) == "off_peak"
    assert pricingTier(_bj(2026, 11, 25, 12, 0)) == "off_peak"
    assert pricingTier(_bj(2026, 11, 25, 14, 0)) == "peak"
    assert pricingTier(_bj(2026, 11, 25, 17, 59)) == "peak"


def test_pricing_tier_weekend_is_off_peak():
    # 2026-11-28 是周六
    assert pricingTier(_bj(2026, 11, 28, 10, 0)) == "off_peak"
    # 2026-11-29 是周日
    assert pricingTier(_bj(2026, 11, 29, 15, 0)) == "off_peak"


def test_pricing_tier_accepts_naive_and_other_zone():
    naive = datetime(2026, 11, 25, 10, 0)  # 视为北京时间
    assert pricingTier(naive) == "peak"
    utc_moment = datetime(2026, 11, 25, 2, 0, tzinfo=timezone.utc)  # = 北京 10:00
    assert pricingTier(utc_moment) == "peak"


def test_pricing_for_model():
    assert pricingFor("deepseek-flash", _bj(2026, 11, 25, 10, 0)).input == 2.0
    assert pricingFor("deepseek-flash", _bj(2026, 11, 29, 10, 0)).output == 4.0
    assert pricingFor("deepseek-reasoner", _bj(2026, 11, 25, 10, 0)).input == 2.0
    assert pricingFor("unknown") is None


def test_model_table_matches_official_price():
    flash = MODEL_TABLE["deepseek-flash"]
    assert isinstance(flash, ModelInfo)
    assert flash.off_peak == Pricing(1.0, 0.02, 0.0, 4.0)
    assert flash.peak == Pricing(2.0, 0.04, 0.0, 8.0)
    assert flash.bytes_per_token == 3
    assert flash.autocompact_buffer == 13_000
    assert flash.output_reserve == 8_192
    assert flash.currency == "CNY"

    pro = MODEL_TABLE["deepseek-v4-pro"]
    assert pro.off_peak == Pricing(4.5, 0.15, 0.0, 13.5)
    assert pro.peak == Pricing(9.0, 0.30, 0.0, 27.0)
    assert pro.context_window == 1_000_000
    assert pro.max_output == 384_000

    assert PRICE_PER_TOKENS == 1_000_000
    # 没有缓存写入费
    for info in MODEL_TABLE.values():
        assert info.off_peak.cache_creation == 0.0
        assert info.peak.cache_creation == 0.0


def test_model_aliases_values():
    assert MODEL_ALIASES["deepseek-chat"] == "deepseek-flash"
    assert MODEL_ALIASES["deepseek-reasoner"] == "deepseek-flash"
    assert canonicalModelName("DeepSeek-Chat") == "deepseek-flash"
    assert canonicalModelName("gpt-x") == "gpt-x"
    assert canonicalModelName(None) is None
