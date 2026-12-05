"""细粒度工具：Glob/Grep/NotebookEdit/TodoWrite 与工具 profile。"""
from __future__ import annotations

import json

from tool_runtime import build_default_runtime
from tool_runtime.rule_store import CANONICAL_TOOLS
from tool_runtime.tool_profile import parse_profile, profile_enabled


def _runtime(tmp_path, profile):
    return build_default_runtime(
        cwd=tmp_path,
        session_id=f"gran-{profile}",
        tool_profile=profile,
    )


def _call(runtime, name, payload):
    definition = runtime.registry.resolve(name)
    context = runtime.context_for_call()
    return definition.create(context).call(payload, context)


def test_profile_controls_registered_tool_count(tmp_path):
    # core 现在是 11 个：10 个原有 + Task（子代理派发常驻，不属于可选 profile）
    assert len(_runtime(tmp_path, "core").registry.names()) == 11
    assert len(_runtime(tmp_path, "search").registry.names()) == 13
    assert len(_runtime(tmp_path, "notebook").registry.names()) == 12
    assert len(_runtime(tmp_path, "todo").registry.names()) == 12
    assert len(_runtime(tmp_path, "search,notebook,todo").registry.names()) == 15
    assert profile_enabled("search", "search,todo")
    assert not profile_enabled("notebook", "search,todo")
    assert parse_profile("all") == {"all"}


def test_glob_and_grep(tmp_path):
    (tmp_path / "a.py").write_text("needle\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("other needle\n", encoding="utf-8")
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "c.py").write_text("needle\n", encoding="utf-8")

    runtime = _runtime(tmp_path, "search")
    glob = _call(runtime, "Glob", {"pattern": "**/*.py"})
    assert not glob.is_error
    names = {path.replace("\\", "/").rsplit("/", 1)[-1] for path in glob.data["files"]}
    assert names == {"a.py", "c.py"}

    grep = _call(runtime, "Grep", {"pattern": "needle", "include": "*.py"})
    assert not grep.is_error
    assert grep.data["count"] == 2
    assert {match["line"] for match in grep.data["matches"]} == {1}


def test_notebook_edit_replaces_cell(tmp_path):
    notebook = {
        "cells": [
            {
                "cell_type": "code",
                "id": "cell-a",
                "metadata": {},
                "source": "print('old')\n",
                "execution_count": None,
                "outputs": [],
            },
            {
                "cell_type": "markdown",
                "id": "cell-b",
                "metadata": {},
                "source": "# title\n",
            },
        ],
        "metadata": {},
        "nbformat": 4,
        "nbformat_minor": 5,
    }
    path = tmp_path / "demo.ipynb"
    path.write_text(json.dumps(notebook), encoding="utf-8")

    runtime = _runtime(tmp_path, "notebook")
    read = _call(runtime, "Read", {"file_path": str(path)})
    assert not read.is_error
    edited = _call(
        runtime,
        "NotebookEdit",
        {
            "notebook_path": str(path),
            "cell_id": "cell-a",
            "new_source": "print('new')\n",
            "edit_mode": "replace",
        },
    )
    assert not edited.is_error, edited.message
    updated = json.loads(path.read_text(encoding="utf-8"))
    assert updated["cells"][0]["source"] == "print('new')\n"
    assert updated["cells"][1]["id"] == "cell-b"


def test_todo_write_replaces_checklist(tmp_path):
    runtime = _runtime(tmp_path, "todo")
    first = _call(
        runtime,
        "TodoWrite",
        {"todos": [{"content": "step 1", "status": "in_progress"}]},
    )
    assert not first.is_error
    assert first.data["count"] == 1
    second = _call(
        runtime,
        "TodoWrite",
        {"todos": [{"content": "step 1", "status": "completed"}]},
    )
    assert not second.is_error
    assert second.data["todos"][0]["status"] == "completed"


def test_canonical_names_cover_all_native_tools():
    expected = {
        "Bash",
        "Read",
        "Write",
        "Edit",
        "Glob",
        "Grep",
        "NotebookEdit",
        "WebFetch",
        "WebSearch",
        "Task",
        "TodoWrite",
        "TaskCreate",
        "TaskUpdate",
        "TaskGet",
        "TaskList",
        "TaskOutput",
        "TaskStop",
        "Skill",
        "REPL",
        "JavaScript",
        "AskUserQuestion",
        "ToolSearch",
        "SendUserMessage",
        "PowerShell",
    }
    assert expected == set(CANONICAL_TOOLS)
