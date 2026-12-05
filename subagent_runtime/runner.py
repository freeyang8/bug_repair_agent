"""子代理执行器：在独立上下文里跑一张 ReAct 子图，只把最终 report 交回父级。

隔离靠三件事，都不需要新的基础设施：
  1. session_id 换成 `{parent}--sub-{token}` → transcript 按 session 天然分文件（sidechain）
  2. ToolContext.replace() 带上 subagent_depth → 工具表按深度收敛
  3. 每次 run 新建一张编译图 → 不和父图共用 checkpointer / 消息状态

子代理的工具调用仍走同一个 ToolDispatcher：权限、Pre/PostToolUse hook、审计、结果截断全部生效。
Stop hook 刻意不接：它是主循环的收尾闸门（diff guard 之类），拦在子代理身上只会让父级拿不到报告。
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass

from langchain_core.messages import HumanMessage

import agent_logging

from agent_graph import build_agent_graph
from tool_runtime.agent_bridge import build_runtime_tools
from tool_runtime.types import ToolContext

from .types import (
    MAX_SUBAGENT_DEPTH,
    TASK_TOOL_NAME,
    SubagentType,
    SubagentTypeError,
    SubagentTypeRegistry,
    defaultRegistry,
)

STATUS_COMPLETED = "completed"
STATUS_MAX_TURNS = "max_turns"
STATUS_ERROR = "error"
STATUS_KILLED = "killed"


class SubagentCancelled(Exception):
    """TaskStop 置位取消标记后，在下一次模型调用前中止子代理。"""


@dataclass
class SubagentRun:
    """一次子代理执行的结果；字段与 Task 工具返回的 ToolResult.data 一一对应。"""

    subagent_type: str
    task_id: str
    status: str
    turns: int
    report: str
    subagent_session_id: str
    max_turns: int
    tool_names: tuple[str, ...] = ()
    description: str = ""
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status != STATUS_ERROR

    def to_dict(self) -> dict:
        data = {
            "subagent_type": self.subagent_type,
            "task_id": self.task_id,
            "status": self.status,
            "turns": self.turns,
            "report": self.report,
            "subagent_session_id": self.subagent_session_id,
            "max_turns": self.max_turns,
            "tools": list(self.tool_names),
        }
        if self.description:
            data["description"] = self.description
        if self.error:
            data["error"] = self.error
        return data


class SubagentRunner:
    """同步执行器（P0）。后台模式在 P1 另开注册表，不在这里加分支。"""

    def __init__(
        self,
        model,
        *,
        registry: SubagentTypeRegistry | None = None,
        dispatcher=None,
        max_depth: int = MAX_SUBAGENT_DEPTH,
    ) -> None:
        self.model = model
        self.registry = registry or defaultRegistry()
        self.dispatcher = dispatcher
        self.max_depth = int(max_depth)

    # ---------------------------------------------------------- 公开入口

    def run(
        self,
        subagent_type: str,
        prompt: str,
        parent_context: ToolContext,
        *,
        description: str = "",
        task_id: str | None = None,
        cancel_event=None,
    ) -> SubagentRun:
        type_def = self.registry.get(subagent_type)
        dispatcher = self._dispatcher()

        parent_session = str(getattr(parent_context, "session_id", None) or "adhoc")
        parent_depth = int(getattr(parent_context, "subagent_depth", 0) or 0)
        if parent_depth >= self.max_depth:
            # 第二道防线：工具表已经把 Task 摘掉了，这里再硬拒一次
            raise SubagentTypeError(
                f"subagent nesting depth {parent_depth} has reached the limit "
                f"({self.max_depth}); do the work directly instead of dispatching",
                code="subagent_depth_exceeded",
            )

        token = uuid.uuid4().hex[:8]
        task_id = str(task_id or f"sub-{token}")
        sub_session_id = f"{parent_session}--sub-{token}"
        sub_context = self._subContext(parent_context, sub_session_id, parent_depth + 1)

        definitions = self._definitions(type_def, sub_context.subagent_depth)
        tools = build_runtime_tools(dispatcher, lambda: sub_context, definitions)
        graph = build_agent_graph(
            self._modelProvider(cancel_event),
            tools,
            self._promptProvider(type_def, sub_context),
            cwd_provider=lambda: str(sub_context.cwd),
            default_max_turns=type_def.max_turns,
        )

        agent_logging.recordTranscript(
            sub_session_id,
            {"type": "user", "message": {"role": "user", "content": str(prompt)}},
        )

        status = STATUS_COMPLETED
        turns = 0
        report = ""
        error = ""
        try:
            result = graph.invoke(
                {
                    "messages": [HumanMessage(content=str(prompt))],
                    "max_turns": type_def.max_turns,
                },
                {
                    "configurable": {"thread_id": sub_session_id},
                    "recursion_limit": max(25, type_def.max_turns * 2 + 10),
                },
            )
            messages = result.get("messages") or []
            turns = int(result.get("turns", 0) or 0)
            report = _lastReport(messages)
            if result.get("budget_exhausted"):
                status = STATUS_MAX_TURNS
        except SubagentCancelled as exc:
            status = STATUS_KILLED
            error = str(exc)
            report = "Subagent run was cancelled by TaskStop before completion."
        except Exception as exc:  # noqa: BLE001 - 子代理失败不能拖垮父图
            status = STATUS_ERROR
            error = f"{type(exc).__name__}: {exc}"
            report = error

        agent_logging.recordTranscript(
            sub_session_id,
            {"type": "assistant", "message": {"role": "assistant", "content": report}},
        )

        return SubagentRun(
            subagent_type=type_def.name,
            task_id=task_id,
            status=status,
            turns=turns,
            report=report,
            subagent_session_id=sub_session_id,
            max_turns=type_def.max_turns,
            tool_names=tuple(definition.name for definition in definitions),
            description=str(description or ""),
            error=error,
        )

    # ---------------------------------------------------------- 内部

    def _dispatcher(self):
        if self.dispatcher is None:
            raise SubagentTypeError(
                "subagent runner has no dispatcher; build it with SubagentRunner(model=..., "
                "dispatcher=runtime.dispatcher)",
                code="subagent_unavailable",
            )
        return self.dispatcher

    @staticmethod
    def _subContext(parent_context: ToolContext, session_id: str, depth: int) -> ToolContext:
        """cwd / 权限模式 / 追加目录全部从父上下文继承，不查 workspace_manager。"""
        return parent_context.replace(
            session_id=session_id,
            subagent_depth=depth,
            # 复用 Write 已有的护栏：带这个 feature 时不许写 REPORT/SUMMARY 之类的报告文件
            features=frozenset(parent_context.features) | {"subagent"},
        )

    def _modelProvider(self, cancel_event):
        """每次思考前检查取消标记：TaskStop 后不必等当前子图自然结束。"""

        def provider():
            if cancel_event is not None and cancel_event.is_set():
                raise SubagentCancelled("subagent cancelled by TaskStop")
            return self.model

        return provider

    @staticmethod
    def _promptProvider(type_def: SubagentType, context: ToolContext):
        text = f"{type_def.system_prompt}\n\n## 工作目录\n{context.cwd}"

        def provider(messages=None) -> str:
            return text

        return provider

    def _definitions(self, type_def: SubagentType, depth: int) -> list:
        """按类型 allowlist 过滤；深度到顶或类型不可嵌套时摘掉 Task（第一道防线）。"""
        definitions = list(self._dispatcher().registry.all())
        if type_def.tool_names is not None:
            allowed = {name.strip().lower() for name in type_def.tool_names}
            definitions = [
                item for item in definitions if item.name.strip().lower() in allowed
            ]
        if depth >= self.max_depth or not type_def.can_nest:
            definitions = [item for item in definitions if item.name != TASK_TOOL_NAME]
        return definitions


def _lastReport(messages) -> str:
    """取最后一条有文本的 AIMessage：正常收尾是报告，budget 触顶是预算提示。"""
    for message in reversed(list(messages or [])):
        if getattr(message, "type", None) != "ai":
            continue
        if getattr(message, "tool_calls", None):
            continue
        text = _text(message.content)
        if text.strip():
            return text
    return ""


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(block.get("text") or "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
    return str(content or "")
