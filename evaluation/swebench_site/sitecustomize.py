"""Windows 下运行 SWE-bench harness 时强制 LF。

官方 harness 用 ``Path.write_text`` 写 ``eval.sh`` 和 ``patch.diff``。
Windows 的文本模式会把 ``\n`` 转成 ``\r\n``，容器里的 bash 会把 ``\r``
当成命令的一部分，导致 ``cd /testbed\\r``、``git apply`` 失败。

这个模块通过 ``PYTHONPATH`` 注入，不改官方 harness 源码，也不改判分标准：
只把写出的文本统一成 LF。
"""
from __future__ import annotations

import pathlib

_original_write_text = pathlib.Path.write_text


def _write_text_lf(self, data, encoding=None, errors=None, newline=None):
    if isinstance(data, str):
        data = data.replace("\r\n", "\n").replace("\r", "\n")
    return _original_write_text(self, data, encoding=encoding, errors=errors, newline="\n")


pathlib.Path.write_text = _write_text_lf
