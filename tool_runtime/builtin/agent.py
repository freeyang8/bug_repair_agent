"""Task 工具：主代理派发一个子代理（同步阻塞）。

契约（对应执行计划 D4/D5）：
  - 子代理只把最终 report 作为工具结果回来，中间 tool 调用对父级不可见
  - 子代理的工具调用仍走同一个 ToolDispatcher：权限、hook、审计全部生效
  - 对 subagent_runtime 只做函数级 import：tool_runtime 是底层，不能反向依赖它

工具元数据：general-purpose 会写文件，无法静态判定只读 → is_read_only=False，
因此不参与并发批量；report 由 ResultManager 按 max_result_size_chars 截断。
"""
from __future__ import annotations

from ..types import (
    PermissionResult,
    ToolContext,
    ToolDefinition,
    ToolResult,
    ToolUse,
    ValidationResult,
)
from .common import BaseToolInstance

TASK_TOOL_ID = "builtin.subagent.task"

MAX_PROMPT_CHARS = 20_000
MAX_DESCRIPTION_CHARS = 200
MAX_REPORT_CHARS = 20_000

TASK_DESCRIPTION = (
    "Dispatch a subagent to complete one self-contained task, and get back only its final report. "
    "子代理有独立上下文与工具集，中间过程你看不到，也无法向它追问。"
    "subagent_type: general-purpose（可读写、可执行）/ explore（只读定位事实）/ "
    "plan（只读，产出步骤计划）。长任务用 run_in_background=true 立即拿到 task_id，"
    "之后用 TaskOutput 读报告、TaskStop 停止。"
)

TASK_PROMPT = (
    "Task 派出去的子代理看不到当前对话：prompt 必须自带背景、目标、边界和交付格式。"
    "探索类问题用 explore，方案类问题用 plan，需要动手改代码才用 general-purpose。"
    "同步执行会阻塞当前轮；预计耗时较长时用 run_in_background=true。"
)

TASK_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "subagent_type": {"type": "string"},
        "task_id": {"type": "string"},
        "status": {
            "type": "string",
            "enum": ["running", "completed", "max_turns", "killed", "error"],
        },
        "turns": {"type": "integer"},
        "report": {"type": "string"},
        "subagent_session_id": {"type": "string"},
        "backgrounded": {"type": "boolean"},
    },
    "required": ["subagent_type", "task_id", "status", "report"],
}


def _inputSchema() -> dict:
    """类型枚举从注册表现取：内置类型变了，schema 跟着变，不用改两处。"""
    from subagent_runtime.types import defaultRegistry

    return {
        "type": "object",
        "properties": {
            "subagent_type": {
                "type": "string",
                "enum": list(defaultRegistry().names()),
                "description": "Subagent type: general-purpose / explore / plan.",
            },
            "prompt": {
                "type": "string",
                "description": (
                    "Self-contained task brief: background, goal, boundaries, "
                    "and the exact shape of the report you want back."
                ),
            },
            "description": {
                "type": "string",
                "description": "Short human-readable label (3-5 words) for logs and task lists.",
            },
            "run_in_background": {
                "type": "boolean",
                "description": (
                    "Run the subagent in the background and return a task_id immediately. "
                    "Read the report later with TaskOutput, or stop it with TaskStop."
                ),
            },
        },
        "required": ["subagent_type", "prompt"],
        "additionalProperties": False,
    }


