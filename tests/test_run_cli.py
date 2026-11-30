"""CLI 参数解析：规范里的全部写法都要能识别。"""
import pytest

import run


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
