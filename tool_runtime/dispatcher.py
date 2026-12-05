"""统一工具调度：解析 → 启用 → Schema 校验 → 输入校验 → 权限 → Hook → 执行 → 结果。"""
from __future__ import annotations

import dataclasses
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Iterable, Sequence

from agent_logging import currentContext, logForDebugging, recordSessionEvent, recordTranscript
from agent_logging.redact import redactDeep

from .discovery import ToolDiscovery
from .errors import (
    ExecutionError,
    PermissionDenied,
    PermissionRequired,
    ToolDisabled,
    ToolError,
    ToolNotFound,
    ValidationError,
)
from .hooks import HookManager, hooks as default_hooks
from .lazy import load_schema, validate_against_schema
from .permissions import PermissionManager
from .registry import ToolRegistry
from .results import ResultManager, ToolResultBlock, blocks_chars, blocks_to_text
from .rule_store import suggestRule
from .types import (
    PermissionResult,
    ToolContext,
    ToolDefinition,
    ToolResult,
    ToolUse,
    ValidationResult,
)

_MAX_RECORDS = 200


@dataclass
class ExecutionRecord:
    tool_use_id: str
    name: str
    canonical_name: str | None
    registry_tool_id: str | None
    ok: bool
    error_code: str | None
    message: str | None
    permission: str
    duration_ms: int
    input: dict = field(default_factory=dict)
    output_chars: int = 0

    def to_dict(self) -> dict:
        return {
            "tool_use_id": self.tool_use_id,
            "name": self.name,
            "canonical_name": self.canonical_name,
            "registry_tool_id": self.registry_tool_id,
            "ok": self.ok,
            "error_code": self.error_code,
            "message": self.message,
            "permission": self.permission,
            "duration_ms": self.duration_ms,
            "output_chars": self.output_chars,
        }