class TaskInstance(BaseToolInstance):
    def validate_input(self, payload: dict, context: ToolContext) -> ValidationResult:
        from subagent_runtime.types import (
            MAX_SUBAGENT_DEPTH,
            SubagentTypeError,
            defaultRegistry,
        )

        name = str(payload.get("subagent_type") or "").strip()
        if not name:
            return ValidationResult.failure("validation_error", "subagent_type must not be empty")
        try:
            defaultRegistry().get(name)
        except SubagentTypeError as exc:
            return ValidationResult.failure(exc.code, exc.message)

        prompt = str(payload.get("prompt") or "")
        if not prompt.strip():
            return ValidationResult.failure("validation_error", "prompt must not be empty")
        if len(prompt) > MAX_PROMPT_CHARS:
            return ValidationResult.failure(
                "validation_error", f"prompt is longer than {MAX_PROMPT_CHARS} characters"
            )

        description = payload.get("description")
        if description is not None and len(str(description)) > MAX_DESCRIPTION_CHARS:
            return ValidationResult.failure(
                "validation_error",
                f"description is longer than {MAX_DESCRIPTION_CHARS} characters",
            )

        depth = int(getattr(context, "subagent_depth", 0) or 0)
        if depth >= MAX_SUBAGENT_DEPTH:
            return ValidationResult.failure(
                "subagent_depth_exceeded",
                f"subagent nesting depth {depth} has reached the limit "
                f"({MAX_SUBAGENT_DEPTH}); do the work directly instead of dispatching",
            )
        return ValidationResult.success()

    def check_permissions(
        self, payload: dict, context: ToolContext, tool_use: ToolUse
    ) -> PermissionResult:
        # 派发本身不碰文件/命令；真正的写操作由子代理里逐个工具重新判权限
        return PermissionResult.allow(reason="subagent_dispatch")

    def call(self, payload: dict, context: ToolContext, parent_message=None) -> ToolResult:
        from subagent_runtime.types import SubagentTypeError, getSubagentRunner

        runner = getSubagentRunner()
        if runner is None:
            return ToolResult.error(
                "subagent_unavailable",
                "Subagent runtime is not configured in this session.",
            )

        subagent_type = str(payload.get("subagent_type") or "").strip()
        prompt = str(payload.get("prompt") or "")
        description = str(payload.get("description") or "")
        if payload.get("run_in_background"):
            from subagent_runtime.tasks import getSubagentTaskRegistry

            task = getSubagentTaskRegistry().start(
                runner, subagent_type, prompt, context, description=description
            )
            return ToolResult.ok(task.to_dict())

        try:
            run = runner.run(
                subagent_type,
                prompt,
                context,
                description=description,
            )
        except SubagentTypeError as exc:
            return ToolResult.error(exc.code, exc.message)

        data = run.to_dict()
        if not run.ok:
            return ToolResult.error(
                "subagent_failed",
                f"{subagent_type} subagent failed: {run.report or run.error}",
                data=data,
            )
        return ToolResult.ok(data)

    def success_text(self, result: ToolResult, payload: dict) -> str:
        data = result.data or {}
        if data.get("backgrounded"):
            task_id = data.get("task_id")
            return (
                f"[{data.get('subagent_type')} · started in background · task_id={task_id}]\n"
                f"Use TaskOutput(task_id='{task_id}') to read the report when it finishes; "
                f"TaskStop(task_id='{task_id}') to cancel."
            )
        header = (
            f"[{data.get('subagent_type')} · {data.get('status')} · "
            f"turns={data.get('turns')} · session={data.get('subagent_session_id')}]"
        )
        report = str(data.get("report") or "").strip() or "(empty report)"
        return f"{header}\n{report}"


def build_task_tool_definition(permissions=None) -> ToolDefinition:
    """Task 工具定义；runner 走 provider，装配完成后由 agent_loop / server 注入。"""
    definition = ToolDefinition(
        registry_tool_id=TASK_TOOL_ID,
        name="Task",
        aliases=(),
        source="builtin",
        namespace="builtin",
        rule_content_field="",
        search_hint="dispatch subagent, delegate task, explore codebase in a sub session",
        description=lambda: TASK_DESCRIPTION,
        prompt=lambda: TASK_PROMPT,
        input_schema=_inputSchema,
        output_schema=lambda: TASK_OUTPUT_SCHEMA,
        is_enabled=lambda context: True,
        is_read_only=lambda payload=None: False,
        is_concurrency_safe=lambda payload=None: False,
        max_result_size_chars=MAX_REPORT_CHARS,
        backgrounding="self",
        remote_execution=False,
        deciding_input_fields=("subagent_type", "prompt", "run_in_background"),
        priority=55,
        create=lambda context: TaskInstance(definition, context, permissions),
    )
    return definition
