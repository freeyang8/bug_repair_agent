"""Mock LLM 端到端：模型 → Bash tool_call → Dispatcher → 权限 → ShellRuntime → 真跑 pytest。

不联网、不调真实模型、不花 token。用在烧 token 的 SWE-bench 评测之前，
确认「只读测试」这条路径是真的通的，而不是只在权限函数里返回 allow。
"""
import importlib.util
import os
import sys
from pathlib import Path

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

import agent_logging
from fakes import build_app
from tool_runtime import build_default_runtime
from tool_runtime.permissions import PermissionRule

ROOT = Path(__file__).resolve().parent.parent


def _load_runner():
    """加载评测脚本，取它真正的白名单，避免测试里抄一份会漂移的副本。"""
    spec = importlib.util.spec_from_file_location(
        "langfuse_swebench_for_e2e", ROOT / "scripts" / "langfuse_swebench.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["langfuse_swebench_for_e2e"] = module
    spec.loader.exec_module(module)
    return module


class ScriptedModel(BaseChatModel):
    script: list = Field(default_factory=list)
    calls: int = 0

    def bind_tools(self, tools, **kwargs):
        return self

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        index = min(self.calls, len(self.script) - 1)
        self.calls += 1
        return ChatResult(generations=[ChatGeneration(message=self.script[index])])


def _tool_call(call_id, command):
    return AIMessage(
        content="",
        tool_calls=[{"id": call_id, "name": "Bash", "args": {"command": command}}],
    )


def _make_repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_x.py").write_text(
        "def test_ok():\n    assert 1 + 1 == 2\n", encoding="utf-8"
    )
    return repo


def _run(tmp_path, command, *, eval_allowlist):
    """跑一次「模型发一条 Bash 指令」的完整链路，返回 (工具结果文本, 执行记录)。"""
    rules = []
    if eval_allowlist:
        runner = _load_runner()
        rules = [
            PermissionRule("allow", tool, pattern)
            for tool, pattern in runner.EVAL_ALLOW_RULES
        ]
    runtime = build_default_runtime(cwd=tmp_path, rules=rules)
    if eval_allowlist:
        runtime.permissions.test_runs_read_only = True

    model = ScriptedModel(script=[_tool_call("call_bash", command), AIMessage(content="done")])
    graph = build_app(model, tools=runtime.tools)
    with agent_logging.turnScope(agent_logging.LogContext(session_id="bash-e2e")):
        result = graph.invoke(
            {"messages": [("user", "跑测试")]},
            {"configurable": {"thread_id": "bash-e2e"}},
        )
    tool_message = next(m for m in result["messages"] if m.type == "tool")
    return str(tool_message.content), list(runtime.dispatcher.records)


def test_eval_allowlist_runs_read_only_tests(tmp_path, monkeypatch):
    """评测白名单 + 只读测试开关：cd 链式写法真的能跑起来并拿到 pytest 输出。"""
    _make_repo(tmp_path)
    # 让沙箱里的 `python` 指向当前解释器（它一定装了 pytest）
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])

    text, records = _run(tmp_path, "cd repo && python -m pytest tests/test_x.py -q", eval_allowlist=True)

    assert "requires approval" not in text, text
    assert "1 passed" in text, text
    assert [record.name for record in records] == ["Bash"]
    assert records[0].ok is True


def test_without_switch_the_same_command_is_refused(tmp_path, monkeypatch):
    """不打开开关：同样的命令在评测里会落到 ask，而没有审批通道 → 拒绝。"""
    _make_repo(tmp_path)
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])

    text, records = _run(
        tmp_path, "cd repo && python -m pytest tests/test_x.py -q", eval_allowlist=False
    )

    assert "requires approval" in text, text
    assert not any(record.ok for record in records)


def test_write_flags_are_still_refused(tmp_path, monkeypatch):
    """带写文件参数就不算只读测试：放行规则不能把它一起带过去。"""
    _make_repo(tmp_path)
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])

    text, records = _run(
        tmp_path,
        "cd repo && python -m pytest tests/test_x.py --basetemp=out -q",
        eval_allowlist=True,
    )

    assert "requires approval" in text, text
    assert not any(record.ok for record in records)
