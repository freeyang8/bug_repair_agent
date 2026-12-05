"""Bash / TaskOutput / TaskStop：把 ShellRuntime 暴露成模型可用的三个工具。

设计要点：
  - Bash 走 `permissions.check_command`（规则匹配命令串，路径参数仍过敏感/边界）
  - 前台命令结束后按哨兵回写 cwd，且只接受落在工作根内的新目录
  - 后台任务不消耗 LangGraph 步数，结果通过 TaskOutput 翻页读取
"""
from __future__ import annotations

from pathlib import Path

from shell_runtime import classify
from shell_runtime.manager import ShellRuntime
from ..errors import ToolError
from ..paths import is_within
from ..permissions import PermissionManager
from ..sandbox_policy import policyFromContext, validateDomains
from ..types import (
    PermissionResult,
    ToolContext,
    ToolDefinition,
    ToolResult,
    ToolUse,
    ValidationResult,
)
from .common import BaseToolInstance

BASH_TOOL_ID = "0f2b9d61-7c33-5b0a-9d1e-4c8a7e2f6b11"
TASK_OUTPUT_TOOL_ID = "a4d1e7c2-3f58-5a91-b6d4-8e7f0c2a9d33"
TASK_STOP_TOOL_ID = "d9c3b8a5-1e46-5f72-8c09-7b5d2e4a1f66"

MAX_COMMAND_CHARS = 20_000
MAX_DESCRIPTION_CHARS = 200

BASH_DESCRIPTION = (
    "Run a shell command in the session working directory and return exit code, stdout and stderr. "
    "Long-running commands can be moved to the background and read later with TaskOutput. "
    "只在会话工作目录内执行；命令不会继承 API 密钥等敏感环境变量。"
)

BASH_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "command": {"type": "string", "description": "Shell command to execute (bash syntax)."},
        "timeout": {
            "type": "integer",
            "minimum": 1,
            "description": "Timeout in milliseconds. On timeout the command keeps running in background.",
        },
        "run_in_background": {
            "type": "boolean",
            "description": "Start the command in background and return a task_id immediately.",
        },
        "description": {
            "type": "string",
            "description": "Short human-readable description shown in the task list.",
        },
        "dangerously_disable_sandbox": {
            "type": "boolean",
            "description": (
                "Run this command without the OS sandbox. Always requires approval; "
                "refused when the sandbox is required."
            ),
        },
        "allowed_domains": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": 20,
            "description": "Extra hosts to allow for this command only (host, host:port, or *.example.com).",
        },
    },
    "required": ["command"],
    "additionalProperties": False,
}

BASH_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "exit_code": {"type": ["integer", "null"]},
        "task_id": {"type": "string"},
        "backgrounded": {"type": "boolean"},
        "duration_ms": {"type": "integer"},
        "output_path": {"type": ["string", "null"]},
        "cwd_change": {"type": "string"},
        "text": {"type": "string"},
    },
    "required": ["task_id", "backgrounded"],
}

TASK_OUTPUT_DESCRIPTION = (
    "Read the output of a background task page by page (1-based line offset). "
    "支持后台 shell 任务与后台子代理任务；子代理结束后 text 即其最终 report。"
)

TASK_OUTPUT_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "task_id": {"type": "string", "description": "Task id returned by Bash or Task."},
        "offset": {"type": "integer", "minimum": 1, "description": "1-based line number to start from."},
        "limit": {"type": "integer", "minimum": 1, "maximum": 2000, "description": "Max lines."},
    },
    "required": ["task_id"],
    "additionalProperties": False,
}

TASK_STOP_DESCRIPTION = (
    "Stop a running background task (alias: KillShell / KillBash). "
    "支持后台 shell 任务与后台子代理任务；只能停本会话的任务。"
)

TASK_STOP_INPUT_SCHEMA = {
    "type": "object",
    "properties": {"task_id": {"type": "string", "description": "Task id to stop."}},
    "required": ["task_id"],
    "additionalProperties": False,
}


def _taskError(outcome: dict) -> ToolResult | None:
    code = outcome.get("error_code")
    if not code:
        return None
    messages = {
        "task_not_found": f"No such task: {outcome.get('task_id')}",
        "task_not_owner": "Task belongs to another session.",
    }
    return ToolResult.error(code, messages.get(code, str(code)))


# ---------------------------------------------------------------- Bash


