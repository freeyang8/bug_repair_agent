"""系统提示注入：工作空间段落每次模型调用现取，压缩后不会丢，模型改不了范围。"""
from types import SimpleNamespace

import pytest

import agent_loop
import workspace


@pytest.fixture(autouse=True)
def _reset_provider():
    yield
    agent_loop.setWorkspacePromptProvider(None)


def test_prompt_without_provider_is_base_prompt():
    assert agent_loop.buildSystemPrompt() == agent_loop.SYSTEM_PROMPT


def test_provider_output_is_appended_and_refreshed_each_call():
    calls = []

    def provider():
        calls.append(1)
        return f"## 工作空间\n当前工作目录：{len(calls)}"

    agent_loop.setWorkspacePromptProvider(provider)
    first = agent_loop.buildSystemPrompt()
    second = agent_loop.buildSystemPrompt()

    assert agent_loop.SYSTEM_PROMPT in first
    assert "当前工作目录：1" in first
    # 第二次重新取值：上下文被压缩后这段信息依然在
    assert "当前工作目录：2" in second


def test_provider_failure_falls_back_to_base_prompt():
    def boom():
        raise RuntimeError("workspace unavailable")

    agent_loop.setWorkspacePromptProvider(boom)
    assert agent_loop.buildSystemPrompt() == agent_loop.SYSTEM_PROMPT


def test_provider_empty_result_keeps_prompt_clean():
    agent_loop.setWorkspacePromptProvider(lambda: "   ")
    assert agent_loop.buildSystemPrompt() == agent_loop.SYSTEM_PROMPT


def test_prompt_block_describes_roots_and_restrictions(tmp_path):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    extra = tmp_path / "extra"
    extra.mkdir()
    manager = workspace.WorkspaceManager(cwd=cwd, persist=lambda *args: None)
    manager.add_directory("s1", extra)
    manager.update_permissions("s1", restricted=True)

    block = manager.prompt_block("s1")
    assert str(cwd) in block
    assert str(extra) in block
    assert "restricted" in block
    assert "/add-dir" in block


def test_prompt_block_mentions_trust(tmp_path):
    manager = workspace.WorkspaceManager(
        cwd=tmp_path, trust_status="untrusted", persist=lambda *args: None
    )
    block = manager.prompt_block("s1")
    assert "不可信" in block
