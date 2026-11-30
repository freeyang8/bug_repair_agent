"""CLI 入口：解析日志相关参数后启动 uvicorn。

不带任何参数时行为与 `uvicorn server:api` 一致（三层日志默认全部关闭，Transcript 始终记录）。
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import agent_logging  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bug_repair_agent",
        description="ReAct Agent 服务（Transcript / Debug Log / Error Log 三层日志）",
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
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    agent_logging.applyCliFlags(
        debug=args.debug,
        debug_to_stderr=args.debug_to_stderr,
        debug_file=args.debug_file,
        hard_fail=args.hard_fail,
    )
    import uvicorn

    uvicorn.run("server:api", host=args.host, port=args.port, workers=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
