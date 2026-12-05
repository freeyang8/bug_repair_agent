"""权限规则层：文本语法、五层来源、合并后写回 PermissionManager。

文本语法（与参考实现一致的最小集）::

    ToolName                 该工具全部
    Bash(npm test)           命令精确匹配（解析时把通配符转义成字面量）
    Bash(npm test:*)         命令前缀匹配（转成 fnmatch 的 "npm test*"）
    Read(//src/**)           相对各工作根（"//" 是"工作根"标记，不参与匹配）
    Edit(~/.config/app.json) 相对 home
    Read(C:/work/app/**)     绝对路径

设计约束：
  - 判定顺序（deny > ask > allow）仍由 PermissionManager 负责，本模块只生产规则
  - 各层取并集；同层内同 tool + pattern 的后写覆盖先写
  - 项目层（projectSettings / localSettings）**只收 ask / deny**：项目给自己扩权是
    提示注入的经典路径，allow 一律忽略并记审计
  - 规则文件不是合法 JSON 时抛 RuleFileError，由启动方决定终止；坏单条只跳过
"""
from __future__ import annotations

import dataclasses
import json
import os
import re
import threading
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from agent_logging import logForDebugging
from workspace.audit import recordWorkspaceAudit
from workspace.config import ENV_RULES_CLI
from workspace.manager import readLocalSettings, readProjectSettings
from workspace.paths import to_posix
from workspace.trust import allowsProjectConfig

from .permissions import PermissionManager, PermissionRule

RULE_SOURCES = ("user", "project", "local", "cli", "session")

# 内置工具的规范名与别名。未知工具的规则保留，不丢：工具将来可能出现。
CANONICAL_TOOLS = (
    "Read",
    "Write",
    "Edit",
    "Bash",
    "Glob",
    "Grep",
    "NotebookEdit",
    "WebFetch",
    "WebSearch",
    "Task",
    "TodoWrite",
    "Skill",
    "REPL",
    "JavaScript",
    "AskUserQuestion",
    "TaskOutput",
    "TaskStop",
    "TaskCreate",
    "TaskList",
    "TaskGet",
    "TaskUpdate",
    "ToolSearch",
    "SendUserMessage",
    "PowerShell",
)
DEFAULT_TOOL_ALIASES = {
    "shell": "Bash",
    "killshell": "TaskStop",
    "killbash": "TaskStop",
}
FILE_TOOLS = {"Read", "Write", "Edit", "Glob", "Grep", "NotebookEdit"}
COMMAND_TOOLS = {"Bash", "PowerShell"}

_TOOL_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_DRIVE_ABSOLUTE = re.compile(r"^[A-Za-z]:/")


class RuleParseError(ValueError):
    """单条规则语法错误：只跳过该条，不影响其余规则。"""

    def __init__(self, text: str, message: str):
        super().__init__(f"{message}: {text!r}")
        self.text = str(text)
        self.message = str(message)


class RuleFileError(Exception):
    """规则文件整体不可用（坏 JSON / 结构不对）：调用方应终止启动。"""

    def __init__(self, path, message: str):
        super().__init__(f"{path}: {message}")
        self.path = str(path)
        self.message = str(message)


# ---------------------------------------------------------------- 语法


