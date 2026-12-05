"""Workspace 注册表持久化：records 与全局 state 分两次写。

为什么要分两个文件：create/delete 都是"记录 + 顺序"两次写入。中间崩溃时，
先落盘的 `pendingMutation` 让启动恢复知道该完成还是回滚哪一次操作；
没有 marker 却出现顺序/记录不一致，则直接报 corruption，绝不猜。

目录：`<sessions>/workspaces/`
  - registry.json : { schemaVersion, workspaces: {id: record} }
  - state.json    : 全局顺序、默认工作区、归档/置顶集合、pendingMutation
"""
from __future__ import annotations

import json
import os
from pathlib import Path

SCHEMA_VERSION = 1
RECORDS_FILE = "registry.json"
STATE_FILE = "state.json"


class WorkspaceCorruptionError(Exception):
    """持久化数据不自洽：宁可 fail loud，也不静默丢记录。"""


def initialState() -> dict:
    return {
        "schemaVersion": SCHEMA_VERSION,
        "initialized": False,
        "workspaceIds": [],
        "archivedSessionIds": [],
        "pinnedSessionIds": [],
        "defaultWorkspaceId": None,
        "pendingMutation": None,
    }


class WorkspaceStore:
    """文件式存储；测试可以传入固定目录，避免依赖全局 sessions 目录。"""

    def __init__(self, directory=None) -> None:
        self._directory = Path(directory) if directory is not None else None

    def directory(self) -> Path:
        if self._directory is not None:
            return self._directory
        from session_store import SESSIONS_DIR

        return Path(SESSIONS_DIR) / "workspaces"

    def recordsPath(self) -> Path:
        return self.directory() / RECORDS_FILE

    def statePath(self) -> Path:
        return self.directory() / STATE_FILE

    # ---------------------------------------------------------- 读

    def load(self) -> tuple[dict, dict]:
        records = self._loadRecords()
        state = self._loadState()
        return records, state

    def _loadRecords(self) -> dict:
        path = self.recordsPath()
        if not path.exists():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise WorkspaceCorruptionError(f"cannot read {path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise WorkspaceCorruptionError(f"{path}: top-level value must be an object")
        if raw.get("schemaVersion") not in (None, SCHEMA_VERSION):
            raise WorkspaceCorruptionError(
                f"{path}: unsupported schemaVersion {raw.get('schemaVersion')!r}"
            )
        workspaces = raw.get("workspaces")
        if not isinstance(workspaces, dict):
            raise WorkspaceCorruptionError(f"{path}: 'workspaces' must be an object")
        records: dict[str, dict] = {}
        for key, value in workspaces.items():
            if not isinstance(value, dict):
                raise WorkspaceCorruptionError(
                    f"{path}: workspace {key!r} must be an object"
                )
            records[str(key)] = value
        return records

    def _loadState(self) -> dict:
        path = self.statePath()
        if not path.exists():
            return initialState()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise WorkspaceCorruptionError(f"cannot read {path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise WorkspaceCorruptionError(f"{path}: top-level value must be an object")
        state = initialState()
        state.update(raw)
        # 旧文件缺少新字段时补默认值；不合法字段由 Registry.validate 负责报错
        return state

    # ---------------------------------------------------------- 写

    def saveRecords(self, records: dict) -> None:
        payload = {
            str(key): (value.to_dict() if hasattr(value, "to_dict") else value)
            for key, value in records.items()
        }
        self._atomicWrite(
            self.recordsPath(),
            {"schemaVersion": SCHEMA_VERSION, "workspaces": payload},
        )

    def saveState(self, state: dict) -> None:
        payload = dict(state)
        payload["schemaVersion"] = SCHEMA_VERSION
        self._atomicWrite(self.statePath(), payload)

    @staticmethod
    def _atomicWrite(path: Path, data: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
