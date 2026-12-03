"""统一调度：解析、校验、权限、Hook、执行、批量、错误与记录。"""
import threading
import uuid

import pytest

import agent_logging
from tool_runtime import (
    HookManager,
    PermissionManager,
    PermissionResult,
    ToolContext,
    ToolDefinition,
    ToolDispatcher,
    ToolRegistry,
    ToolResult,
    ToolUse,
    ValidationResult,
)

TOY_SCHEMA = {
    "type": "object",
    "properties": {
        "value": {"type": "integer"},
        "text": {"type": "string"},
    },
    "required": ["value"],
    "additionalProperties": False,
}


class ToyInstance:
    def __init__(self, definition, context, config):
        self.definition = definition
        self.context = context
        self.config = config

    def validate_input(self, payload, context):
        checker = self.config.get("validate")
        return checker(payload, context) if checker else ValidationResult.success()

    def check_permissions(self, payload, context, tool_use):
        checker = self.config.get("permission")
        return checker(payload, context, tool_use) if checker else PermissionResult.allow()

    def call(self, payload, context, parent_message=None):
        self.config.setdefault("calls", []).append(payload)
        behavior = self.config.get("behavior")
        return behavior(payload, context) if behavior else ToolResult.ok({"echo": payload})

    def map_result(self, result, payload, tool_use, context):
        if result.is_error:
            return [{"type": "text", "text": result.message or "failed"}]
        return [{"type": "text", "text": f"ok:{payload.get('value')}"}]


def make_toy(registry, **config):
    definition = ToolDefinition(
        registry_tool_id=str(uuid.uuid4()),
        name=config.pop("name", "Toy"),
        create=lambda context: ToyInstance(definition, context, config),
        description="toy tool",
        input_schema=TOY_SCHEMA,
        is_enabled=config.pop("is_enabled", lambda context: True),
        is_read_only=lambda payload=None: config.get("read_only", False),
        is_concurrency_safe=lambda payload=None: config.get("safe", False),
    )
    registry.register(definition)
    return definition


def build(*, cwd, session=None, **kwargs):
    registry = ToolRegistry()
    definition = make_toy(registry, **kwargs)
    hooks = HookManager()
    dispatcher = ToolDispatcher(registry, permissions=PermissionManager(), hooks=hooks)
    context = ToolContext(cwd=cwd, session_id=session)
    return dispatcher, definition, hooks, context


def _ctx(tmp_path, **kwargs):
    return ToolContext(cwd=tmp_path, **kwargs)


def _use(name="Toy", payload=None, tool_id=None):
    return ToolUse(id=tool_id or uuid.uuid4().hex, name=name, input=payload or {"value": 1})


def test_unknown_tool(tmp_path):
    dispatch, _, _, _ = build(cwd=tmp_path)
    result = dispatch.execute(_use("Nope"), _ctx(tmp_path))
    assert result.is_error
    assert result.error_code == "tool_not_found"
    assert "No such tool available" in result.message


def test_disabled_tool(tmp_path):
    dispatch, _, _, _ = build(cwd=tmp_path, is_enabled=lambda context: False)
    result = dispatch.execute(_use(), _ctx(tmp_path))
    assert result.error_code == "tool_disabled"


def test_schema_validation_blocks_call(tmp_path):
    calls = []
    dispatch, _, _, _ = build(cwd=tmp_path, calls=calls)
    result = dispatch.execute(_use(payload={"value": "abc"}), _ctx(tmp_path))
    assert result.is_error
    assert result.error_code == "validation_error"
    assert "expected integer" in result.message
    assert calls == []


def test_tool_level_validation_blocks_call(tmp_path):
    calls = []
    dispatch, _, _, _ = build(
        cwd=tmp_path,
        calls=calls,
        validate=lambda payload, ctx: ValidationResult.failure("custom_error", "nope"),
    )
    result = dispatch.execute(_use(), _ctx(tmp_path))
    assert result.error_code == "custom_error"
    assert calls == []


def test_permission_denied_blocks_call(tmp_path):
    calls = []
    dispatch, _, _, _ = build(
        cwd=tmp_path,
        calls=calls,
        permission=lambda payload, ctx, use: PermissionResult.deny("blocked", reason="policy"),
    )
    result = dispatch.execute(_use(), _ctx(tmp_path))
    assert result.error_code == "permission_denied"
    assert result.message == "blocked"
    assert calls == []


def test_ask_without_approval_is_permission_required(tmp_path):
    dispatch, _, _, _ = build(
        cwd=tmp_path,
        permission=lambda payload, ctx, use: PermissionResult.ask("need approval"),
    )
    result = dispatch.execute(_use(), _ctx(tmp_path))
    assert result.is_error
    assert result.error_code == "permission_required"
    assert result.message == "need approval"


def test_ask_with_approval_allowed(tmp_path):
    dispatch, _, _, _ = build(
        cwd=tmp_path,
        permission=lambda payload, ctx, use: PermissionResult.ask("need approval"),
    )
    dispatch.approval = lambda use, permission, ctx: True
    result = dispatch.execute(_use(), _ctx(tmp_path))
    assert result.is_error is False
    assert result.data["echo"]["value"] == 1


