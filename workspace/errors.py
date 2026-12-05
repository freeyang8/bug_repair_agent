"""Workspace 统一错误类型。

单独成模块，避免 `manager` 与 `registry` 互相 import：
  - `WorkspaceError` 的 `code` 供 HTTP 层映射状态码；
  - `message` 直接展示给用户；
  - `detail` 只放结构化补充信息，不放文件内容或密钥。
"""
from __future__ import annotations


class WorkspaceError(Exception):
    code = "workspace_error"

    def __init__(self, message: str, *, code: str | None = None, detail: dict | None = None):
        super().__init__(message)
        self.message = str(message)
        self.code = code or self.code
        self.detail = dict(detail or {})

    def to_dict(self) -> dict:
        return {"error_code": self.code, "message": self.message, "detail": self.detail}
