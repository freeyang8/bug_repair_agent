"""假 srt：让测试不依赖本机是否装了 sandbox-runtime。

调用形态与真 srt 一致：`<python> sandbox_fakes.py --settings <p> -c "<shell> <script>"`。
行为由 `FAKE_SRT_MODE` 决定：
  ok            记日志后真正执行命令
  fail_nostart  不执行命令，stderr 打一行错，退出码 2（模拟 srt 起不来）
  violations    执行命令，但往 stderr 追加一个 <sandbox_violations> 块
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path


def main(argv: list[str]) -> int:
    settings_path = argv[argv.index("--settings") + 1]
    command = argv[argv.index("-c") + 1]
    log_path = os.environ.get("FAKE_SRT_LOG")
    if log_path:
        payload = {
            "argv": argv,
            "command": command,
            "settings": json.loads(Path(settings_path).read_text(encoding="utf-8")),
            "settings_path": settings_path,
        }
        Path(log_path).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    mode = os.environ.get("FAKE_SRT_MODE", "ok")
    if mode == "fail_nostart":
        print("srt: failed to start the sandbox", file=sys.stderr)
        return 2
    if mode == "proxy_deny":
        print(
            "requests.exceptions.ProxyError: Tunnel connection failed: "
            "403 host is not on the allow list",
            file=sys.stderr,
        )
    if mode == "proxy_deny":
        print(
            "requests.exceptions.ProxyError: Tunnel connection failed: "
            "403 host is not on the allow list",
            file=sys.stderr,
        )
    if mode == "violations":
        print(
            "<sandbox_violations>\n"
            "deny network-outbound evil.example:443 (not in allowlist)\n"
            "deny read ~/.ssh/id_rsa\n"
            "</sandbox_violations>",
            file=sys.stderr,
        )
    return subprocess.run(command, shell=True).returncode


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