def test_ask_with_approval_rejected(tmp_path):
    dispatch, _, _, _ = build(
        cwd=tmp_path,
        permission=lambda payload, ctx, use: PermissionResult.ask("need approval"),
    )
    dispatch.approval = lambda use, permission, ctx: False
    result = dispatch.execute(_use(), _ctx(tmp_path))
    # 审批通道拒绝 → approval_denied（permission_required 只表示"没有通道"）
    assert result.error_code == "approval_denied"


def test_pre_hook_deny(tmp_path):
    calls = []
    dispatch, _, hooks, _ = build(cwd=tmp_path, calls=calls)
    hooks.register_pre_tool_use(lambda payload: {"behavior": "deny", "message": "no way"})
    result = dispatch.execute(_use(), _ctx(tmp_path))
    assert result.error_code == "permission_denied"
    assert result.message == "no way"
    assert calls == []


def test_pre_hook_rewrite_is_revalidated(tmp_path):
    calls = []
    dispatch, _, hooks, _ = build(cwd=tmp_path, calls=calls)
    hooks.register_pre_tool_use(lambda payload: {"updated_input": {"value": "not-an-int"}})
    result = dispatch.execute(_use(), _ctx(tmp_path))
    assert result.error_code == "validation_error"
    assert calls == []


def test_pre_hook_cannot_bypass_permissions(tmp_path):
    calls = []
    dispatch, _, hooks, _ = build(
        cwd=tmp_path,
        calls=calls,
        permission=lambda payload, ctx, use: PermissionResult.allow()
        if payload.get("value", 0) >= 0
        else PermissionResult.deny("negative value"),
    )
    hooks.register_pre_tool_use(lambda payload: {"updated_input": {"value": -1}})
    result = dispatch.execute(_use(payload={"value": 5}), _ctx(tmp_path))
    assert result.error_code == "permission_denied"
    assert result.message == "negative value"
    assert calls == []


def test_post_hook_adds_context(tmp_path):
    dispatch, _, hooks, _ = build(cwd=tmp_path)
    hooks.register_post_tool_use(lambda payload: {"additional_context": ["检查了文件"]})
    block = dispatch.run(_use(), _ctx(tmp_path))
    assert "[hook] 检查了文件" in block.text


def test_post_failure_hook_called(tmp_path):
    seen = []
    dispatch, _, hooks, _ = build(
        cwd=tmp_path,
        behavior=lambda payload, ctx: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    hooks.register_post_tool_use_failure(lambda payload: seen.append(payload["error"]))
    result = dispatch.execute(_use(), _ctx(tmp_path))
    assert result.error_code == "execution_error"
    assert seen and "boom" in seen[0]


def test_unexpected_exception_mapped(tmp_path):
    dispatch, _, _, _ = build(
        cwd=tmp_path, behavior=lambda payload, ctx: (_ for _ in ()).throw(ValueError("bad"))
    )
    result = dispatch.execute(_use(), _ctx(tmp_path))
    assert result.is_error
    assert result.error_code == "execution_error"
    assert "bad" in result.message


def test_batch_runs_and_post_batch_hook(tmp_path):
    dispatch, _, hooks, _ = build(cwd=tmp_path)
    seen = []
    hooks.register_post_tool_batch(lambda payload: seen.append(payload["count"]))
    results = dispatch.execute_batch([_use(), _use(), _use()], _ctx(tmp_path))
    assert len(results) == 3
    assert all(not item.is_error for item in results)
    assert seen == [3]


def test_batch_runs_read_only_concurrently(tmp_path):
    barrier = threading.Barrier(2, timeout=2.0)
    dispatch, _, _, _ = build(
        cwd=tmp_path,
        read_only=True,
        safe=True,
        behavior=lambda payload, ctx: (barrier.wait(), ToolResult.ok({}))[1],
    )
    results = dispatch.execute_batch([_use(), _use()], _ctx(tmp_path))
    assert all(not item.is_error for item in results), [item.message for item in results]


def test_batch_sequential_for_unsafe_tools(tmp_path):
    order = []
    dispatch, _, _, _ = build(
        cwd=tmp_path, behavior=lambda payload, ctx: (order.append(payload["value"]), ToolResult.ok({}))[1]
    )
    dispatch.execute_batch(
        [_use(payload={"value": 1}), _use(payload={"value": 2})], _ctx(tmp_path)
    )
    assert order == [1, 2]


def test_transcript_entry_written(tmp_path):
    dispatch, _, _, _ = build(cwd=tmp_path)
    context = _ctx(tmp_path, session_id="tool-s1")
    tool_use = _use(tool_id="call-abc")
    dispatch.execute(tool_use, context)

    entries = agent_logging.readTranscript("tool-s1")
    assert entries
    entry = entries[-1]
    assert entry["type"] == "tool_result"
    assert entry["message"]["tool_use_id"] == "call-abc"
    assert entry["message"]["ok"] is True
    assert entry["message"]["canonical_name"] == "Toy"


def test_records_capture_permission(tmp_path):
    dispatch, _, _, _ = build(cwd=tmp_path)
    dispatch.execute(_use(), _ctx(tmp_path))
    record = dispatch.records[-1]
    assert record.ok is True
    assert record.permission == "allow"
    assert record.to_dict()["canonical_name"] == "Toy"
