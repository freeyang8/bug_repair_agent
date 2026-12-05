"""子代理运行时：类型注册表（types）+ 执行器（runner）。

主代理通过 Task 工具派发子会话；子会话有自己的消息序列、工具表与 transcript 文件，
父级只拿到最终 report 作为工具结果。
"""
from .runner import STATUS_COMPLETED, STATUS_ERROR, STATUS_MAX_TURNS, SubagentRun, SubagentRunner
from .types import (
    BUILTIN_TYPES,
    MAX_SUBAGENT_DEPTH,
    TASK_TOOL_NAME,
    SubagentType,
    SubagentTypeError,
    SubagentTypeRegistry,
    defaultRegistry,
    getSubagentRunner,
    getSubagentType,
    setRunnerProvider,
)

__all__ = [
    "BUILTIN_TYPES",
    "MAX_SUBAGENT_DEPTH",
    "STATUS_COMPLETED",
    "STATUS_ERROR",
    "STATUS_MAX_TURNS",
    "TASK_TOOL_NAME",
    "SubagentRun",
    "SubagentRunner",
    "SubagentType",
    "SubagentTypeError",
    "SubagentTypeRegistry",
    "defaultRegistry",
    "getSubagentRunner",
    "getSubagentType",
    "setRunnerProvider",
]