class ToolDispatcher:
    """所有工具调用的唯一入口；Read/Write/Edit 不允许绕过。"""

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        discovery: ToolDiscovery | None = None,
        permissions: PermissionManager | None = None,
        hooks: HookManager | None = None,
        results: ResultManager | None = None,
        approval: Callable | None = None,
        max_workers: int = 4,
    ) -> None:
        self.registry = registry
        self.discovery = discovery or ToolDiscovery(registry)
        self.permissions = permissions or PermissionManager()
        self.hooks = hooks or default_hooks
        self.results = results or ResultManager()
        self.approval = approval
        self.max_workers = max(1, int(max_workers))
        self._records: list[ExecutionRecord] = []
        self._lock = threading.RLock()

    # ---------------------------------------------------------- 记录

    @property
    def records(self) -> list[ExecutionRecord]:
        with self._lock:
            return list(self._records)

    def clear_records(self) -> None:
        with self._lock:
            self._records.clear()

    def _remember(self, record: ExecutionRecord) -> None:
        with self._lock:
            self._records.append(record)
            if len(self._records) > _MAX_RECORDS:
                del self._records[: len(self._records) - _MAX_RECORDS]

    # ---------------------------------------------------------- 解析

    def resolve(self, name: str, context: ToolContext) -> ToolDefinition:
        return self.registry.resolve_enabled(name, context)

    # ---------------------------------------------------------- 执行

    def execute(self, tool_use: ToolUse, context: ToolContext) -> ToolResult:
        result, _, _ = self._execute(tool_use, context)
        return result

    def run(self, tool_use: ToolUse, context: ToolContext) -> ToolResultBlock:
        """执行 + 结果映射 + 预算处理，直接得到可放进消息的 tool_result。"""
        result, definition, instance = self._execute(tool_use, context)

        blocks: list[dict] | None = None
        if instance is not None and definition is not None:
            try:
                blocks = instance.map_result(result, dict(tool_use.input or {}), tool_use, context)
            except Exception as exc:  # noqa: BLE001 - 映射失败也要给模型一个可读结果
                logForDebugging(
                    f"map_result failed for {definition.name}: {exc}",
                    {"level": "warn", "category": "tool"},
                )
                blocks = None

        if not blocks:
            text = result.message or ("Tool execution failed" if result.is_error else "Done")
            blocks = [{"type": "text", "text": str(text)}]

        for note in result.meta.get("additional_context") or []:
            blocks.append({"type": "text", "text": f"[hook] {note}"})

        if definition is None:
            return ToolResultBlock(tool_use.id, blocks, is_error=result.is_error)

        block = self.results.finalize(
            definition, tool_use, blocks, context, is_error=result.is_error
        )
        block.meta["output_chars"] = blocks_chars(blocks)
        return block

    def _execute(
        self, tool_use: ToolUse, context: ToolContext
    ) -> tuple[ToolResult, ToolDefinition | None, object | None]:
        started = time.perf_counter()
        result, definition, instance, permission = self._execute_inner(tool_use, context)
        duration_ms = int((time.perf_counter() - started) * 1000)
        result.meta.setdefault(
            "output_chars", len(json.dumps(result.data, ensure_ascii=False, default=str))
        )
        try:
            self._record(tool_use, definition, result, permission, duration_ms, context)
        except Exception:
            pass
        self._finalize_record(tool_use, result, duration_ms)
        return result, definition, instance

    def _execute_inner(
        self, tool_use: ToolUse, context: ToolContext
    ) -> tuple[ToolResult, ToolDefinition | None, object | None, PermissionResult | None]:
        definition: ToolDefinition | None = None
        instance = None
        permission: PermissionResult | None = None
        payload = dict(tool_use.input or {})

        try:
            definition = self.resolve(tool_use.name, context)
            instance = definition.create(context)
            payload = self._validate(definition, instance, payload, context, tool_use)

            permission = instance.check_permissions(payload, context, tool_use)
            permission = self._authorize(tool_use, permission, context)
            if permission.updated_input:
                payload = self._validate(
                    definition, instance, dict(permission.updated_input), context, tool_use
                )

            effective_use = dataclasses.replace(tool_use, input=payload)
            pre = self.hooks.run_pre_tool_use(effective_use, context)
            if pre.behavior == "deny":
                blocked = PermissionResult.deny(
                    pre.message or "Tool use blocked by PreToolUse hook.",
                    reason="pre_tool_use_hook",
                )
                self._permissionEvent(context, "permission_denied", effective_use, "deny", blocked)
                try:
                    self.hooks.run_permission_denied(
                        effective_use, blocked, context, blocked.message
                    )
                except Exception:  # noqa: BLE001
                    pass
                raise PermissionDenied(
                    pre.message or "Tool use blocked by PreToolUse hook.",
                    details={"reason": "pre_tool_use_hook"},
                )
            if pre.updated_input is not None and pre.updated_input != payload:
                # Hook 改了输入：必须重新校验 + 重新判权限，不能借 Hook 绕过
                payload = self._validate(
                    definition, instance, dict(pre.updated_input), context, tool_use
                )
                permission = instance.check_permissions(payload, context, tool_use)
                permission = self._authorize(tool_use, permission, context)
                if permission.updated_input:
                    payload = self._validate(
                        definition, instance, dict(permission.updated_input), context, tool_use
                    )

            result = instance.call(payload, context)
            if not isinstance(result, ToolResult):
                raise ExecutionError(f"{definition.name}.call() must return ToolResult")

            post = self.hooks.run_post_tool_use(tool_use, context, result)
            if post.blocking_error:
                result = ToolResult.error(
                    "post_tool_use_blocked",
                    post.blocking_error,
                    data=dict(result.data or {}),
                )
                result.meta["post_tool_use_blocked"] = True
            if post.additional_context:
                result.meta["additional_context"] = list(post.additional_context)

            result.meta.setdefault("tool_name", definition.name)
            result.meta.setdefault("registry_tool_id", definition.registry_tool_id)
            result.meta.setdefault("permission", permission.behavior if permission else "allow")
            result.meta.setdefault("input", payload)
            if pre.system_message:
                result.meta["system_message"] = pre.system_message
            return result, definition, instance, permission

        except ToolError as exc:
            self.hooks.run_post_tool_use_failure(tool_use, context, exc)
            return (
                ToolResult.error(exc.code, exc.message, data={"details": exc.details}),
                definition,
                instance,
                permission,
            )
        except Exception as exc:  # noqa: BLE001 - 未预期异常统一转 execution_error
            wrapped = ExecutionError(str(exc) or exc.__class__.__name__)
            self.hooks.run_post_tool_use_failure(tool_use, context, wrapped)
            return (
                ToolResult.error("execution_error", str(exc) or exc.__class__.__name__),
                definition,
                instance,
                permission,
            )

    # ---------------------------------------------------------- 内部

    def _validate(
        self,
        definition: ToolDefinition,
        instance,
        payload: dict,
        context: ToolContext,
        tool_use: ToolUse,
    ) -> dict:
        schema = load_schema(definition)
        payload = self._prune_optional_nulls(payload, schema.input_schema)
        errors = validate_against_schema(schema.input_schema, payload)
        if errors:
            raise ValidationError("Input validation failed: " + "; ".join(errors))

        validation = instance.validate_input(payload, context)
        if validation is None:
            validation = ValidationResult.success()
        if not validation.ok:
            raise ValidationError(
                validation.message or "Invalid input",
                code=validation.error_code or "validation_error",
                details=validation.details,
            )
        return dict(payload)

    @staticmethod
    def _prune_optional_nulls(payload: dict, schema: dict) -> dict:
        """可选参数传 null 等同于没传：LangChain 的 args 模型会把缺省字段填成 None。"""
        required = set((schema or {}).get("required") or [])
        return {
            key: value
            for key, value in (payload or {}).items()
            if not (value is None and key not in required)
        }

    def _authorize(
        self, tool_use: ToolUse, permission: PermissionResult | None, context: ToolContext
    ) -> PermissionResult:
        """权限收口：ask 走审批通道并记事件；最终 deny 记事件并抛带建议的错误。"""
        if permission is None:
            permission = PermissionResult.allow()

        asked = False
        if permission.needs_approval:
            asked = True
            if not permission.suggestions:
                try:
                    permission.suggestions = suggestRule(tool_use.name, tool_use.input, context)
                except Exception:  # noqa: BLE001 - 建议失败不能挡住审批
                    pass
            self._permissionEvent(context, "permission_requested", tool_use, "ask", permission)
            started = time.perf_counter()
            resolved = self._resolveAsk(tool_use, permission, context)
            duration_ms = int((time.perf_counter() - started) * 1000)
            self._permissionEvent(
                context,
                "permission_granted" if resolved.allowed else "permission_denied",
                tool_use,
                resolved.behavior,
                resolved,
                duration_ms=duration_ms,
            )
            permission = resolved
        elif (
            permission.allowed
            and permission.reason == "bypass"
            and self.hooks.has_permission_request()
        ):
            # 存在 PermissionRequest Hook 时，bypass 的豁免被撤销
            permission = self._resolveBypass(tool_use, permission, context)

        if permission.denied:
            if not asked:
                self._permissionEvent(context, "permission_denied", tool_use, "deny", permission)
            error = self._permissionError(permission, tool_use, context)
            try:
                self.hooks.run_permission_denied(tool_use, permission, context, error.message)
            except Exception:  # noqa: BLE001 - 观察者失败不影响拒绝
                pass
            raise error
        return permission

    def _resolveAsk(
        self, tool_use: ToolUse, permission: PermissionResult, context: ToolContext
    ) -> PermissionResult:
        """PermissionRequest Hook 先于审批通道；Hook 回 ask 才进 broker。"""
        outcome = self.hooks.run_permission_request(tool_use, permission, context)
        if outcome.behavior == "deny":
            return PermissionResult.deny(
                outcome.message or "Tool use blocked by PermissionRequest hook.",
                reason=outcome.reason or "permission_request_hook",
            )
        if outcome.behavior == "allow":
            return PermissionResult.allow(reason=outcome.reason or "permission_request_hook")
        return self._ask(tool_use, permission, context)

    def _resolveBypass(
        self, tool_use: ToolUse, permission: PermissionResult, context: ToolContext
    ) -> PermissionResult:
        outcome = self.hooks.run_permission_request(tool_use, permission, context)
        if outcome.behavior == "deny":
            return PermissionResult.deny(
                outcome.message or "Tool use blocked by PermissionRequest hook.",
                reason=outcome.reason or "permission_request_hook",
            )
        if outcome.behavior == "allow":
            return permission
        # bypass 下没有交互通道：Hook 回 ask 按拒绝处理，不能悄悄放行
        return PermissionResult.deny(
            "PermissionRequest hook asked for approval, but bypassPermissions has no approval "
            "channel; refusing to run.",
            reason="permission_request_hook",
        )

    @staticmethod
    def _sourceForReason(reason: str | None) -> str:
        value = str(reason or "")
        if value in ("approved", "approved_always", "approval_denied", "approval_timeout",
                     "approval_error", "approval_unavailable", "approval_cancelled", "rejected"):
            return "broker"
        if value in ("auto_classifier", "auto_unavailable"):
            return "classifier"
        if value in ("pre_tool_use_hook", "permission_request_hook",
                     "permission_request_hook_failed"):
            return "hook"
        if value.endswith("_rule"):
            return "rule"
        if value in ("sensitive_path", "symlink", "outside_working_directory",
                     "path_outside_roots", "cd_outside_roots"):
            return "path"
        return "mode"

    def _permissionEvent(
        self,
        context: ToolContext,
        event: str,
        tool_use: ToolUse,
        decision: str,
        permission: PermissionResult,
        *,
        duration_ms: int | None = None,
    ) -> None:
        session_id = context.session_id or currentContext().session_id
        if not session_id:
            return
        try:
            summary = json.dumps(
                redactDeep(dict(tool_use.input or {})), ensure_ascii=False, default=str
            )[:500]
        except Exception:  # noqa: BLE001
            summary = ""
        try:
            recordSessionEvent(
                str(session_id),
                event,
                tool_name=tool_use.name,
                tool_use_id=tool_use.id,
                decision=decision,
                reason=permission.reason,
                rule=permission.rule,
                source=self._sourceForReason(permission.reason),
                duration_ms=duration_ms,
                input_summary=summary,
            )
        except Exception:  # noqa: BLE001 - 记录失败不能影响调用
            pass

    def _permissionError(
        self, permission: PermissionResult, tool_use: ToolUse, context: ToolContext
    ) -> PermissionDenied:
        suggestions = tuple(permission.suggestions or ())
        if not suggestions and permission.reason in (
            "dont_ask",
            "default_write",
            "default_command",
            "ask_rule",
            "approval_denied",
            "approval_timeout",
        ):
            try:
                suggestions = suggestRule(tool_use.name, tool_use.input, context)
            except Exception:  # noqa: BLE001
                suggestions = ()

        message = permission.message or "Permission denied"
        if suggestions:
            message = f"{message} To allow this, add the rule: {suggestions[0]}"

        code = "permission_denied"
        if permission.reason == "approval_timeout":
            code = "approval_timeout"
        elif permission.reason in ("approval_denied", "approval_cancelled", "rejected"):
            code = "approval_denied"
        return PermissionDenied(
            message,
            code=code,
            details={
                "reason": permission.reason,
                "rule": permission.rule,
                "source": self._sourceForReason(permission.reason),
                "suggestions": list(suggestions),
            },
        )

    def _ask(
        self, tool_use: ToolUse, permission: PermissionResult, context: ToolContext
    ) -> PermissionResult:
        if self.approval is None:
            # 没有审批通道 → 明确告诉调用方"需要授权"，而不是伪装成被拒绝
            raise PermissionRequired(
                permission.message or f"Tool {tool_use.name} requires approval.",
                details={"reason": permission.reason or "approval_unavailable"},
            )
        try:
            decision = self.approval(tool_use, permission, context)
        except Exception as exc:  # noqa: BLE001
            return PermissionResult.deny(f"Approval failed: {exc}", reason="approval_error")
        if isinstance(decision, PermissionResult):
            return decision
        if decision is True:
            return PermissionResult.allow(reason="approved")
        return PermissionResult.deny(
            permission.message or "Permission denied", reason="approval_denied"
        )

    def _record(
        self,
        tool_use: ToolUse,
        definition: ToolDefinition | None,
        result: ToolResult,
        permission: PermissionResult | None,
        duration_ms: int,
        context: ToolContext,
    ) -> None:
        session_id = context.session_id or currentContext().session_id
        safe_input = redactDeep(dict(tool_use.input or {}))
        if session_id:
            try:
                recordTranscript(
                    str(session_id),
                    {
                        "type": "tool_result",
                        "message": {
                            "tool_use_id": tool_use.id,
                            "name": tool_use.name,
                            "canonical_name": definition.name if definition else None,
                            "registry_tool_id": definition.registry_tool_id if definition else None,
                            "input": safe_input,
                            "permission": permission.behavior if permission else "deny",
                            "ok": not result.is_error,
                            "error_code": result.error_code,
                            "error": result.message,
                            "duration_ms": duration_ms,
                        },
                    },
                )
            except Exception:
                pass
        try:
            logForDebugging(
                f"tool {tool_use.name} canonical={definition.name if definition else None} "
                f"permission={permission.behavior if permission else 'deny'} duration_ms={duration_ms}",
                {"level": "info", "category": "tool"},
                tool_name=tool_use.name,
                tool_use_id=tool_use.id,
            )
        except Exception:
            pass

    def _finalize_record(self, tool_use: ToolUse, result: ToolResult, elapsed_ms: int) -> None:
        self._remember(
            ExecutionRecord(
                tool_use_id=tool_use.id,
                name=tool_use.name,
                canonical_name=result.meta.get("tool_name"),
                registry_tool_id=result.meta.get("registry_tool_id"),
                ok=not result.is_error,
                error_code=result.error_code,
                message=result.message,
                permission=result.meta.get("permission", "unknown"),
                duration_ms=elapsed_ms,
                input=redactDeep(dict(tool_use.input or {})),
                output_chars=result.meta.get("output_chars", 0),
            )
        )

    # ---------------------------------------------------------- 批量

    def _parallel_safe(self, tool_use: ToolUse, context: ToolContext) -> bool:
        try:
            definition = self.registry.resolve_enabled(tool_use.name, context)
            payload = dict(tool_use.input or {})
            return bool(definition.is_read_only(payload)) and bool(
                definition.is_concurrency_safe(payload)
            )
        except Exception:
            return False

    def execute_batch(
        self, tool_uses: Sequence[ToolUse], context: ToolContext
    ) -> list[ToolResult]:
        items = list(tool_uses or [])
        outcomes: list[ToolResult | None] = [None] * len(items)
        index = 0
        while index < len(items):
            if self._parallel_safe(items[index], context):
                group = []
                while index < len(items) and self._parallel_safe(items[index], context):
                    group.append(index)
                    index += 1
                if len(group) > 1:
                    with ThreadPoolExecutor(
                        max_workers=min(self.max_workers, len(group))
                    ) as pool:
                        results = list(pool.map(lambda i: self.execute(items[i], context), group))
                    for position, result in zip(group, results):
                        outcomes[position] = result
                else:
                    outcomes[group[0]] = self.execute(items[group[0]], context)
            else:
                outcomes[index] = self.execute(items[index], context)
                index += 1

        final = [item or ToolResult.error("execution_error", "missing result") for item in outcomes]
        batch = self.hooks.run_post_tool_batch(final)
        if batch.additional_context:
            for item in final:
                item.meta.setdefault("additional_context", []).extend(batch.additional_context)
        return final
