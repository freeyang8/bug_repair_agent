"""工具运行时的核心类型：定义、上下文、校验/权限/执行结果。"""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

PERMISSION_MODES = ("default", "acceptEdits", "plan", "dontAsk", "auto", "bypassPermissions")
BACKGROUNDING_MODES = ("never", "self", "detach")
SOURCES = ("builtin", "mcp", "plugin", "agent")
PERMISSION_BEHAVIORS = ("allow", "ask", "deny")


@dataclass
class ToolContext:
    """一次工具执行所处的环境（不是全局单例）。

    cwd / additional_working_directories / restricted 由 Workspace 提供；
    block_* 是"工作目录外读写"的会话级开关，和 restricted 独立生效。
    """

    cwd: Path
    additional_working_directories: tuple[Path, ...] = ()
    permission_mode: str = "acceptEdits"
    restricted: bool = False
    session_id: str | None = None
    turn_id: str | None = None
    # 子代理嵌套深度：0 = 主代理。context 是唯一随调用链传播且 replace() 可复制的机制，
    # 所以深度放在这里，而不是另开全局状态。
    subagent_depth: int = 0
    features: frozenset[str] = frozenset()
    saves_text_as_sent: bool = False
    original_cwd: Path | None = None
    trust_status: str = "unknown"
    block_reads_outside: bool = False
    block_writes_outside: bool = False
    workspace: Any = None
    workspace_id: str = ""
    sandbox_mode: str = "workspace-write"
    extra_writable_roots: tuple[Path, ...] = ()

    def __post_init__(self) -> None:
        self.cwd = Path(self.cwd).expanduser().absolute()
        self.additional_working_directories = tuple(
            Path(item).expanduser().absolute() for item in self.additional_working_directories
        )
        if self.original_cwd is not None:
            self.original_cwd = Path(self.original_cwd).expanduser().absolute()
        if self.permission_mode not in PERMISSION_MODES:
            raise ValueError(f"unknown permission mode: {self.permission_mode!r}")
        self.extra_writable_roots = tuple(
            Path(item).expanduser().absolute() for item in self.extra_writable_roots
        )

    def roots(self) -> tuple[Path, ...]:
        return (self.cwd, *self.additional_working_directories)

    def write_roots(self) -> tuple[Path, ...]:
        """写边界 = 工作根 + 运行时额外写根。"""
        return (*self.roots(), *self.extra_writable_roots)

    @property
    def is_plan_mode(self) -> bool:
        return self.permission_mode == "plan"

    def replace(self, **changes) -> "ToolContext":
        return dataclasses.replace(self, **changes)


@dataclass(frozen=True)
class ToolUse:
    id: str
    name: str
    input: dict
    type: str = "tool_use"

    def to_dict(self) -> dict:
        return {"type": self.type, "id": self.id, "name": self.name, "input": dict(self.input)}


@dataclass
class ValidationResult:
    ok: bool = True
    error_code: str | None = None
    message: str | None = None
    details: dict = field(default_factory=dict)

    @classmethod
    def success(cls) -> "ValidationResult":
        return cls(ok=True)

    @classmethod
    def failure(cls, code: str, message: str, **details) -> "ValidationResult":
        return cls(ok=False, error_code=code, message=message, details=details)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "error_code": self.error_code,
            "message": self.message,
            "details": self.details,
        }


@dataclass
class PermissionResult:
    behavior: str = "allow"
    message: str | None = None
    updated_input: dict | None = None
    reason: str | None = None
    rule: str | None = None
    suggestions: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.behavior not in PERMISSION_BEHAVIORS:
            raise ValueError(f"unknown permission behavior: {self.behavior!r}")

    @property
    def allowed(self) -> bool:
        return self.behavior == "allow"

    @property
    def needs_approval(self) -> bool:
        return self.behavior == "ask"

    @property
    def denied(self) -> bool:
        return self.behavior == "deny"

    @classmethod
    def allow(cls, *, reason=None, updated_input=None) -> "PermissionResult":
        return cls("allow", reason=reason, updated_input=updated_input)

    @classmethod
    def ask(
        cls, message: str, *, reason=None, suggestions: Sequence[str] = ()
    ) -> "PermissionResult":
        return cls("ask", message=message, reason=reason, suggestions=tuple(suggestions))

    @classmethod
    def deny(
        cls,
        message: str,
        *,
        reason=None,
        rule=None,
        suggestions: Sequence[str] = (),
    ) -> "PermissionResult":
        return cls(
            "deny",
            message=message,
            reason=reason,
            rule=rule,
            suggestions=tuple(suggestions),
        )


