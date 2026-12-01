"""MCP 独立日志入口：logMCPError / logMCPDebug。

不与普通错误/调试入口混用：调用方只认这两个函数，内部带 mcp 标记后
分别进入 Error Log 与 Debug Log，便于按 source/category 过滤。
（本期项目还没有 MCP 客户端，因此没有调用方，只保留入口。）
"""
from .debug_log import logForDebugging
from .error_log import logError


def logMCPError(server_name: str, error, **fields) -> dict:
    return logError(error, source=f"mcp:{server_name}", **fields)


def logMCPDebug(server_name: str, msg: str, **fields) -> bool:
    return logForDebugging(f"[mcp:{server_name}] {msg}", {"level": "debug", "category": "mcp"}, **fields)
