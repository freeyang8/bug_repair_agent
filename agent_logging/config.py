"""日志系统配置：路径、环境变量、CLI 开关、日志级别。

import 时不做任何 IO、不创建目录；所有取值都按调用时刻读环境变量，
这样 1) 测试可以 monkeypatch 环境变量，2) run.py 解析完参数后再 applyCliFlags 也生效。
"""
import hashlib
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

LOG_HOME_DEFAULT: Path = Path.home() / ".bug_repair_agent"
PROJECT_ROOT: Path = Path(__file__).resolve().parent.parent
TRANSCRIPT_SCHEMA_VERSION = "1"

LEVELS = ("verbose", "debug", "info", "warn", "error")
LEVEL_ORDER = {name: index for index, name in enumerate(LEVELS)}  # verbose < debug < info < warn < error
DEFAULT_DEBUG_LEVEL = "debug"

_TRUTHY = {"1", "true", "yes", "on"}
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_THIRD_PARTY_ENV = (
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
)
_THIRD_PARTY_PROVIDERS = ("bedrock", "vertex", "foundry", "aws", "google", "mantle")

_cli = {
    "debug": None,           # True / 过滤字符串 / None
    "debug_to_stderr": False,
    "debug_file": None,
    "hard_fail": False,
}
_process_run_id: str | None = None
_invalid_level_warned = False


# ---------------------------------------------------------------- 路径

def logHome() -> Path:
    raw = (os.environ.get("BUG_REPAIR_AGENT_HOME") or "").strip()
    return Path(raw).expanduser() if raw else LOG_HOME_DEFAULT


def sanitizeCwd(path) -> str:
    return re.sub(r"[^a-zA-Z0-9]", "-", str(path))


def projectsDir() -> Path:
    return logHome() / "projects" / sanitizeCwd(PROJECT_ROOT)


def _safeSessionName(session_id) -> str:
    sid = str(session_id)
    if _SAFE_NAME.match(sid):
        return sid
    return "s-" + hashlib.sha1(sid.encode("utf-8")).hexdigest()[:16]


def transcriptPath(session_id) -> Path:
    return projectsDir() / f"{_safeSessionName(session_id)}.jsonl"


def debugLogsDir() -> Path:
    raw = (os.environ.get("CLAUDE_CODE_DEBUG_LOGS_DIR") or "").strip()
    return Path(raw).expanduser() if raw else logHome() / "debug"


def telemetryDir() -> Path:
    return logHome() / "telemetry"


# ---------------------------------------------------------------- 小工具

def truthy(value) -> bool:
    if value is None:
        return False
    return str(value).strip().lower() in _TRUTHY


def nowIso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def getProcessRunId() -> str:
    global _process_run_id
    if _process_run_id is None:
        _process_run_id = uuid.uuid4().hex
    return _process_run_id


# ---------------------------------------------------------------- 开关

def isAnt() -> bool:
    return os.environ.get("USER_TYPE") == "ant"


def applyCliFlags(*, debug=None, debug_to_stderr=False, debug_file=None, hard_fail=False) -> None:
    _cli["debug"] = debug
    _cli["debug_to_stderr"] = bool(debug_to_stderr)
    _cli["debug_file"] = str(debug_file) if debug_file else None
    _cli["hard_fail"] = bool(hard_fail)


def debugFileOverride() -> Path | None:
    raw = _cli["debug_file"]
    return Path(raw).expanduser() if raw else None


def debugToStderr() -> bool:
    return bool(_cli["debug_to_stderr"])


def _envDebug() -> tuple[bool, str | None]:
    raw = (os.environ.get("DEBUG") or "").strip()
    if not raw:
        return False, None
    if raw.lower() in _TRUTHY:
        return True, None
    return True, raw  # DEBUG=api 这类值是过滤器


def isDebugMode() -> bool:
    env_on, _ = _envDebug()
    if isAnt() or _cli["debug"] or _cli["debug_to_stderr"] or env_on:
        return True
    return bool((os.environ.get("DEBUG_SDK") or "").strip())


def debugFilter() -> str | None:
    value = _cli["debug"]
    if isinstance(value, str) and value.strip():
        return value.strip()
    _, env_filter = _envDebug()
    return env_filter


def debugLevel() -> str:
    global _invalid_level_warned
    raw = (os.environ.get("CLAUDE_CODE_DEBUG_LOG_LEVEL") or "").strip().lower()
    if not raw:
        return DEFAULT_DEBUG_LEVEL
    if raw in LEVEL_ORDER:
        return raw
    if not _invalid_level_warned:
        _invalid_level_warned = True
        try:
            print(
                f"[agentlog] invalid CLAUDE_CODE_DEBUG_LOG_LEVEL={raw!r}, fallback to {DEFAULT_DEBUG_LEVEL}",
                file=sys.stderr,
            )
        except Exception:
            pass
    return DEFAULT_DEBUG_LEVEL


def shouldLog(level="debug") -> bool:
    if not isDebugMode():
        return False
    name = str(level or "debug").strip().lower()
    if name not in LEVEL_ORDER:
        name = "debug"
    return LEVEL_ORDER[name] >= LEVEL_ORDER[debugLevel()]


def isHardFail() -> bool:
    return bool(_cli["hard_fail"])


def setHardFail(enabled: bool) -> None:
    _cli["hard_fail"] = bool(enabled)


def isThirdPartyCloud(model_name=None) -> bool:
    for key in _THIRD_PARTY_ENV:
        if truthy(os.environ.get(key)):
            return True
    if not model_name:
        return False
    text = str(model_name).strip().lower()
    provider = text.split(":", 1)[0]
    if provider in _THIRD_PARTY_PROVIDERS:
        return True
    return any(text.startswith(name) for name in _THIRD_PARTY_PROVIDERS)


def shouldReportErrors() -> bool:
    if truthy(os.environ.get("DISABLE_ERROR_REPORTING")):
        return False
    if truthy(os.environ.get("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC")):
        return False
    if isThirdPartyCloud():
        return False
    return True


def debugBackendName() -> str:
    raw = (os.environ.get("CLAUDE_CODE_DEBUG_LOG_BACKEND") or "").strip()
    return "storageV5" if raw.lower() == "storagev5" else "file"


# ---------------------------------------------------------------- 测试辅助

def snapshotConfig() -> dict:
    return {
        "home": str(logHome()),
        "projects_dir": str(projectsDir()),
        "debug_dir": str(debugLogsDir()),
        "telemetry_dir": str(telemetryDir()),
        "debug_mode": isDebugMode(),
        "debug_filter": debugFilter(),
        "debug_level": debugLevel(),
        "hard_fail": isHardFail(),
        "backend": debugBackendName(),
        "report_errors": shouldReportErrors(),
        "process_run_id": getProcessRunId(),
    }


def _resetConfigForTests() -> None:
    global _process_run_id, _invalid_level_warned
    _cli["debug"] = None
    _cli["debug_to_stderr"] = False
    _cli["debug_file"] = None
    _cli["hard_fail"] = False
    _process_run_id = None
    _invalid_level_warned = False
