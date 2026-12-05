"""Tool Runtime：工具管理机制与具体工具实现分离。

Tool Registry / Discovery / Dispatcher / Result Manager 是公共基础设施；
Read / Write / Edit 只负责各自的文件操作，服从同一套路径与权限体系。
其中 Read 走独立读取路径，Write 与 Edit 共用同一个写入事务。
"""
from .agent_bridge import DispatcherTool, args_model_from_schema, build_runtime_tools
from .approval import ApprovalBroker, ApprovalError, PendingApproval
from .auto_classifier import (
    AutoClassifier,
    AutoClassifierError,
    AutoVerdict,
    ModelAutoClassifier,
    NullAutoClassifier,
    configureAutoClassifier,
    getAutoClassifier,
)
from .builtin import (
    BASH_TOOL_ID,
    EDIT_TOOL_ID,
    READ_TOOL_ID,
    TASK_OUTPUT_TOOL_ID,
    TASK_STOP_TOOL_ID,
    TASK_TOOL_ID,
    WRITE_TOOL_ID,
    build_builtin_definitions,
    build_edit_definition,
    build_read_definition,
    build_shell_definitions,
    build_task_tool_definition,
    build_write_definition,
)
from .discovery import ToolDiscovery
from .dispatcher import ExecutionRecord, ToolDispatcher
from .errors import (
    AmbiguousMatchError,
    BinaryFileError,
    ExecutionError,
    PermissionDenied,
    PermissionRequired,
    SchemaLoadError,
    StaleFileError,
    StringNotFoundError,
    ToolDisabled,
    ToolError,
    ToolNotFound,
    ValidationError,
)
from .filestate import (
    FileHistory,
    FileLockManager,
    FileReadRecord,
    ReadFileState,
    file_history,
    file_locks,
    read_file_state,
)
from .hooks import (
    HookManager,
    PermissionRequestOutcome,
    PostToolBatchOutcome,
    PostToolUseOutcome,
    PreToolUseOutcome,
    hooks,
)
from .lazy import load_schema, resolve_field, validate_against_schema
from .paths import (
    canonical_path,
    display_path,
    escapes_working_directory,
    expand_path,
    is_within,
    path_spellings,
    relative_to_roots,
)
from .permissions import ContentVerdict, PermissionManager, PermissionRule
from .registry import ToolRegistry
from .results import ResultManager, ToolResultBlock, blocks_to_text
from .rule_store import (
    RULE_SOURCES,
    RuleFileError,
    RuleParseError,
    RuleStore,
    cliRulesFromEnv,
    formatRule,
    parseRule,
    parseRuleList,
    resolveCanonicalTool,
)
from .runtime import ToolRuntime, build_default_runtime
from .types import (
    PERMISSION_MODES,
    ExposureResult,
    LoadedSchema,
    PermissionResult,
    SearchResult,
    ToolContext,
    ToolDefinition,
    ToolReference,
    ToolResult,
    ToolUse,
    ValidationResult,
)
from .write_txn import (
    StagingArea,
    WriteOutcome,
    atomic_write,
    decode_bytes,
    make_structured_patch,
    read_text_file,
    set_lsp_notifier,
    staging_area,
    write_transaction,
)

__all__ = [
    # 类型
    "PERMISSION_MODES",
    "ExposureResult",
    "LoadedSchema",
    "PermissionResult",
    "SearchResult",
    "ToolContext",
    "ToolDefinition",
    "ToolReference",
    "ToolResult",
    "ToolUse",
    "ValidationResult",
    # 错误
    "AmbiguousMatchError",
    "BinaryFileError",
    "ExecutionError",
    "PermissionDenied",
    "PermissionRequired",
    "SchemaLoadError",
    "StaleFileError",
    "StringNotFoundError",
    "ToolDisabled",
    "ToolError",
    "ToolNotFound",
    "ValidationError",
    # 注册表 / 发现
    "ToolRegistry",
    "ToolDiscovery",
    "load_schema",
    "resolve_field",
    "validate_against_schema",
    # 调度 / 结果
    "ToolDispatcher",
    "ExecutionRecord",
    "ResultManager",
    "ToolResultBlock",
    "blocks_to_text",
    # 权限 / 路径 / 状态
    "PermissionManager",
    "PermissionRule",
    "ContentVerdict",
    # 审批通道
    "ApprovalBroker",
    "ApprovalError",
    "PendingApproval",
    # auto 模式
    "AutoClassifier",
    "AutoClassifierError",
    "AutoVerdict",
    "ModelAutoClassifier",
    "NullAutoClassifier",
    "configureAutoClassifier",
    "getAutoClassifier",
    # 权限规则层
    "RULE_SOURCES",
    "RuleFileError",
    "RuleParseError",
    "RuleStore",
    "cliRulesFromEnv",
    "formatRule",
    "parseRule",
    "parseRuleList",
    "resolveCanonicalTool",
    "expand_path",
    "canonical_path",
    "path_spellings",
    "is_within",
    "escapes_working_directory",
    "relative_to_roots",
    "display_path",
    "read_file_state",
    "ReadFileState",
    "FileReadRecord",
    "file_locks",
    "FileLockManager",
    "file_history",
    "FileHistory",
    # 钩子
    "HookManager",
    "hooks",
    "PreToolUseOutcome",
    "PostToolUseOutcome",
    "PostToolBatchOutcome",
    "PermissionRequestOutcome",
    # 写事务
    "write_transaction",
    "WriteOutcome",
    "atomic_write",
    "decode_bytes",
    "make_structured_patch",
    "read_text_file",
    "staging_area",
    "StagingArea",
    "set_lsp_notifier",
    # 运行时
    "ToolRuntime",
    "build_default_runtime",
    # LangChain 适配
    "DispatcherTool",
    "build_runtime_tools",
    "args_model_from_schema",
    # 内置工具
    "BASH_TOOL_ID",
    "TASK_OUTPUT_TOOL_ID",
    "TASK_STOP_TOOL_ID",
    "TASK_TOOL_ID",
    "READ_TOOL_ID",
    "WRITE_TOOL_ID",
    "EDIT_TOOL_ID",
    "build_builtin_definitions",
    "build_read_definition",
    "build_write_definition",
    "build_edit_definition",
    "build_shell_definitions",
    "build_task_tool_definition",
    # 测试辅助
    "resetForTests",
]


def resetForTests() -> None:
    """复位进程级状态：读状态、锁、历史、暂存、钩子、记录。"""
    from .hooks import hooks as default_hooks

    read_file_state.clear()
    file_locks.clear()
    file_history.clear()
    staging_area.clear()
    default_hooks.clear()
    try:
        import shell_runtime

        shell_runtime.resetForTests()
    except Exception:
        pass