@dataclass
class ToolResult:
    data: dict = field(default_factory=dict)
    is_error: bool = False
    error_code: str | None = None
    message: str | None = None
    meta: dict = field(default_factory=dict)

    @classmethod
    def ok(cls, data: dict | None = None, **meta) -> "ToolResult":
        return cls(data=dict(data or {}), meta=meta)

    @classmethod
    def error(cls, code: str, message: str, *, data: dict | None = None) -> "ToolResult":
        return cls(
            data=dict(data or {}),
            is_error=True,
            error_code=code,
            message=str(message),
        )


@dataclass
class LoadedSchema:
    description: str
    prompt: str | None
    input_schema: dict
    output_schema: dict | None


@dataclass
class ToolDefinition:
    """统一工具注册结构。所有内置工具必须用同一套字段注册。"""

    registry_tool_id: str
    name: str
    create: Callable[[ToolContext], "ToolInstance"]

    description: str | Callable[[], Any] = ""
    prompt: str | Callable[[], Any] | None = None
    input_schema: dict | Callable[[], Any] = field(default_factory=dict)
    output_schema: dict | Callable[[], Any] | None = None

    aliases: tuple[str, ...] = ()
    source: str = "builtin"
    namespace: str = "builtin"
    rule_content_field: str = "file_path"
    search_hint: str = ""

    is_enabled: Callable[[ToolContext], Any] = lambda context: True
    is_read_only: Callable[[dict | None], bool] = lambda payload=None: False
    is_concurrency_safe: Callable[[dict | None], bool] = lambda payload=None: False

    max_result_size_chars: float = 100_000
    backgrounding: str = "never"
    remote_execution: bool = False
    deciding_input_fields: tuple[str, ...] = ()
    strict: bool = True
    priority: int = 100

    get_path: Callable[[dict, ToolContext], str | None] | None = None
    prepare_permission_matcher: Callable[[dict], dict] | None = None
    backfill_observable_input: Callable[[dict], dict] | None = None

    _cache: dict = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.source not in SOURCES:
            raise ValueError(f"unknown tool source: {self.source!r}")
        if self.backgrounding not in BACKGROUNDING_MODES:
            raise ValueError(f"unknown backgrounding mode: {self.backgrounding!r}")
        if not self.registry_tool_id or not self.name:
            raise ValueError("tool requires registry_tool_id and name")

    def clear_cache(self) -> None:
        self._cache.clear()

    def path_for(self, payload: dict, context: ToolContext) -> str | None:
        """返回绝对路径：权限规则必须匹配真实目标，不能拿相对路径去比。"""
        if self.get_path is not None:
            value = self.get_path(payload, context)
        else:
            value = (payload or {}).get(self.rule_content_field)
        if not value:
            return None
        from .paths import expand_path

        return str(expand_path(value, context.cwd))

    def observable_input(self, payload: dict, context: ToolContext) -> dict:
        data = dict(payload or {})
        if self.backfill_observable_input is not None:
            data = self.backfill_observable_input(data)
        if self.rule_content_field and self.rule_content_field in data:
            candidate = data[self.rule_content_field]
            if isinstance(candidate, str) and candidate:
                from .paths import expand_path

                data[self.rule_content_field] = str(expand_path(candidate, context.cwd))
        return data


class ToolInstance(Protocol):
    """create(context) 返回的实例：校验、权限、执行、结果映射。"""

    definition: ToolDefinition

    def validate_input(self, payload: dict, context: ToolContext) -> ValidationResult: ...

    def check_permissions(
        self, payload: dict, context: ToolContext, tool_use: ToolUse
    ) -> PermissionResult: ...

    def call(self, payload: dict, context: ToolContext, parent_message=None) -> ToolResult: ...

    def map_result(
        self, result: ToolResult, payload: dict, tool_use: ToolUse, context: ToolContext
    ) -> list[dict]: ...


@dataclass
class ToolReference:
    name: str
    registry_tool_id: str
    description: str = ""
    type: str = "tool_reference"

    def to_dict(self) -> dict:
        data = {"type": self.type, "name": self.name, "registry_tool_id": self.registry_tool_id}
        if self.description:
            data["description"] = self.description
        return data


@dataclass
class SearchResult:
    query: str
    references: list[ToolReference] = field(default_factory=list)
    total: int = 0
    truncated: bool = False
    chars: int = 0
    disabled_matches: int = 0

    def to_dict(self) -> dict:
        return {
            "query": self.query,
            "references": [item.to_dict() for item in self.references],
            "total": self.total,
            "truncated": self.truncated,
            "chars": self.chars,
        }


@dataclass
class ExposureResult:
    definitions: list[ToolDefinition] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    chars: int = 0
    budget_chars: int = 0

    @property
    def names(self) -> list[str]:
        return [definition.name for definition in self.definitions]
