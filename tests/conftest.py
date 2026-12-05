"""测试夹具：日志根目录指向 tmp_path，任何测试都不写真实 home。"""
import os
import sys
from pathlib import Path

import pytest

# deepeval 的 pytest 插件在导入时会把 .env / .env.local 读进环境。
# 沙箱里以 srt-sandbox 身份跑测试时这些文件不可读（这是预期行为），
# 读失败会中断收集，所以显式关掉：测试自己会注入需要的假密钥。
os.environ.setdefault("DEEPEVAL_DISABLE_DOTENV", "1")
# 必须在任何 ShellRuntime 创建之前（fixture 太晚：server 在 import 时就建好单例）
os.environ.setdefault("BUG_REPAIR_AGENT_SANDBOX", "off")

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
def _isolated_workspace(tmp_path, monkeypatch):
    """工作空间：启动参数逐测试清空，信任缓存/审计缓冲/沙箱适配器复位。

    会话目录也指到临时目录：Workspace 快照与会话消息同目录，
    否则测试会读写仓库里真实的 sessions/。
    """
    import session_store

    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path / "sessions")
    for k in (
        "BUG_REPAIR_AGENT_CWD",
        "BUG_REPAIR_AGENT_ORIGINAL_CWD",
        "BUG_REPAIR_AGENT_RESTRICTED",
        "BUG_REPAIR_AGENT_ADD_DIRS",
        "BUG_REPAIR_AGENT_PERMISSION_MODE",
        "BUG_REPAIR_AGENT_TRUST",
        "BUG_REPAIR_AGENT_BLOCK_READS_OUTSIDE",
        "BUG_REPAIR_AGENT_BLOCK_WRITES_OUTSIDE",
        "BUG_REPAIR_AGENT_RULES_CLI",
        "BUG_REPAIR_AGENT_ALLOW_BYPASS",
    ):
        monkeypatch.delenv(k, raising=False)
    import workspace

    workspace.resetForTests()
    yield
    workspace.resetForTests()


@pytest.fixture(autouse=True)
def _isolated_shell_runtime(monkeypatch):
    """Shell Runtime：清空开关与任务注册表，避免跨用例泄漏后台进程。"""
    for k in (
        "BUG_REPAIR_AGENT_SANDBOX_NODE",
        "BUG_REPAIR_AGENT_SANDBOX_ENTRY",
        "BUG_REPAIR_AGENT_SANDBOX_SCRATCH",
        "BUG_REPAIR_AGENT_SANDBOX_ALLOWED_DOMAINS",
        "BUG_REPAIR_AGENT_SHELL_MAX_MEMORY_MB",
        "BUG_REPAIR_AGENT_SHELL_MAX_PROCESSES",
        "BUG_REPAIR_AGENT_SHELL",
        "BUG_REPAIR_AGENT_SHELL_ENABLED",
        "BUG_REPAIR_AGENT_SHELL_DEFAULT_TIMEOUT_MS",
        "BUG_REPAIR_AGENT_SHELL_MAX_TIMEOUT_MS",
        "BUG_REPAIR_AGENT_SHELL_AUTO_BACKGROUND_TIMEOUT_MS",
        "BUG_REPAIR_AGENT_SHELL_OUTPUT_MAX_CHARS",
    ):
        monkeypatch.delenv(k, raising=False)
    import shell_runtime

    shell_runtime.resetProbeCache()
    shell_runtime.resetForTests()
    yield
    shell_runtime.resetForTests()


@pytest.fixture(autouse=True)
def _isolated_session_runtime():
    """会话运行态是进程内单例：逐测试清空，避免上一轮的停止信号串线。"""
    import session_runtime

    session_runtime.RUNS.resetForTests()
    yield
    session_runtime.RUNS.resetForTests()


@pytest.fixture(autouse=True)
def _isolated_tool_runtime():
    """工具运行时的进程级状态（读状态/锁/历史/暂存/钩子）逐测试复位。"""
    import tool_runtime
    from tool_runtime import auto_classifier

    tool_runtime.resetForTests()
    auto_classifier.resetForTests()
    yield
    tool_runtime.resetForTests()
    auto_classifier.resetForTests()


@pytest.fixture(autouse=True)
def _isolated_subagent_runner():
    """子代理执行器是模块级 provider：不清理会把上一个用例的模型带进下一个。

    后台任务注册表同样逐测试复位：残留的 running 任务会跨用例串线。
    """
    import subagent_runtime
    from subagent_runtime import tasks as subagent_tasks

    subagent_runtime.setRunnerProvider(None)
    subagent_tasks.resetForTests()
    yield
    subagent_runtime.setRunnerProvider(None)
    subagent_tasks.resetForTests()
