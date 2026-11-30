"""压缩包收口：导出面、两个"不许改"的文件、HTTP 路由。"""
from pathlib import Path

import compaction

ROOT = Path(__file__).resolve().parent.parent

SPEC_NAMES = [
    "autoCompactWindow",
    "O_s",
    "Udt",
    "x9n",
    "_4n",
    "RM",
    "l4n",
    "Eas",
    "vas",
    "Ihe",
    "compactToolPolicy",
    "AWe",
    "mOi",
    "bee",
    "Whe",
    "A9n",
    "compactionApiAttemptsLeft",
    "kOi",
    "bJ",
    "qho",
    "R9n",
    "m9n",
    "VWe",
    "G4n",
    "Cfo",
    "Ysl",
    "FRi",
    "persist",
    "replaceToolResults",
    "HRi",
    "beforeTurn",
    "status",
    "hint",
    "configureCompaction",
    "CompactionError",
    "BlockedError",
    "AbortSignal",
    "restoreToolResult",
    "maybeMicrocompact",
    "registerPreCompactHook",
    "clearPreCompactHooks",
    "validatePreservedGraph",
    "computeMessagesToKeep",
    "resetForTests",
]


def test_exports_complete():
    for name in SPEC_NAMES:
        assert hasattr(compaction, name), name


def test_no_duplicate_shadowing_of_submodules():
    import types

    for name in ("access", "config", "errors", "prompts", "hooks", "summary", "boundary", "compact", "micro"):
        value = getattr(compaction, name)
        assert isinstance(value, types.ModuleType), name


def test_agent_loop_and_session_store_untouched():
    for filename in ("agent_loop.py", "session_store.py"):
        source = (ROOT / filename).read_text(encoding="utf-8")
        assert "compaction" not in source


def test_server_routes():
    import server

    paths = {route.path for route in server.api.routes}
    assert "/compact/{session_id}" in paths
    assert "/compact/{session_id}/hint" in paths
    assert "/compact/{session_id}/restore/{tool_use_id}" in paths


def test_reset_is_idempotent():
    compaction.resetForTests()
    compaction.resetForTests()
    assert compaction.Cfo == 20000
    assert compaction.bee == 3
