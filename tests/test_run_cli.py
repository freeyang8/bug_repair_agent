"""CLI 参数解析：规范里的全部写法都要能识别。"""
import os

import pytest

import run
from workspace import config as workspace_config


@pytest.mark.parametrize(
    "argv,expected",
    [
        ([], (None, False, None, False)),
        (["--debug"], (True, False, None, False)),
        (["-d"], (True, False, None, False)),
        (["--debug=api"], ("api", False, None, False)),
        (["-d2e"], (None, True, None, False)),
        (["--debug-to-stderr"], (None, True, None, False)),
        (["--debug-file", "x.txt"], (None, False, "x.txt", False)),
        (["--debug-file", "x.txt", "-d2e", "--hard-fail"], (None, True, "x.txt", True)),
        (["--debug", "--hard-fail"], (True, False, None, True)),
    ],
)
def test_parser(argv, expected):
    args = run.build_parser().parse_args(argv)
    assert (args.debug, args.debug_to_stderr, args.debug_file, args.hard_fail) == expected


def test_host_port_defaults():
    args = run.build_parser().parse_args([])
    assert args.host == "127.0.0.1"
    assert args.port == 8000


def test_workspace_flag_defaults():
    args = run.build_parser().parse_args([])
    assert args.cwd is None
    assert args.add_dir == []
    assert args.restricted is False
    assert args.permission_mode is None
    assert args.trust is None


def test_add_dir_is_repeatable():
    args = run.build_parser().parse_args(["--add-dir", "a", "--add-dir", "b"])
    assert args.add_dir == ["a", "b"]


def test_untrust_alias():
    assert run.build_parser().parse_args(["--untrust"]).trust == "untrusted"


def test_permission_modes_match_tool_runtime():
    """CLI 里的模式常量不能和运行时漂移。"""
    import tool_runtime

    assert tuple(run.PERMISSION_MODES) == tuple(tool_runtime.PERMISSION_MODES)


def test_apply_workspace_env(tmp_path, monkeypatch):
    for key in (
        workspace_config.ENV_CWD,
        workspace_config.ENV_ORIGINAL_CWD,
        workspace_config.ENV_ADD_DIRS,
        workspace_config.ENV_RESTRICTED,
        workspace_config.ENV_PERMISSION_MODE,
        workspace_config.ENV_TRUST,
        workspace_config.ENV_RULES_CLI,
    ):
        monkeypatch.delenv(key, raising=False)

    extra = tmp_path / "extra"
    extra.mkdir()
    args = run.build_parser().parse_args(
        [
            "--cwd",
            str(tmp_path),
            "--add-dir",
            str(extra),
            "--restricted",
            "--permission-mode",
            "plan",
            "--untrust",
        ]
    )
    run.apply_workspace_env(args)

    assert os.environ[workspace_config.ENV_CWD] == str(tmp_path.resolve())
    assert os.environ[workspace_config.ENV_ADD_DIRS] == str(extra.resolve())
    assert os.environ[workspace_config.ENV_RESTRICTED] == "1"
    assert os.environ[workspace_config.ENV_PERMISSION_MODE] == "plan"
    assert os.environ[workspace_config.ENV_TRUST] == "untrusted"
    assert workspace_config.ENV_ORIGINAL_CWD in os.environ


def test_rule_flags_become_json(monkeypatch):
    import json

    monkeypatch.delenv(workspace_config.ENV_RULES_CLI, raising=False)
    args = run.build_parser().parse_args(
        ["--allow", "Bash(pytest:*)", "--ask", "Write(//x.txt)", "--deny", "Bash(rm:*)"]
    )
    run.apply_workspace_env(args)
    data = json.loads(os.environ[workspace_config.ENV_RULES_CLI])
    assert data == [
        {"behavior": "allow", "rule": "Bash(pytest:*)"},
        {"behavior": "ask", "rule": "Write(//x.txt)"},
        {"behavior": "deny", "rule": "Bash(rm:*)"},
    ]
