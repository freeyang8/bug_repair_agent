"""Workspace：Agent 运行时的工作空间基础设施。

职责边界（互不替代）：
  - WorkspaceManager 定义"当前可以工作的目录范围"
  - PathResolver（paths.py）确定"用户给的路径真正指向哪里"
  - BoundaryChecker（boundary.py）判断"在不在范围内、是不是敏感路径"
  - PermissionManager（tool_runtime）决定"这次操作是否被授权"
  - 工具自身校验具体文件操作是否合法；OS Sandbox 在系统层兜底

ToolContext 只是一次调用手上的副本；权威状态永远在 WorkspaceManager。
"""
from .audit import (
    auditPath,
    getAuditStats,
    readWorkspaceAudit,
    recordWorkspaceAudit,
)
from .boundary import (
    DEFAULT_SENSITIVE_PATTERNS,
    BoundaryResult,
    checkBoundary,
    dynamicSensitivePatterns,
    matchesSensitive,
    sensitiveReason,
)
from .browse import MAX_DIRECTORIES, browseRoots, directoryListing
from .config import bypassAllowed, defaultsFromEnv, envList, truthy
from .errors import WorkspaceError
from .files import (
    MAX_FILE_BYTES,
    MAX_LIST_ENTRIES,
    MAX_PREVIEW_BYTES,
    MAX_SEARCH_RESULTS,
    downloadTarget,
    listDirectory,
    readText,
    search,
    statFile,
    tree as workspaceTree,
    workspaceRoot,
)
from .registry import (
    WorkspaceActiveSessionError,
    WorkspaceRecord,
    WorkspaceRegistry,
    WorkspaceUnknownSessionError,
)
from .context import (
    DIRECTORY_SOURCES,
    SANDBOX_MODES,
    TRUST_STATUSES,
    WorkspaceContext,
    WorkspaceDirectoryEntry,
    WorkspacePermissions,
    directory_entry,
)
from .manager import (
    LOCAL_SETTINGS_PATH,
    PROJECT_SETTINGS_PATH,
    WorkspaceDefaults,
    WorkspaceManager,
    readLocalSettings,
    readProjectSettings,
)
from .paths import (
    canonical_for_write,
    canonical_path,
    containing_root,
    display_path,
    escapes_working_directory,
    expand_path,
    is_leaf_symlink,
    is_unc_path,
    is_within,
    nearest_existing_ancestor,
    normalize_for_match,
    path_spellings,
    relative_to_roots,
    spellings_contained,
)
from .sandbox import (
    NullSandbox,
    SandboxCapabilities,
    SandboxViolation,
    capabilities as sandboxCapabilities,
    checkAccess as checkSandbox,
    sandboxPlan,
    setSandbox,
)
from .trust import (
    DEFAULT_STATUS,
    allowsProjectConfig,
    effectiveTrust,
    getTrust,
    setTrust,
    trustFile,
)

__all__ = [
    # context
    "DIRECTORY_SOURCES",
    "SANDBOX_MODES",
    "TRUST_STATUSES",
    "WorkspaceContext",
    "WorkspaceDirectoryEntry",
    "WorkspacePermissions",
    "directory_entry",
    # manager / registry
    "LOCAL_SETTINGS_PATH",
    "PROJECT_SETTINGS_PATH",
    "WorkspaceActiveSessionError",
    "WorkspaceDefaults",
    "WorkspaceError",
    "WorkspaceManager",
    "WorkspaceRecord",
    "WorkspaceRegistry",
    "WorkspaceUnknownSessionError",
    "readLocalSettings",
    "readProjectSettings",
    # paths
    "canonical_for_write",
    "canonical_path",
    "containing_root",
    "display_path",
    "escapes_working_directory",
    "expand_path",
    "is_leaf_symlink",
    "is_unc_path",
    "is_within",
    "nearest_existing_ancestor",
    "normalize_for_match",
    "path_spellings",
    "relative_to_roots",
    "spellings_contained",
    # boundary
    "DEFAULT_SENSITIVE_PATTERNS",
    "BoundaryResult",
    "checkBoundary",
    "dynamicSensitivePatterns",
    "matchesSensitive",
    "sensitiveReason",
    # trust
    "DEFAULT_STATUS",
    "allowsProjectConfig",
    "effectiveTrust",
    "getTrust",
    "setTrust",
    "trustFile",
    # audit
    "auditPath",
    "getAuditStats",
    "readWorkspaceAudit",
    "recordWorkspaceAudit",
    # files / browse
    "MAX_DIRECTORIES",
    "MAX_FILE_BYTES",
    "MAX_LIST_ENTRIES",
    "MAX_PREVIEW_BYTES",
    "MAX_SEARCH_RESULTS",
    "browseRoots",
    "directoryListing",
    "downloadTarget",
    "listDirectory",
    "readText",
    "search",
    "statFile",
    "workspaceRoot",
    "workspaceTree",
    # sandbox
    "NullSandbox",
    "SandboxCapabilities",
    "SandboxViolation",
    "sandboxCapabilities",
    "checkSandbox",
    "sandboxPlan",
    "setSandbox",
    # config
    "bypassAllowed",
    "defaultsFromEnv",
    "envList",
    "truthy",
    # tests
    "resetForTests",
]


def resetForTests() -> None:
    """复位信任缓存、审计缓冲与沙箱适配器（仅测试用）。"""
    from .audit import _resetAuditForTests
    from .sandbox import _resetSandboxForTests
    from .trust import _resetTrustForTests

    for reset in (_resetTrustForTests, _resetAuditForTests, _resetSandboxForTests):
        try:
            reset()
        except Exception:
            pass
