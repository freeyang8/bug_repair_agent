"""成本核算：只认 API Usage，本地估算结果绝不进账单。

四个桶分开累计：未命中输入 / 缓存读取 / 缓存创建 / 输出。
账本按会话落盘到 <home>/cost/<session>.json，DELETE /session 不删（审计数据）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from datetime import datetime
from pathlib import Path

from .models import (
    PRICE_PER_TOKENS,
    pricingFor,
    pricingTier,
)
from .usage import normalizeUsage

_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_MAX_EVENTS = 500
_COUNTER_KEYS = (
    "requests",
    "input_tokens",
    "input_uncached_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "output_tokens",
    "reasoning_tokens",
    "cost",
    "unpriced_requests",
)
_TOKEN_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_read",
    "cache_creation",
    "input_uncached",
    "reasoning",
    "total_tokens",
)

_lock = threading.RLock()
_ledgers: dict[str, "CostLedger"] = {}
_STATS = {"records": 0, "pricing_missing": 0, "errors": 0}


# ---------------------------------------------------------------- 路径

def costDir() -> Path:
    raw = (os.environ.get("BUG_REPAIR_AGENT_HOME") or "").strip()
    home = Path(raw).expanduser() if raw else Path.home() / ".bug_repair_agent"
    return home / "cost"


def _safeSessionName(session_id) -> str:
    sid = str(session_id)
    if _SAFE_NAME.match(sid):
        return sid
    return "s-" + hashlib.sha1(sid.encode("utf-8")).hexdigest()[:16]


def _ledgerFile(session_id) -> Path:
    return costDir() / f"{_safeSessionName(session_id)}.json"


def _nowIso() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


# ---------------------------------------------------------------- 校验

def _validateUsageInput(usage) -> None:
    """从接口上杜绝"用估算记账"：非整数或带估算标记一律 ValueError。"""
    if usage is None or not isinstance(usage, dict):
        raise ValueError("usage 必须是 normalizeUsage 的产物或原始 usage_metadata 字典")
    for key in _TOKEN_KEYS:
        value = usage.get(key)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(
                f"{key} 必须是 API Usage 的整数，收到 {value!r}（本地估算不得作为账单依据）"
            )
        if value < 0:
            raise ValueError(f"{key} 不能为负：{value!r}")
    for key, value in usage.items():
        if isinstance(value, str):
            low = value.strip().lower()
            if "estimate" in low or low in ("local", "estimated") or "估算" in value:
                raise ValueError(f"{key}={value!r} 带估算标记，不能进入成本账本")


def _asNormalized(usage: dict) -> dict:
    raw = dict(usage or {})
    looks_normalized = "input_token_details" not in raw and (
        "input_uncached" in raw or "cache_read" in raw or "cache_creation" in raw
    )
    if looks_normalized:
        input_tokens = int(raw.get("input_tokens") or 0)
        cache_read = int(raw.get("cache_read") or 0)
        cache_creation = int(raw.get("cache_creation") or 0)
        input_uncached = raw.get("input_uncached")
        if input_uncached is None:
            input_uncached = max(0, input_tokens - cache_read - cache_creation)
        return {
            "input_tokens": input_tokens,
            "output_tokens": int(raw.get("output_tokens") or 0),
            "cache_read": cache_read,
            "cache_creation": cache_creation,
            "reasoning": int(raw.get("reasoning") or 0),
            "input_uncached": int(input_uncached),
            "model": raw.get("model"),
            "model_requested": raw.get("model_requested"),
        }
    return normalizeUsage(raw)


# ---------------------------------------------------------------- 计算

def computePluginTokenCost(usage, pricing, *, tier=None, at=None) -> dict:
    """按四个桶分别计价。pricing 为 None → 价格缺失，各项为 None。"""
    normalized = _asNormalized(usage)
    resolved_tier = tier or pricingTier(at)
    result = {
        "tier": resolved_tier,
        "currency": "CNY",
        "input_cost": None,
        "cache_read_cost": None,
        "cache_creation_cost": None,
        "output_cost": None,
        "total_cost": None,
        "pricing_missing": pricing is None,
    }
    if pricing is None:
        return result
    scale = float(PRICE_PER_TOKENS)
    input_cost = normalized["input_uncached"] / scale * pricing.input
    cache_read_cost = normalized["cache_read"] / scale * pricing.cache_read
    cache_creation_cost = normalized["cache_creation"] / scale * pricing.cache_creation
    output_cost = normalized["output_tokens"] / scale * pricing.output
    result.update(
        {
            "currency": getattr(pricing, "currency", "CNY") or "CNY",
            "input_cost": round(input_cost, 8),
            "cache_read_cost": round(cache_read_cost, 8),
            "cache_creation_cost": round(cache_creation_cost, 8),
            "output_cost": round(output_cost, 8),
            "total_cost": round(
                input_cost + cache_read_cost + cache_creation_cost + output_cost, 8
            ),
        }
    )
    return result


# ---------------------------------------------------------------- 账本

def _emptyCounters() -> dict:
    return {
        "requests": 0,
        "input_tokens": 0,
        "input_uncached_tokens": 0,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "cost": 0.0,
        "unpriced_requests": 0,
    }


class CostLedger:
    """单会话成本账本：线程安全，每次 record 后落盘。"""

    def __init__(self, session_id: str):
        self.session_id = str(session_id)
        self._lock = threading.RLock()
        self._totals = _emptyCounters()
        self._by_model: dict[str, dict] = {}
        self._by_kind: dict[str, dict] = {}
        self._events: list[dict] = []
        self._last_recorded_at: str | None = None
        self._updated_at: str | None = None
        self._load()

    # -------------------------------------------------- 内部

    def _load(self) -> None:
        path = _ledgerFile(self.session_id)
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            with _lock:
                _STATS["errors"] += 1
            return
        snapshot = data.get("snapshot") or data
        totals = snapshot.get("totals") or {}
        for key in _COUNTER_KEYS:
            if key in totals:
                self._totals[key] = totals[key]
        self._by_model = snapshot.get("by_model") or {}
        self._by_kind = snapshot.get("by_kind") or {}
        self._events = list(data.get("events") or [])
        self._last_recorded_at = snapshot.get("last_recorded_at")
        self._updated_at = snapshot.get("updated_at")

    def record(self, event: dict) -> dict:
        with self._lock:
            self._totals["requests"] += 1
            self._totals["input_tokens"] += int(event.get("input_tokens") or 0)
            self._totals["input_uncached_tokens"] += int(event.get("input_uncached_tokens") or 0)
            self._totals["cache_read_tokens"] += int(event.get("cache_read_tokens") or 0)
            self._totals["cache_creation_tokens"] += int(event.get("cache_creation_tokens") or 0)
            self._totals["output_tokens"] += int(event.get("output_tokens") or 0)
            self._totals["reasoning_tokens"] += int(event.get("reasoning_tokens") or 0)
            if event.get("total_cost") is None:
                self._totals["unpriced_requests"] += 1
            else:
                self._totals["cost"] = round(
                    float(self._totals["cost"]) + float(event["total_cost"]), 8
                )
            self._last_recorded_at = event.get("recorded_at")
            self._updated_at = _nowIso()

            for bucket, key in (
                (self._by_model, str(event.get("model") or "unknown")),
                (self._by_kind, str(event.get("kind") or "chat")),
            ):
                counters = bucket.setdefault(key, _emptyCounters())
                counters["requests"] += 1
                counters["input_tokens"] += int(event.get("input_tokens") or 0)
                counters["input_uncached_tokens"] += int(event.get("input_uncached_tokens") or 0)
                counters["cache_read_tokens"] += int(event.get("cache_read_tokens") or 0)
                counters["cache_creation_tokens"] += int(
                    event.get("cache_creation_tokens") or 0
                )
                counters["output_tokens"] += int(event.get("output_tokens") or 0)
                counters["reasoning_tokens"] += int(event.get("reasoning_tokens") or 0)
                if event.get("total_cost") is None:
                    counters["unpriced_requests"] += 1
                else:
                    counters["cost"] = round(
                        float(counters["cost"]) + float(event["total_cost"]), 8
                    )

            self._events.append(event)
            if len(self._events) > _MAX_EVENTS:
                self._events = self._events[-_MAX_EVENTS:]
            self.save()
            with _lock:
                _STATS["records"] += 1
            return event

    def snapshot(self) -> dict:
        with self._lock:
            by_kind = json.loads(json.dumps(self._by_kind))
            # 两个桶始终出现，前端不用判空
            for kind in ("chat", "count_tokens"):
                by_kind.setdefault(kind, _emptyCounters())
            return {
                "session_id": self.session_id,
                "totals": dict(self._totals),
                "by_model": json.loads(json.dumps(self._by_model)),
                "by_kind": by_kind,
                "last_recorded_at": self._last_recorded_at,
                "updated_at": self._updated_at,
            }

    def save(self) -> None:
        with self._lock:
            payload = {
                "schema_version": 1,
                "snapshot": {
                    "session_id": self.session_id,
                    "totals": self._totals,
                    "by_model": self._by_model,
                    "by_kind": self._by_kind,
                    "last_recorded_at": self._last_recorded_at,
                    "updated_at": self._updated_at,
                },
                "events": self._events,
            }
            path = _ledgerFile(self.session_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            os.replace(tmp, path)


def ownCostLedger(session_id: str) -> CostLedger:
    """每会话一个账本；首次访问时从磁盘恢复。"""
    key = str(session_id)
    with _lock:
        ledger = _ledgers.get(key)
        if ledger is None:
            ledger = CostLedger(key)
            _ledgers[key] = ledger
        return ledger


def recordCostState(session_id: str, usage, *, kind: str = "chat", model=None, at=None) -> dict:
    """记一次真实 API Usage（不接收本地估算）。"""
    _validateUsageInput(usage)
    normalized = _asNormalized(usage)
    resolved_model = model or normalized.get("model")
    pricing = pricingFor(resolved_model, at)
    cost = computePluginTokenCost(normalized, pricing, at=at)
    if pricing is None:
        with _lock:
            _STATS["pricing_missing"] += 1
    event = {
        "recorded_at": _nowIso(),
        "kind": str(kind or "chat"),
        "model": resolved_model,
        "tier": cost["tier"],
        "currency": cost["currency"],
        "input_tokens": normalized["input_tokens"],
        "input_uncached_tokens": normalized["input_uncached"],
        "cache_read_tokens": normalized["cache_read"],
        "cache_creation_tokens": normalized["cache_creation"],
        "output_tokens": normalized["output_tokens"],
        "reasoning_tokens": normalized["reasoning"],
        "input_cost": cost["input_cost"],
        "cache_read_cost": cost["cache_read_cost"],
        "cache_creation_cost": cost["cache_creation_cost"],
        "output_cost": cost["output_cost"],
        "total_cost": cost["total_cost"],
        "pricing_missing": cost["pricing_missing"],
    }
    ownCostLedger(session_id).record(event)
    return event


def globalCostLedger() -> dict:
    """汇总 <home>/cost/*.json 与内存中尚未落盘的部分。"""
    snapshots: dict[str, dict] = {}
    directory = costDir()
    if directory.exists():
        for path in sorted(directory.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                snapshot = data.get("snapshot") or data
                sid = str(snapshot.get("session_id") or path.stem)
                snapshots[sid] = snapshot
            except Exception:
                with _lock:
                    _STATS["errors"] += 1
    with _lock:
        for sid, ledger in _ledgers.items():
            snapshots[sid] = ledger.snapshot()

    totals = _emptyCounters()
    by_model: dict[str, dict] = {}
    by_kind: dict[str, dict] = {}

    def _merge(target: dict, source: dict) -> None:
        for key in _COUNTER_KEYS:
            value = source.get(key)
            if value is None:
                continue
            if key == "cost":
                target[key] = round(float(target[key]) + float(value), 8)
            else:
                target[key] = int(target[key]) + int(value)

    for snapshot in snapshots.values():
        _merge(totals, snapshot.get("totals") or {})
        for source, target in (
            (snapshot.get("by_model") or {}, by_model),
            (snapshot.get("by_kind") or {}, by_kind),
        ):
            for name, counters in source.items():
                _merge(target.setdefault(name, _emptyCounters()), counters)
    return {
        "sessions": len(snapshots),
        "session_ids": sorted(snapshots),
        "totals": totals,
        "by_model": by_model,
        "by_kind": by_kind,
        "generated_at": _nowIso(),
    }


def getCostStats() -> dict:
    with _lock:
        return {
            "records": _STATS["records"],
            "pricing_missing": _STATS["pricing_missing"],
            "errors": _STATS["errors"],
            "sessions": len(_ledgers),
        }


def _resetCostForTests() -> None:
    with _lock:
        _ledgers.clear()
        _STATS["records"] = 0
        _STATS["pricing_missing"] = 0
        _STATS["errors"] = 0