def _home() -> Path:
    raw = (os.environ.get("BUG_REPAIR_AGENT_HOME") or "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".bug_repair_agent"


def defaultUserRulesPath(home=None) -> Path:
    return Path(home) / "permissions.json" if home is not None else _home() / "permissions.json"


def resolveCanonicalTool(name: str, aliases: Mapping[str, str] | None = None) -> str:
    """规范名 → 别名 → 未知工具（原样返回）。"""
    key = str(name or "").strip()
    if not key or key == "*":
        return "*"
    table = dict(DEFAULT_TOOL_ALIASES)
    for alias, canonical in (aliases or {}).items():
        table[str(alias).lower()] = str(canonical)
    if key.lower() in table:
        return table[key.lower()]
    for canonical in CANONICAL_TOOLS:
        if key.lower() == canonical.lower():
            return canonical
    return key


def isKnownTool(name: str, aliases: Mapping[str, str] | None = None) -> bool:
    canonical = resolveCanonicalTool(name, aliases)
    return canonical in CANONICAL_TOOLS or canonical == "*"


_ESCAPE = {"*": "[*]", "?": "[?]", "[": "[[]", "]": "[]]"}
_UNESCAPE_TOKENS = (("[[]", "["), ("[]]", "]"), ("[*]", "*"), ("[?]", "?"))


def _escape(text: str) -> str:
    return "".join(_ESCAPE.get(ch, ch) for ch in text)


def _unescape(text: str) -> str:
    out: list[str] = []
    index = 0
    while index < len(text):
        for token, char in _UNESCAPE_TOKENS:
            if text.startswith(token, index):
                out.append(char)
                index += len(token)
                break
        else:
            out.append(text[index])
            index += 1
    return "".join(out)


def _isAbsolute(text: str) -> bool:
    return bool(
        text.startswith("/")
        or text.startswith("\\\\")
        or _DRIVE_ABSOLUTE.match(text)
    )


def _commandPattern(content: str) -> str:
    text = content
    if not text.strip():
        return "*"
    if text.endswith(":*"):
        prefix = text[:-2]
        return _escape(prefix) + "*" if prefix else "*"
    return _escape(text)


def _pathPattern(content: str) -> str:
    text = content.strip().replace("\\", "/")
    if not text:
        return "*"
    if text == "*":
        return "*"
    if text.startswith("//"):
        # "//" 只是"相对工作根"的标记，匹配时用现有的 relative 候选
        return text[2:]
    if text.startswith("~/"):
        return to_posix(Path(text).expanduser())
    if _isAbsolute(text):
        return text
    return text


def _pathText(pattern: str) -> str:
    text = pattern.replace("\\", "/")
    home = to_posix(Path.home()).rstrip("/")
    if home and text.lower().startswith(home.lower() + "/") and os.name == "nt":
        return "~/" + text[len(home) + 1 :]
    if home and text.startswith(home + "/"):
        return "~/" + text[len(home) + 1 :]
    if text.startswith("//"):
        return text
    if _isAbsolute(text):
        return text
    return "//" + text


def _commandText(pattern: str) -> str:
    if pattern == "*":
        return "*"
    if pattern.endswith("*") and not pattern.endswith("[*]"):
        return _unescape(pattern[:-1]) + ":*"
    return _unescape(pattern)


def parseRule(
    text: str,
    *,
    behavior: str = "allow",
    source: str = "config",
) -> PermissionRule:
    """把一条文本规则解析成 PermissionRule。语法错误抛 RuleParseError。"""
    if not isinstance(text, str):
        raise RuleParseError(str(text), "rule must be a string")
    raw = text.strip()
    if not raw:
        raise RuleParseError(text, "rule is empty")

    if "(" in raw:
        if not raw.endswith(")"):
            raise RuleParseError(text, "unbalanced '('")
        head, _, tail = raw.partition("(")
        if ")" in tail[:-1] or "(" in tail[:-1]:
            raise RuleParseError(text, "unbalanced parentheses")
        content = tail[:-1]
        tool_part = head.strip()
    else:
        if ")" in raw:
            raise RuleParseError(text, "unbalanced ')'")
        tool_part = raw
        content = None

    if not _TOOL_NAME.match(tool_part):
        raise RuleParseError(text, "invalid tool name")

    tool = resolveCanonicalTool(tool_part)
    if content is None:
        pattern = "*"
    elif canonical_is_command(tool):
        pattern = _commandPattern(content)
    else:
        pattern = _pathPattern(content)
    return PermissionRule(behavior=behavior, tool=tool, pattern=pattern, source=source)


def canonical_is_command(tool: str) -> bool:
    return tool in COMMAND_TOOLS


def formatRule(rule: PermissionRule) -> str:
    """把规则还原成文本，与 parseRule 互逆（别名会归一成规范名）。"""
    tool = (rule.tool or "*").strip() or "*"
    pattern = (rule.pattern or "*").strip() or "*"
    if tool == "*":
        return "*"
    if pattern == "*":
        return tool
    if canonical_is_command(tool):
        return f"{tool}({_commandText(pattern)})"
    if tool in ("TaskOutput", "TaskStop"):
        return f"{tool}({_unescape(pattern)})"
    if tool in FILE_TOOLS:
        return f"{tool}({_pathText(pattern)})"
    return f"{tool}({pattern})"


def parseRuleList(
    items: Iterable,
    *,
    behavior: str = "allow",
    source: str = "config",
) -> tuple[list[PermissionRule], list[dict]]:
    """逐条解析；坏条跳过并收集错误，不让一条错字毁掉整层规则。"""
    rules: list[PermissionRule] = []
    errors: list[dict] = []
    for item in items or ():
        try:
            rules.append(parseRule(item, behavior=behavior, source=source))
        except RuleParseError as exc:
            errors.append({"text": exc.text, "error": exc.message})
    return rules, errors


def suggestRule(tool_name: str, payload: Mapping | None, context=None) -> tuple[str, ...]:
    """给出"要允许这次调用，应该加哪条规则"的建议；生成不出安全规则就不给。"""
    data = dict(payload or {})
    tool = resolveCanonicalTool(tool_name)
    cwd = getattr(context, "cwd", None) or Path.cwd()

    text = ""
    if tool in COMMAND_TOOLS:
        command = str(data.get("command") or "").strip()
        if not command:
            return ()
        try:
            from shell_runtime import classify

            analysis = classify(command, cwd)
        except Exception:  # noqa: BLE001
            return ()
        # 多段命令（`ls; rm -rf`）没有安全的前缀规则
        if getattr(analysis, "forbidden", None) is not None or len(analysis.segments) != 1:
            return ()
        head = str(analysis.head or "").strip()
        if not head:
            return ()
        text = f"Bash({head}:*)"
    elif tool in FILE_TOOLS:
        value = data.get("file_path")
        if not value:
            return ()
        from workspace.paths import expand_path

        target = to_posix(expand_path(value, cwd))
        text = formatRule(PermissionRule("allow", tool, target))
    elif tool in ("TaskOutput", "TaskStop"):
        text = tool
    elif tool == "Task":
        # 派发子代理没有"路径/命令"可收敛，只能整工具放行或不放行
        text = "Task"
    else:
        return ()

    try:
        parseRule(text)  # 建议本身必须能被语法解析回来
    except RuleParseError:
        return ()
    return (text,)


# ---------------------------------------------------------------- CLI 来源


def cliRulesFromEnv(env: Mapping | None = None) -> list:
    """读取 `BUG_REPAIR_AGENT_RULES_CLI`（JSON 数组），坏 JSON 直接失败。"""
    source = os.environ if env is None else env
    raw = (source.get(ENV_RULES_CLI) or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        raise RuleFileError(ENV_RULES_CLI, f"invalid JSON: {exc}") from exc
    if not isinstance(data, list):
        raise RuleFileError(ENV_RULES_CLI, "must be a JSON array")
    return data


def _readProjectRules(cwd):
    return readProjectSettings(cwd, strict=True)


def _readLocalRules(cwd):
    return readLocalSettings(cwd, strict=True)


# ---------------------------------------------------------------- RuleStore


class RuleStore:
    """五层规则的唯一合并点；`reload()` 是唯一的写回入口。"""

    def __init__(
        self,
        *,
        user_path=None,
        project_reader=None,
        local_reader=None,
        cli_rules: Sequence | None = None,
        manager: PermissionManager | None = None,
        home=None,
    ) -> None:
        self._lock = threading.RLock()
        self.user_path = Path(user_path) if user_path is not None else defaultUserRulesPath(home)
        self._project_reader = project_reader or _readProjectRules
        self._local_reader = local_reader or _readLocalRules
        self._cli_input = list(cli_rules) if cli_rules is not None else None
        self._manager = manager
        self._base: list[PermissionRule] = []
        self._layers: dict[str, list[PermissionRule]] = {name: [] for name in RULE_SOURCES}
        self._session_rules: dict[str, list[PermissionRule]] = {}
        self._stats = {"reloads": 0, "parse_errors": 0, "ignored_project_allow": 0}
        if manager is not None:
            self.attach(manager)

    # ---------------------------------------------------------- 装配

    def attach(self, manager: PermissionManager) -> None:
        """绑定管理器：把构造时传入的规则当作 base 层保留下来。"""
        with self._lock:
            self._manager = manager
            self._base = list(getattr(manager, "rules", []) or [])
            self._apply()

    @property
    def manager(self) -> PermissionManager | None:
        return self._manager

    @property
    def layers(self) -> dict[str, list[PermissionRule]]:
        with self._lock:
            return {name: list(rules) for name, rules in self._layers.items()}

    def describe(self, session_id=None) -> dict:
        with self._lock:
            data = {name: len(self._layers.get(name) or []) for name in RULE_SOURCES}
            key = str(session_id) if session_id is not None else None
            data["session"] = len(self._session_rules.get(key, [])) if key else 0
            return data

    def stats(self) -> dict:
        with self._lock:
            return dict(self._stats)

    # ---------------------------------------------------------- 加载 / 合并

    def validate(self, context=None, *, session_id=None) -> None:
        """dry-run：只解析目标目录的规则文件，不写回 PermissionManager。

        cwd 切换必须先跑这一步：目标项目规则文件损坏时拒绝切换，
        避免"目录已换、规则没换"的半更新状态。
        """
        cwd, trust_status = self._context_values(context)
        self._load_user_file(session_id)
        self._load_settings_layer(
            "project", cwd, trust_status, session_id, path_hint=(".bug_repair_agent", "settings.json")
        )
        self._load_settings_layer(
            "local",
            cwd,
            trust_status,
            session_id,
            path_hint=(".bug_repair_agent", "settings.local.json"),
        )
        self._load_cli(session_id)

    def reload(self, context=None, *, session_id=None) -> dict:
        """重新读取各来源并写回 `PermissionManager.rules`。

        `context` 是 WorkspaceContext（或其替身），只用到 `cwd` 与 `trust_status`。
        规则文件坏 JSON 抛 RuleFileError：清空 deny 规则等于放宽权限，不能静默。
        """
        cwd, trust_status = self._context_values(context)
        user_rules = self._load_user_file(session_id)
        project_rules = self._load_settings_layer(
            "project", cwd, trust_status, session_id, path_hint=(".bug_repair_agent", "settings.json")
        )
        local_rules = self._load_settings_layer(
            "local",
            cwd,
            trust_status,
            session_id,
            path_hint=(".bug_repair_agent", "settings.local.json"),
        )
        cli_rules = self._load_cli(session_id)

        with self._lock:
            self._layers = {
                "user": user_rules,
                "project": project_rules,
                "local": local_rules,
                "cli": cli_rules,
                "session": [],
            }
            self._stats["reloads"] += 1
            self._apply()
            return self._counts()

    def addSessionRule(self, session_id, rule) -> PermissionRule:
        """审批卡片"总是允许 / 总是拒绝"落 session 层；只在该会话生效。"""
        key = str(session_id)
        if isinstance(rule, str):
            parsed = parseRule(rule, behavior="allow", source="session")
        else:
            parsed = rule
        if not isinstance(parsed, PermissionRule):
            raise TypeError("session rule must be a PermissionRule or rule text")
        scoped = dataclasses.replace(
            parsed, source="session", session_id=key
        )
        with self._lock:
            self._session_rules.setdefault(key, []).append(scoped)
            self._apply()
        return scoped

    def sessionRules(self, session_id) -> list[PermissionRule]:
        with self._lock:
            return list(self._session_rules.get(str(session_id), []))

    def clearSession(self, session_id) -> None:
        with self._lock:
            self._session_rules.pop(str(session_id), None)
            self._apply()

    def clear(self) -> None:
        with self._lock:
            self._session_rules.clear()
            self._layers = {name: [] for name in RULE_SOURCES}
            self._apply()

    # ---------------------------------------------------------- 内部：加载

    def _apply(self) -> None:
        if self._manager is None:
            return
        merged = list(self._base)
        for name in ("user", "project", "local", "cli"):
            merged.extend(self._layers.get(name) or [])
        for rules in self._session_rules.values():
            merged.extend(rules)
        self._manager.rules = merged

    def _counts(self) -> dict:
        data = {
            name: len(self._layers.get(name) or []) for name in RULE_SOURCES if name != "session"
        }
        data["session"] = sum(len(rules) for rules in self._session_rules.values())
        return data

    @staticmethod
    def _context_values(context) -> tuple[Path, str]:
        if context is None:
            cwd = Path(os.environ.get("BUG_REPAIR_AGENT_CWD") or os.getcwd())
            from workspace.trust import effectiveTrust

            return Path(cwd), effectiveTrust(cwd)
        cwd = Path(getattr(context, "cwd", None) or os.getcwd())
        trust_status = getattr(context, "trust_status", None) or "unknown"
        return cwd, trust_status

    def _load_user_file(self, session_id) -> list[PermissionRule]:
        path = Path(self.user_path)
        if not path.exists():
            return []
        settings = self._readJson(path)
        return self._rulesFromSettings(
            settings, "user", session_id, path, only_tightening=False
        )

    def _load_settings_layer(
        self, name: str, cwd: Path, trust_status: str, session_id, *, path_hint
    ) -> list[PermissionRule]:
        if not allowsProjectConfig(trust_status):
            return []
        path = Path(cwd) / Path(*path_hint)
        reader = self._project_reader if name == "project" else self._local_reader
        try:
            settings = reader(cwd)
        except ValueError as exc:
            raise RuleFileError(path, f"invalid JSON: {exc}") from exc
        if not isinstance(settings, Mapping):
            return []
        return self._rulesFromSettings(
            settings, name, session_id, path, only_tightening=True
        )

    def _load_cli(self, session_id) -> list[PermissionRule]:
        items = self._cli_input if self._cli_input is not None else cliRulesFromEnv()
        rules: list[PermissionRule] = []
        for item in items or ():
            behavior = "allow"
            text = item
            if isinstance(item, Mapping):
                behavior = str(item.get("behavior") or "allow")
                text = item.get("rule")
            if behavior not in ("allow", "ask", "deny"):
                self._recordError(session_id, str(item), f"unknown behavior: {behavior}")
                continue
            parsed, errors = parseRuleList([text], behavior=behavior, source="cli")
            rules.extend(parsed)
            for error in errors:
                self._recordError(session_id, error["text"], error["error"])
        return self._dedupe(rules)

    def _rulesFromSettings(
        self,
        settings: Mapping,
        source: str,
        session_id,
        path: Path,
        *,
        only_tightening: bool,
    ) -> list[PermissionRule]:
        block = settings.get("permissions")
        if not isinstance(block, Mapping):
            block = settings.get("rules")
        if not isinstance(block, Mapping):
            return []

        rules: list[PermissionRule] = []
        for behavior in ("allow", "ask", "deny"):
            items = block.get(behavior)
            if items is None:
                continue
            if isinstance(items, str):
                items = [items]
            if not isinstance(items, list):
                raise RuleFileError(path, f"permissions.{behavior} must be a list")
            if behavior == "allow" and only_tightening:
                for item in items:
                    self._recordIgnoredAllow(session_id, source, path, item)
                continue
            parsed, errors = parseRuleList(items, behavior=behavior, source=source)
            rules.extend(parsed)
            for error in errors:
                self._recordError(session_id, error["text"], error["error"])
        return self._dedupe(rules)

    @staticmethod
    def _dedupe(rules: Sequence[PermissionRule]) -> list[PermissionRule]:
        """同层同 tool + pattern：后写覆盖先写。"""
        seen: dict[tuple[str, str], int] = {}
        out: list[PermissionRule] = []
        for rule in rules:
            key = ((rule.tool or "*").lower(), rule.pattern or "*")
            if key in seen:
                out[seen[key]] = rule
            else:
                seen[key] = len(out)
                out.append(rule)
        return out

    @staticmethod
    def _readJson(path: Path) -> Mapping:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 - 坏 JSON 必须让启动失败
            raise RuleFileError(path, f"invalid JSON: {exc}") from exc
        if not isinstance(data, Mapping):
            raise RuleFileError(path, "top-level value must be an object")
        return data

    # ---------------------------------------------------------- 内部：审计

    def _recordError(self, session_id, text: str, error: str) -> None:
        with self._lock:
            self._stats["parse_errors"] += 1
        self._audit(
            session_id,
            "rule_parse_error",
            decision="deny",
            reason=error,
            detail=json.dumps({"rule": str(text)[:200]}, ensure_ascii=False),
        )
        logForDebugging(
            f"permission rule parse error: {error}",
            {"level": "warn", "category": "permission"},
            rule=str(text)[:200],
        )

    def _recordIgnoredAllow(self, session_id, source: str, path: Path, item) -> None:
        with self._lock:
            self._stats["ignored_project_allow"] += 1
        self._audit(
            session_id,
            "project_rule_ignored",
            decision="deny",
            reason="project_cannot_grant_permissions",
            requested_path=str(path),
            source=source,
            detail=json.dumps({"rule": str(item)[:200]}, ensure_ascii=False),
        )
        logForDebugging(
            "project permission rule ignored (allow is not accepted from project settings)",
            {"level": "warn", "category": "permission"},
            rule=str(item)[:200],
        )

    @staticmethod
    def _audit(session_id, event: str, **fields) -> None:
        if not session_id:
            return
        try:
            recordWorkspaceAudit(session_id, event, **fields)
        except Exception:
            pass


__all__ = [
    "RULE_SOURCES",
    "CANONICAL_TOOLS",
    "DEFAULT_TOOL_ALIASES",
    "RuleFileError",
    "RuleParseError",
    "RuleStore",
    "cliRulesFromEnv",
    "defaultUserRulesPath",
    "formatRule",
    "isKnownTool",
    "parseRule",
    "parseRuleList",
    "resolveCanonicalTool",
    "suggestRule",
]
