"""CLI 入口：解析日志与工作空间参数后启动 uvicorn。

不带任何参数时行为与 `uvicorn server:api` 一致（三层日志默认全部关闭，Transcript 始终记录）。
工作空间参数通过环境变量传给服务进程：`uvicorn.run("server:api")` 会按字符串再导入一次模块，
进程内全局变量在 reload / 子进程场景下会丢，环境变量在两种启动方式下一致。
"""
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import agent_logging  # noqa: E402
from workspace import config as workspace_config  # noqa: E402

# 与 tool_runtime.types.PERMISSION_MODES 保持一致（tests/test_run_cli.py 有守护用例）
PERMISSION_MODES = ("default", "acceptEdits", "plan", "dontAsk", "auto", "bypassPermissions")
TRUST_STATUSES = ("trusted", "untrusted", "unknown")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bug_repair_agent",
        description="ReAct Agent 服务（Transcript / Debug Log / Error Log 三层日志 + Workspace）",
    )
    parser.add_argument(
        "--debug",
        nargs="?",
        const=True,
        default=None,
        metavar="FILTER",
        help="开启 Debug Log；给出 FILTER 时只保留 category 含该值的日志",
    )
    parser.add_argument("-d", dest="debug", action="store_const", const=True, help="同 --debug")
    parser.add_argument("--debug-to-stderr", action="store_true", help="Debug Log 同时输出到 stderr")
    parser.add_argument(
        "-d2e",
        dest="debug_to_stderr",
        action="store_const",
        const=True,
        help="同 --debug-to-stderr（同时开启 debug）",
    )
    parser.add_argument("--debug-file", default=None, metavar="PATH", help="指定 Debug Log 文件")
    parser.add_argument("--hard-fail", action="store_true", help="日志内部错误直接抛出（测试用）")
    parser.add_argument(
        "--cwd",
        default=None,
        metavar="PATH",
        help="初始工作目录（默认项目根目录）；original_cwd 仍记录进程启动目录",
    )
    parser.add_argument(
        "--add-dir",
        dest="add_dir",
        action="append",
        default=[],
        metavar="PATH",
        help="追加一个工作目录（可重复），等价于运行时 /add-dir",
    )
    parser.add_argument(
        "--restricted",
        action="store_true",
        help="只允许在工作目录内读写（工作目录外的读写一律拒绝）",
    )
    parser.add_argument(
        "--permission-mode",
        dest="permission_mode",
        default=None,
        choices=PERMISSION_MODES,
        help="权限模式（默认 acceptEdits）",
    )
    parser.add_argument(
        "--trust",
        default=None,
        choices=TRUST_STATUSES,
        help="项目可信状态：只有 trusted 才采纳项目级配置与 Hooks",
    )
    parser.add_argument(
        "--allow",
        action="append",
        default=[],
        metavar="RULE",
        help="允许规则，可重复。例：--allow 'Bash(pytest:*)'",
    )
    parser.add_argument(
        "--ask",
        action="append",
        default=[],
        metavar="RULE",
        help="询问规则，可重复。例：--ask 'Bash(git push:*)'",
    )
    parser.add_argument(
        "--deny",
        action="append",
        default=[],
        metavar="RULE",
        help="拒绝规则，可重复。例：--deny 'Bash(rm:*)'",
    )
    parser.add_argument(
        "--dangerously-skip-permissions",
        dest="dangerously_skip_permissions",
        action="store_true",
        help="打开 bypassPermissions 的额外开关；不加这个参数时该模式不可用",
    )
    parser.add_argument(
        "--untrust",
        dest="trust",
        action="store_const",
        const="untrusted",
        help="等价于 --trust untrusted",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    return parser


def _absolute(path: str) -> str:
    return str(Path(path).expanduser().resolve())


def bypassGuardError(args) -> str | None:
    """bypassPermissions 需要显式开关：返回错误文案，None 表示放行。"""
    if args.permission_mode == "bypassPermissions" and not args.dangerously_skip_permissions:
        return (
            "bypassPermissions requires --dangerously-skip-permissions "
            "(or BUG_REPAIR_AGENT_ALLOW_BYPASS=1)."
        )
    return None


def apply_workspace_env(args) -> None:
    """把 CLI 参数落成环境变量，由 server 的 lifespan 读取。"""
    os.environ.setdefault(workspace_config.ENV_ORIGINAL_CWD, os.getcwd())
    if args.dangerously_skip_permissions:
        os.environ[workspace_config.ENV_ALLOW_BYPASS] = "1"
    if args.cwd:
        os.environ[workspace_config.ENV_CWD] = _absolute(args.cwd)
    if args.add_dir:
        os.environ[workspace_config.ENV_ADD_DIRS] = os.pathsep.join(
            _absolute(item) for item in args.add_dir
        )
    if args.restricted:
        os.environ[workspace_config.ENV_RESTRICTED] = "1"
    if args.permission_mode:
        os.environ[workspace_config.ENV_PERMISSION_MODE] = args.permission_mode
    if args.trust:
        os.environ[workspace_config.ENV_TRUST] = args.trust
    rules = [
        {"behavior": behavior, "rule": text}
        for behavior, items in (
            ("allow", args.allow),
            ("ask", args.ask),
            ("deny", args.deny),
        )
        for text in items
    ]
    if rules:
        os.environ[workspace_config.ENV_RULES_CLI] = json.dumps(rules, ensure_ascii=False)


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    error = bypassGuardError(args)
    if error:
        print(error, file=sys.stderr)
        return 2
    agent_logging.applyCliFlags(
        debug=args.debug,
        debug_to_stderr=args.debug_to_stderr,
        debug_file=args.debug_file,
        hard_fail=args.hard_fail,
    )
    apply_workspace_env(args)
    import uvicorn

    uvicorn.run("server:api", host=args.host, port=args.port, workers=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
