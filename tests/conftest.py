"""测试夹具：日志根目录指向 tmp_path，任何测试都不写真实 home。"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import agent_logging  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    """所有测试把日志根目录指向临时目录，绝不写真实 home。"""
    monkeypatch.setenv("BUG_REPAIR_AGENT_HOME", str(tmp_path / "home"))
    for k in (
        "DEBUG",
        "DEBUG_SDK",
        "CLAUDE_CODE_DEBUG_LOGS_DIR",
        "CLAUDE_CODE_DEBUG_LOG_LEVEL",
        "DISABLE_ERROR_REPORTING",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
        "USER_TYPE",
        "CLAUDE_CODE_DEBUG_LOG_BACKEND",
        "TELEMETRY_SAMPLE_RATE",
    ):
        monkeypatch.delenv(k, raising=False)
    agent_logging.resetForTests()
    yield
    agent_logging.resetForTests()


@pytest.fixture(autouse=True)
def _isolated_token_management(monkeypatch):
    """Token 统计的模块级状态逐测试复位：不串味、不落真实 home。"""
    for k in ("TOKEN_EXACT_METHOD", "TOKEN_EXACT_TIMEOUT_S", "TOKEN_EXACT_MAX_RETRIES"):
        monkeypatch.delenv(k, raising=False)
    import token_management

    token_management.resetForTests()
    yield
    token_management.resetForTests()


@pytest.fixture(autouse=True)
def _isolated_compaction(monkeypatch):
    """压缩机制的模块级状态与开关逐测试复位。"""
    for k in (
        "COMPACT_AUTO",
        "COMPACT_WINDOW_OVERRIDE",
        "COMPACT_KEEP_RECENT_TOKENS",
        "COMPACT_EARLIER_MESSAGES_MODE",
        "COMPACT_MICROCOMPACT",
        "MICROCOMPACT_KEEP_RECENT",
    ):
        monkeypatch.delenv(k, raising=False)
    import compaction

    compaction.resetForTests()
    yield
    compaction.resetForTests()


@pytest.fixture(autouse=True)
def _isolated_tool_runtime():
    """工具运行时的进程级状态（读状态/锁/历史/暂存/钩子）逐测试复位。"""
    import tool_runtime

    tool_runtime.resetForTests()
    yield
    tool_runtime.resetForTests()