class BashInstance(BaseToolInstance):
    def __init__(self, definition, context, permissions: PermissionManager, shell: ShellRuntime | None) -> None:
        super().__init__(definition, context, permissions)
        self.shell = shell

    def validate_input(self, payload: dict, context: ToolContext) -> ValidationResult:
        command = str(payload.get("command") or "")
        if not command.strip():
            return ValidationResult.failure("validation_error", "command must not be empty")
        if len(command) > MAX_COMMAND_CHARS:
            return ValidationResult.failure(
                "validation_error", f"command is longer than {MAX_COMMAND_CHARS} characters"
            )
        description = payload.get("description")
        if description is not None and len(str(description)) > MAX_DESCRIPTION_CHARS:
            return ValidationResult.failure(
                "validation_error", f"description is longer than {MAX_DESCRIPTION_CHARS} characters"
            )
        timeout = payload.get("timeout")
        if timeout is not None and (not isinstance(timeout, int) or timeout < 1):
            return ValidationResult.failure("validation_error", "timeout must be a positive integer (ms)")
        domains = payload.get("allowed_domains")
        if domains is not None:
            if not isinstance(domains, list):
                return ValidationResult.failure("validation_error", "allowed_domains must be an array")
            _, reason = validateDomains(domains)
            if reason:
                return ValidationResult.failure("validation_error", reason)
        return ValidationResult.success()

    def check_permissions(
        self, payload: dict, context: ToolContext, tool_use: ToolUse
    ) -> PermissionResult:
        result = self.permissions.check_command(
            self.definition.name, self.definition.aliases, str(payload.get("command") or ""), context
        )
        if payload.get("dangerously_disable_sandbox"):
            mode = getattr(getattr(self.shell, "sandbox_config", None), "mode", "off")
            if mode == "required":
                return PermissionResult.deny(
                    "This session requires the sandbox; disabling it is not allowed.",
                    reason="sandbox_required",
                )
            if result.allowed:
                return PermissionResult.ask(
                    "Running this command without the OS sandbox requires approval.",
                    reason="sandbox_disabled",
                )
        return result

    def call(self, payload: dict, context: ToolContext, parent_message=None) -> ToolResult:
        if self.shell is None:
            return ToolResult.error("shell_unavailable", "Shell runtime is not configured.")
        command = str(payload.get("command") or "")
        timeout = payload.get("timeout")
        if timeout is not None:
            timeout = int(timeout)

        policy = None
        if not payload.get("dangerously_disable_sandbox"):
            mode = getattr(getattr(self.shell, "sandbox_config", None), "mode", "off")
            if mode != "off":
                domains, _ = validateDomains(payload.get("allowed_domains") or [])
                policy = policyFromContext(context, allowed_domains=domains)

        try:
            outcome = self.shell.run(
                command,
                context.cwd,
                str(context.session_id or "adhoc"),
                timeout_ms=timeout,
                run_in_background=bool(payload.get("run_in_background")),
                sandbox=policy,
            )
        except FileNotFoundError as exc:
            return ToolResult.error("shell_unavailable", str(exc))
        except SandboxUnavailableError as exc:
            code = "sandbox_required" if exc.reason == "required" else "sandbox_unavailable"
            return ToolResult.error(code, f"Sandbox is not available: {exc.reason}")
        except RuntimeError as exc:
            return ToolResult.error("shell_disabled", str(exc))
        except ToolError as exc:
            return ToolResult.error(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - 启动失败要给模型可读原因
            return ToolResult.error("execution_error", f"{type(exc).__name__}: {exc}")

        sandbox_info = (outcome.info or {}).get("sandbox", {})
        if sandbox_info.get("start_failed"):
            return ToolResult.error("sandbox_start_failed", outcome.text)

        cwd_change = self._apply_cwd(context, outcome)
        data = {
            "task_id": outcome.task_id,
            "backgrounded": outcome.backgrounded,
            "exit_code": outcome.exit_code,
            "duration_ms": outcome.duration_ms,
            "output_path": outcome.output_path,
            "new_cwd": outcome.new_cwd,
            "cwd_change": cwd_change,
            "truncated": outcome.truncated,
            "clamped_timeout": bool(timeout is not None and outcome.timed_out_after_ms is not None),
            "sandbox": sandbox_info,
            "text": outcome.text,
        }
        return ToolResult.ok(data)

    def _apply_cwd(self, context: ToolContext, outcome) -> str:
        workspace = getattr(context, "workspace", None)
        if workspace is None:
            return "skipped_no_workspace"
        if outcome.backgrounded or not outcome.new_cwd:
            return "skipped"
        try:
            target = Path(outcome.new_cwd)
            if not is_within(target, workspace.roots()):
                return "rejected_outside_roots"
            if str(target) == str(workspace.cwd):
                return "unchanged"
            workspace.set_cwd(str(context.session_id), target)
            return "applied"
        except Exception:
            return "failed"

    def success_text(self, result: ToolResult, payload: dict) -> str:
        data = result.data or {}
        text = str(data.get("text") or "")
        change = data.get("cwd_change")
        if change == "applied":
            text += f"\n[cwd changed to {data.get('new_cwd')}]"
        elif change == "rejected_outside_roots":
            text += "\n[cwd change ignored: target is outside the working directories]"
        return text


# ---------------------------------------------------------------- TaskOutput


class TaskOutputInstance(BaseToolInstance):
    def __init__(self, definition, context, permissions: PermissionManager, shell: ShellRuntime | None) -> None:
        super().__init__(definition, context, permissions)
        self.shell = shell

    def validate_input(self, payload: dict, context: ToolContext) -> ValidationResult:
        if not str(payload.get("task_id") or "").strip():
            return ValidationResult.failure("validation_error", "task_id must not be empty")
        return ValidationResult.success()

    def check_permissions(
        self, payload: dict, context: ToolContext, tool_use: ToolUse
    ) -> PermissionResult:
        return PermissionResult.allow(reason="read_only_task_output")

    def call(self, payload: dict, context: ToolContext, parent_message=None) -> ToolResult:
        task_id = str(payload.get("task_id"))
        offset = int(payload.get("offset") or 1)
        limit = int(payload.get("limit") or 200)
        session_id = str(context.session_id) if context.session_id else None
        # 先查 shell 注册表；只有"确实不存在"才回落到后台子代理注册表
        if self.shell is not None:
            outcome = self.shell.output(
                task_id, offset=offset, limit=limit, session_id=session_id
            )
            if outcome.get("ok") or outcome.get("error_code") != "task_not_found":
                error = _taskError(outcome)
                return error if error is not None else ToolResult.ok(outcome)

        from subagent_runtime.tasks import getSubagentTaskRegistry

        outcome = getSubagentTaskRegistry().output(
            task_id, offset=offset, limit=limit, session_id=session_id
        )
        error = _taskError(outcome)
        if error is not None:
            return error
        return ToolResult.ok(outcome)

    def success_text(self, result: ToolResult, payload: dict) -> str:
        data = result.data or {}
        if data.get("kind") == "subagent":
            head = (
                f"Task {data.get('task_id')} [{data.get('status')}] "
                f"subagent={data.get('subagent_type')} turns={data.get('turns', 0)}"
            )
            if data.get("next_offset"):
                head += f" · next_offset={data['next_offset']}"
            return f"{head}\n{data.get('text') or '(empty)'}"
        head = (
            f"Task {data.get('task_id')} [{data.get('status')}] "
            f"lines {data.get('offset')}-{data.get('offset', 1) + max(0, data.get('limit', 0) - 1)} "
            f"of {data.get('total_lines')}"
        )
        if data.get("next_offset"):
            head += f" · next_offset={data['next_offset']}"
        return f"{head}\n{data.get('text') or '(empty)'}"


# ---------------------------------------------------------------- TaskStop


class TaskStopInstance(BaseToolInstance):
    def __init__(self, definition, context, permissions: PermissionManager, shell: ShellRuntime | None) -> None:
        super().__init__(definition, context, permissions)
        self.shell = shell

    def validate_input(self, payload: dict, context: ToolContext) -> ValidationResult:
        if not str(payload.get("task_id") or "").strip():
            return ValidationResult.failure("validation_error", "task_id must not be empty")
        return ValidationResult.success()

    def check_permissions(
        self, payload: dict, context: ToolContext, tool_use: ToolUse
    ) -> PermissionResult:
        return PermissionResult.allow(reason="task_control")

    def call(self, payload: dict, context: ToolContext, parent_message=None) -> ToolResult:
        task_id = str(payload.get("task_id"))
        session_id = str(context.session_id) if context.session_id else None
        # 与 TaskOutput 相同：shell 优先，只有"确实不存在"才回落到子代理注册表
        if self.shell is not None:
            outcome = self.shell.stop(task_id, session_id=session_id)
            if outcome.get("ok") or outcome.get("error_code") != "task_not_found":
                error = _taskError(outcome)
                return error if error is not None else ToolResult.ok(outcome)

        from subagent_runtime.tasks import getSubagentTaskRegistry

        outcome = getSubagentTaskRegistry().stop(task_id, session_id=session_id)
        error = _taskError(outcome)
        if error is not None:
            return error
        return ToolResult.ok(outcome)

    def success_text(self, result: ToolResult, payload: dict) -> str:
        data = result.data or {}
        if data.get("kind") == "subagent":
            if data.get("already_finished"):
                return (
                    f"Subagent task {data.get('task_id')} already finished "
                    f"(status={data.get('status')})."
                )
            return (
                f"Stop requested for subagent task {data.get('task_id')} "
                f"(status={data.get('status')}); it exits before its next model call."
            )
        if data.get("already_finished"):
            return f"Task {data.get('task_id')} already finished (status={data.get('status')})."
        method = data.get("treeKill", "unknown")
        return (
            f"Stopped task {data.get('task_id')} (status={data.get('status')}, "
            f"graceful={data.get('graceful')}, treeKill={method})."
        )


# ---------------------------------------------------------------- 定义


def build_shell_definitions(
    permissions: PermissionManager, shell: ShellRuntime | None
) -> list[ToolDefinition]:
    max_chars = shell.config.output_max_chars if shell is not None else 30_000

    bash = ToolDefinition(
        registry_tool_id=BASH_TOOL_ID,
        name="Bash",
        aliases=("Shell",),
        source="builtin",
        namespace="builtin",
        rule_content_field="command",
        search_hint="run shell commands, tests, git, build tools",
        description=lambda: BASH_DESCRIPTION,
        prompt=lambda: (
            "Bash runs commands in the session working directory. Read-only commands run directly; "
            "anything that writes, installs or reaches the network requires approval. "
            "Use run_in_background for dev servers and use TaskOutput to read their output."
        ),
        input_schema=lambda: BASH_INPUT_SCHEMA,
        output_schema=lambda: BASH_OUTPUT_SCHEMA,
        is_enabled=lambda context: True,
        is_read_only=lambda payload=None: bool(
            classify(
                str((payload or {}).get("command") or ""),
                test_runs=permissions.test_runs_read_only,
            ).read_only
        ),
        is_concurrency_safe=lambda payload=None: bool(
            classify(
                str((payload or {}).get("command") or ""),
                test_runs=permissions.test_runs_read_only,
            ).read_only
        ),
        max_result_size_chars=max_chars,
        backgrounding="self",
        remote_execution=False,
        deciding_input_fields=("command", "timeout", "dangerously_disable_sandbox", "allowed_domains"),
        priority=40,
        create=lambda context: BashInstance(bash, context, permissions, shell),
    )

    task_output = ToolDefinition(
        registry_tool_id=TASK_OUTPUT_TOOL_ID,
        name="TaskOutput",
        aliases=(),
        source="builtin",
        namespace="builtin",
        rule_content_field="task_id",
        search_hint="read background task output, page through logs",
        description=lambda: TASK_OUTPUT_DESCRIPTION,
        prompt=lambda: "Use TaskOutput to page through a background task's output by line offset.",
        input_schema=lambda: TASK_OUTPUT_INPUT_SCHEMA,
        output_schema=None,
        is_enabled=lambda context: True,
        is_read_only=lambda payload=None: True,
        is_concurrency_safe=lambda payload=None: True,
        max_result_size_chars=float("inf"),
        backgrounding="never",
        remote_execution=False,
        deciding_input_fields=("task_id",),
        priority=50,
        create=lambda context: TaskOutputInstance(task_output, context, permissions, shell),
    )

    task_stop = ToolDefinition(
        registry_tool_id=TASK_STOP_TOOL_ID,
        name="TaskStop",
        aliases=("KillShell", "KillBash"),
        source="builtin",
        namespace="builtin",
        rule_content_field="task_id",
        search_hint="stop background task, kill shell",
        description=lambda: TASK_STOP_DESCRIPTION,
        prompt=lambda: "Use TaskStop to terminate a background task started by Bash.",
        input_schema=lambda: TASK_STOP_INPUT_SCHEMA,
        output_schema=None,
        is_enabled=lambda context: True,
        is_read_only=lambda payload=None: False,
        is_concurrency_safe=lambda payload=None: False,
        max_result_size_chars=10_000,
        backgrounding="never",
        remote_execution=False,
        deciding_input_fields=("task_id",),
        priority=50,
        create=lambda context: TaskStopInstance(task_stop, context, permissions, shell),
    )
    return [bash, task_output, task_stop]
