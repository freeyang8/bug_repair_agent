"""Token 统计与上下文占用管理。

与 agent_logging 完全分离：本包只通过 logForDebugging / logError 写日志，
不碰 Transcript / Debug Log / Error Log 的存储与写入机制。

两套独立统计：
  - 上下文占用：本地估算 + API Usage 锚点（估算模式）或差分计数（精确模式）
  - 计费：只认 API Usage，本地估算结果**从不**进入成本账本

规范里的压缩名（Fb/kM/nie/Tf/dIn/Can/GFr/qFr/qmo/ead）原样保留，另导出语义别名。
"""
from .models import (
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
from .estimate import (
    IMAGE_TOKENS,
    NON_TEXT_BLOCK_TOKENS,
    Fb,
    Tf,
    bytesPerTokenForModel,
    dIn,
    estimateContent,
    estimateMessages,
    estimateNewMessages,
    estimateText,
    kM,
    nie,
)
from .usage import (
    UsageAnchor,
    anchorFromMessage,
    findLastUsageAnchor,
    hasUsage,
    normalizeUsage,
)
from .cost import (
    CostLedger,
    computePluginTokenCost,
    getCostStats,
    globalCostLedger,
    ownCostLedger,
    recordCostState,
)
from .count_tokens import (
    STRIP_KEYS,
    Can,
    GFr,
    configureExactCounter,
    countTokensExact,
    differentialCount,
    dispatchCountTokens,
    getCountStats,
    qFr,
    stripForCount,
    toAnthropicMessages,
    toAnthropicTools,
)
from .context_usage import (
    CATEGORY_NAMES,
    buildContextUsage,
    collectContextData,
    computeContextLedger,
    configureContextSources,
    ead,
    mapContextUsage,
    qmo,
    setAnchorProvider,
    shouldAutocompact,
    usageFromMessages,
)
from .tracking import (
    UsageAnchorHandler,
    clearAnchor,
    configureTokenManagement,
    getAnchor,
    getTrackingStats,
)

__all__ = [
    # models
    "MODEL_ALIASES",
    "MODEL_TABLE",
    "PRICE_PER_TOKENS",
    "ModelInfo",
    "Pricing",
    "canonicalModelName",
    "contextWindowFor",
    "maxOutputFor",
    "pricingFor",
    "pricingTier",
    "resolveModel",
    # estimate
    "IMAGE_TOKENS",
    "NON_TEXT_BLOCK_TOKENS",
    "Fb",
    "Tf",
    "bytesPerTokenForModel",
    "dIn",
    "estimateContent",
    "estimateMessages",
    "estimateNewMessages",
    "estimateText",
    "kM",
    "nie",
    # usage
    "UsageAnchor",
    "anchorFromMessage",
    "findLastUsageAnchor",
    "hasUsage",
    "normalizeUsage",
    # cost
    "CostLedger",
    "computePluginTokenCost",
    "getCostStats",
    "globalCostLedger",
    "ownCostLedger",
    "recordCostState",
    # count_tokens
    "STRIP_KEYS",
    "Can",
    "GFr",
    "configureExactCounter",
    "countTokensExact",
    "differentialCount",
    "dispatchCountTokens",
    "getCountStats",
    "qFr",
    "stripForCount",
    "toAnthropicMessages",
    "toAnthropicTools",
    # context_usage
    "CATEGORY_NAMES",
    "buildContextUsage",
    "collectContextData",
    "computeContextLedger",
    "configureContextSources",
    "ead",
    "mapContextUsage",
    "qmo",
    "setAnchorProvider",
    "shouldAutocompact",
    "usageFromMessages",
    # tracking
    "UsageAnchorHandler",
    "clearAnchor",
    "configureTokenManagement",
    "getAnchor",
    "getTrackingStats",
    # tests
    "resetForTests",
]


def resetForTests() -> None:
    """复位所有模块级状态（仅测试用）。幂等、不抛异常。"""
    for reset in (
        _resetContext,
        _resetCost,
        _resetCount,
        _resetTracking,
    ):
        try:
            reset()
        except Exception:
            pass


def _resetContext() -> None:
    from .context_usage import _resetContextForTests

    _resetContextForTests()


def _resetCost() -> None:
    from .cost import _resetCostForTests

    _resetCostForTests()


def _resetCount() -> None:
    from .count_tokens import _resetCountForTests

    _resetCountForTests()


def _resetTracking() -> None:
    from .tracking import _resetTrackingForTests

    _resetTrackingForTests()
