"""子代理类型注册表：内置 general-purpose / explore / plan。

一个类型 = 一套固定契约（系统提示词 + 工具 allowlist + turn 预算 + 能否再嵌套）。
刻意不做配置文件定义：类型少而稳定，写死在代码里比读配置更好审。

本模块不 import tool_runtime / agent_loop，只依赖标准库，避免循环 import。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

# 允许的最大嵌套深度：0 = 主代理，1 = 子代理，2 = 孙代理（不能再派发）
MAX_SUBAGENT_DEPTH = 2

# Task 工具自己的名字：runner 用它判断"这一层还该不该给子代理发 Task"
TASK_TOOL_NAME = "Task"


class SubagentTypeError(Exception):
    """未知类型、类型定义不合法等。"""

    code = "subagent_type_error"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.message = str(message)
        if code:
            self.code = code


@dataclass(frozen=True)
class SubagentType:
    """子代理类型的静态契约。

    tool_names 为 None 表示"注册表里全部工具"（general-purpose 需要含 Task 才能嵌套）；
    给元组则按名字 allowlist 过滤，顺序不影响结果。
    """

    name: str
    description: str
    system_prompt: str
    tool_names: tuple[str, ...] | None
    max_turns: int
    can_nest: bool

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise SubagentTypeError("subagent type requires a name")
        if int(self.max_turns) < 1:
            raise SubagentTypeError(f"subagent type {self.name!r} requires max_turns >= 1")


GENERAL_PURPOSE_PROMPT = (
    "你是主代理派出的子代理（general-purpose）。\n\n"
    "## 工作方式\n"
    "- 只在被派发的任务范围内工作，不要顺手扩大范围。\n"
    "- 需要事实就自己用工具查；父代理看不到你的中间过程，也不会回答你的提问。\n"
    "- 改动要最小：先读再改，改完自己验证。\n\n"
    "## 交付\n"
    "- 最后一轮不要再调用工具，直接输出完整报告。\n"
    "- 报告包含：做了什么、结论、涉及的文件与关键命令、未解决的问题。\n"
    "- 这份报告是父代理唯一能看到的产物；不要用 Write 写 REPORT/SUMMARY 之类的文件。"
)

EXPLORE_PROMPT = (
    "你是主代理派出的只读探索子代理（explore）。\n\n"
    "## 工作方式\n"
    "- 只能读（Read / Glob / Grep / TaskOutput），不要尝试修改或执行任何东西。\n"
    "- 目标是用尽量少的调用定位事实：某段逻辑在哪、怎么实现的、谁在调用它。\n"
    "- 不要做方案设计，也不要做没被问到的扩展调查。\n\n"
    "## 交付\n"
    "- 最后一轮直接输出报告：结论在前，证据在后（文件路径:行号 + 关键片段）。\n"
    "- 找不到就明确说找不到，不要猜。"
)

PLAN_PROMPT = (
    "你是主代理派出的规划子代理（plan）。\n\n"
    "## 工作方式\n"
    "- 只读：先把现状读清楚，再给计划；不要修改任何文件。\n"
    "- 计划要能直接执行：每一步都写明改哪个文件、改什么、怎么验证。\n\n"
    "## 交付\n"
    "- 最后一轮直接输出报告，结构：目标 → 现状（带证据） → 分步计划 → 风险与回退。\n"
    "- 计划里不要出现「大概」「可能」这类没有依据的步骤。"
)

BUILTIN_TYPES: tuple[SubagentType, ...] = (
    SubagentType(
        name="general-purpose",
        description="通用子代理：可读写、可执行命令，适合需要动手完成的多步任务。",
        system_prompt=GENERAL_PURPOSE_PROMPT,
        tool_names=None,
        max_turns=50,
        can_nest=True,
    ),
    SubagentType(
        name="explore",
        description="只读探索子代理：定位代码与事实，不写文件、不执行命令。",
        system_prompt=EXPLORE_PROMPT,
        tool_names=("Read", "Glob", "Grep", "TaskOutput"),
        max_turns=30,
        can_nest=False,
    ),
    SubagentType(
        name="plan",
        description="只读规划子代理：读现状并产出可执行的步骤计划。",
        system_prompt=PLAN_PROMPT,
        tool_names=("Read", "Glob", "Grep", "TaskOutput"),
        max_turns=20,
        can_nest=False,
    ),
)


class SubagentTypeRegistry:
    """类型查询入口；未知类型直接报错，不静默降级成 general-purpose。"""

    def __init__(self, types: Iterable[SubagentType] | None = None) -> None:
        self._types: dict[str, SubagentType] = {}
        for item in (BUILTIN_TYPES if types is None else types):
            self.register(item)

    def register(self, item: SubagentType) -> SubagentType:
        key = item.name.strip().lower()
        if key in self._types:
            raise SubagentTypeError(f"duplicate subagent type: {item.name!r}")
        self._types[key] = item
        return item

    def get(self, name: str) -> SubagentType:
        key = str(name or "").strip().lower()
        item = self._types.get(key)
        if item is None:
            known = ", ".join(sorted(self._types)) or "(none)"
            raise SubagentTypeError(
                f"unknown subagent type: {name!r}; available: {known}",
                code="unknown_subagent_type",
            )
        return item

    def all(self) -> tuple[SubagentType, ...]:
        return tuple(self._types.values())

    def names(self) -> tuple[str, ...]:
        return tuple(item.name for item in self._types.values())

    def __contains__(self, name: object) -> bool:
        return str(name or "").strip().lower() in self._types

    def __len__(self) -> int:
        return len(self._types)


_default_registry: SubagentTypeRegistry | None = None


def defaultRegistry() -> SubagentTypeRegistry:
    global _default_registry
    if _default_registry is None:
        _default_registry = SubagentTypeRegistry()
    return _default_registry


def getSubagentType(name: str) -> SubagentType:
    return defaultRegistry().get(name)


# ---------------------------------------------------------------- runner 注入
# 沿用项目既有 provider 模式（setWorkspacePromptProvider / setShellNotificationProvider）：
# 工具注册发生在 runtime 装配期，而 runner 需要已装配好的 dispatcher，只能后置注入。

_runner_provider = None


def setRunnerProvider(provider) -> None:
    """注册子代理执行器；传 None 表示卸载（测试收尾用）。"""
    global _runner_provider
    _runner_provider = provider


def getSubagentRunner():
    """取当前执行器；未装配时返回 None，由 Task 工具给出可读错误。"""
    return _runner_provider
