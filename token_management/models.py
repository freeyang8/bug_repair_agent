"""模型表：上下文窗口 / 最大输出 / bytes-per-token / 峰谷价格。

只做查表与时间判断，import 时无 IO、不读环境变量。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

# 价格单位：人民币 / 百万 tokens
PRICE_PER_TOKENS = 1_000_000

# 固定 UTC+8：Windows 上没有 tzdata，不能用 zoneinfo
BEIJING_TZ = timezone(timedelta(hours=8))

# 推算/查不到模型时的兜底 bytes-per-token（保守取 4）
DEFAULT_BYTES_PER_TOKEN = 4

# 高峰时段（北京时间，工作日）：[09:00, 12:00) 与 [14:00, 18:00)
PEAK_WINDOWS = ((9, 12), (14, 18))


@dataclass(frozen=True)
class Pricing:
    """每百万 tokens 的单价。"""

    input: float
    cache_read: float
    cache_creation: float
    output: float


@dataclass(frozen=True)
class ModelInfo:
    context_window: int | None
    max_output: int | None
    default_max_output: int
    bytes_per_token: int
    autocompact_buffer: int
    output_reserve: int
    currency: str = "CNY"
    off_peak: Pricing | None = None
    peak: Pricing | None = None


MODEL_TABLE = {
    "deepseek-flash": ModelInfo(
        context_window=1_000_000,
        max_output=384_000,
        default_max_output=8_192,
        bytes_per_token=3,
        autocompact_buffer=13_000,
        output_reserve=8_192,
        currency="CNY",
        off_peak=Pricing(1.0, 0.02, 0.0, 4.0),
        peak=Pricing(2.0, 0.04, 0.0, 8.0),
    ),
    "deepseek-v4-pro": ModelInfo(
        context_window=1_000_000,
        max_output=384_000,
        default_max_output=8_192,
        bytes_per_token=3,
        autocompact_buffer=13_000,
        output_reserve=8_192,
        currency="CNY",
        off_peak=Pricing(4.5, 0.15, 0.0, 13.5),
        peak=Pricing(9.0, 0.30, 0.0, 27.0),
    ),
}

# 已退役的请求名由 deepseek-flash 提供服务；计费窗口一律按实际模型算
MODEL_ALIASES = {
    "deepseek-chat": "deepseek-flash",
    "deepseek-reasoner": "deepseek-flash",
    "deepseek-v4-flash": "deepseek-flash",
    "deepseek-v4-flash-vision-exp": "deepseek-flash",
}


def _normalizeName(name) -> str | None:
    if name is None:
        return None
    text = str(name).strip()
    if not text:
        return None
    # "deepseek:deepseek-chat" 这类带 provider 前缀的写法只取模型名
    if ":" in text:
        text = text.rsplit(":", 1)[-1].strip()
    return text or None


def canonicalModelName(name) -> str | None:
    """把请求名/实际模型名归一到模型表里的键；未知模型返回原名。"""
    text = _normalizeName(name)
    if text is None:
        return None
    key = text.lower()
    if key in MODEL_ALIASES:
        key = MODEL_ALIASES[key]
    return key


def resolveModel(name) -> ModelInfo | None:
    """别名 → 表 → None。"""
    key = canonicalModelName(name)
    if key is None:
        return None
    return MODEL_TABLE.get(key)


def contextWindowFor(name) -> int | None:
    info = resolveModel(name)
    return info.context_window if info else None


def maxOutputFor(name) -> int | None:
    info = resolveModel(name)
    return info.max_output if info else None


def pricingTier(at: datetime | None = None) -> str:
    """北京时间工作日 09:00-12:00、14:00-18:00 为 peak，其余为 off_peak。

    没有法定节假日日历，节假日按工作日算（多算不少算）。
    """
    moment = at or datetime.now(BEIJING_TZ)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=BEIJING_TZ)
    else:
        moment = moment.astimezone(BEIJING_TZ)
    if moment.weekday() >= 5:  # 5=周六 6=周日
        return "off_peak"
    hour = moment.hour
    for start, end in PEAK_WINDOWS:
        if start <= hour < end:
            return "peak"
    return "off_peak"


def pricingFor(name, at: datetime | None = None) -> Pricing | None:
    info = resolveModel(name)
    if info is None:
        return None
    if pricingTier(at) == "peak":
        return info.peak
    return info.off_peak
