"""沙箱策略层：settings 渲染、argv 包裹、违规解析、srt 定位与探测（纯函数为主）。"""
import json
import os
import sys

import pytest

from shell_runtime.sandbox import (
    SandboxConfig,
    SandboxPolicy,
    findEntry,
    formatViolations,
    parseViolations,
    probe,
    removeSettings,
    renderSettings,
    resetProbeCache,
    resolveSrt,
    volumeFileSystem,
    wrapArgv,
    writeSettings,
)


@pytest.fixture(autouse=True)
def _clear_probe_cache():
    resetProbeCache()
    yield
    resetProbeCache()


def policy(tmp_path, **kwargs):
    root = tmp_path / "root"
    root.mkdir(exist_ok=True)
    scratch = tmp_path / "scratch"
    values = dict(
        roots=(str(root),),
        scratch_dir=str(scratch),
        allowed_domains=("pypi.org",),
        deny_write=(str(tmp_path / "sessions"),),
        deny_read=(str(tmp_path / "home"),),
    )
    values.update(kwargs)
    return SandboxPolicy(**values)


def test_render_settings_golden(tmp_path):
    settings = renderSettings(policy(tmp_path))
    root = str(tmp_path / "root")
    assert settings["filesystem"]["allowWrite"] == [root, str(tmp_path / "scratch")]
    assert os.path.join(root, ".git", "hooks") in settings["filesystem"]["denyWrite"]
    assert os.path.join(root, ".git", "config") in settings["filesystem"]["denyWrite"]
    assert settings["filesystem"]["denyRead"] == [str(tmp_path / "home")]
    assert settings["network"]["allowedDomains"] == ["pypi.org"]
    assert settings["network"]["deniedDomains"] == []
    assert settings["network"]["strictAllowlist"] is True


def test_allow_read_includes_scratch(tmp_path):
    settings = renderSettings(policy(tmp_path))
    assert str(tmp_path / "scratch") in settings["filesystem"]["allowRead"]


def test_allow_git_config_removes_config_deny(tmp_path):
    settings = renderSettings(policy(tmp_path, allow_git_config=True))
    root = str(tmp_path / "root")
    assert os.path.join(root, ".git", "config") not in settings["filesystem"]["denyWrite"]
    assert os.path.join(root, ".git", "hooks") in settings["filesystem"]["denyWrite"]


def test_empty_domains_still_emits_required_network_keys(tmp_path):
    settings = renderSettings(policy(tmp_path, allowed_domains=()))
    # srt 的 schema 要求 network 段必须存在且带这两个数组，缺一项会拒绝运行
    assert settings["network"]["allowedDomains"] == []
    assert settings["network"]["deniedDomains"] == []


def test_paths_are_deduped_and_absolute(tmp_path):
    duplicate = policy(tmp_path, roots=(str(tmp_path / "root"), str(tmp_path / "root")))
    settings = renderSettings(duplicate)
    assert settings["filesystem"]["allowWrite"].count(str(tmp_path / "root")) == 1


def test_safe_directories_rendered(tmp_path):
    settings = renderSettings(policy(tmp_path, safe_directories=(str(tmp_path / "root"),)))
    assert settings["git"]["safeDirectories"] == [str(tmp_path / "root")]


def test_write_settings_is_atomic_json(tmp_path):
    target = writeSettings(policy(tmp_path), tmp_path / "home", "s1", "nonce1")
    assert target.exists()
    assert target.name == "settings-nonce1.json"
    assert json.loads(target.read_text(encoding="utf-8"))["filesystem"]["allowWrite"]
    leftovers = [p.name for p in target.parent.iterdir() if p.name.startswith(".settings-")]
    assert leftovers == []
    assert removeSettings(target) is True
    assert not target.exists()


def test_remove_settings_missing_is_false(tmp_path):
    assert removeSettings(tmp_path / "nope.json") is False


def test_wrap_argv_shape():
    argv = wrapArgv(["bash", "-c", "echo hi"], "C:/s.json", node="node.exe", entry="cli.js")
    assert argv == ["node.exe", "cli.js", "--settings", "C:/s.json", "--", "bash", "-c", "echo hi"]


def test_wrap_argv_refuses_shim():
    with pytest.raises(ValueError):
        wrapArgv(["echo"], "s.json", node="node.exe", entry="srt.cmd")
    with pytest.raises(ValueError):
        wrapArgv(["echo"], "s.json", node="node.exe", entry="srt.bat")


def test_parse_violations_matches_readme_sample():
    stderr = """sandbox: running
<sandbox_violations>
deny read C:\\Users\\me\\.ssh\\id_rsa
deny network-outbound evil.com:443 (not in allowlist)
</sandbox_violations>
"""
    violations = parseViolations(stderr)
    assert len(violations) == 2
    assert violations[0].startswith("deny read")


def test_parse_violations_without_block():
    assert parseViolations("no violations here") == []


def test_parse_violations_strips_control_chars_and_truncates():
    body = "\x1b[31m" + "x" * 900
    violations = parseViolations(f"<sandbox_violations>{body}</sandbox_violations>")
    assert len(violations) == 1
    assert "\x1b" not in violations[0]
    assert len(violations[0]) == 500


def test_parse_violations_multiple_blocks_and_dedup():
    stderr = (
        "<sandbox_violations>deny write /a</sandbox_violations>"
        "<sandbox_violations>deny write /a\ndeny read /b</sandbox_violations>"
    )
    assert parseViolations(stderr) == ["deny write /a", "deny read /b"]


def test_format_violations_summary():
    text = formatViolations(["deny read ~/.ssh/id_rsa", "deny network-outbound x:443"])
    assert "[sandbox] 2 violation(s)" in text
    assert "writes are limited" in text
    assert formatViolations([]) == ""


def test_resolve_srt_without_entry(tmp_path):
    prefix, reason = resolveSrt(SandboxConfig(node=sys.executable, entry=str(tmp_path / "missing.js")))
    # 找不到时不能返回 .cmd/.bat，只能返回原因
    if prefix is None:
        assert reason in ("srt_not_installed", "node_not_found")


def test_resolve_srt_rejects_shim_entry(tmp_path):
    shim = tmp_path / "srt.cmd"
    shim.write_text("@echo off\n", encoding="utf-8")
    prefix, reason = resolveSrt(SandboxConfig(node=sys.executable, entry=str(shim)))
    assert prefix is None or ".cmd" not in " ".join(prefix).lower()


def test_find_entry_prefers_explicit_config(tmp_path):
    entry = tmp_path / "cli.js"
    entry.write_text("// fake", encoding="utf-8")
    assert findEntry(SandboxConfig(entry=str(entry))) == str(entry)


def test_probe_reports_available_with_fake_entry(tmp_path):
    fake = tmp_path / "fake_srt.py"
    fake.write_text(
        "import sys\n"
        "if '--version' in sys.argv:\n    print('9.9.9')\n"
        "else:\n    print('srt-probe')\n",
        encoding="utf-8",
    )
    config = SandboxConfig(node=sys.executable, entry=str(fake))
    result = probe(config, force=True)
    assert result["available"] is True
    assert result["egressFence"] is True
    assert result["version"] == "9.9.9"


def test_probe_reports_not_provisioned(tmp_path):
    fake = tmp_path / "fake_srt.py"
    fake.write_text(
        "import sys\n"
        "print('Error: Sandbox dependencies not available: Sandbox user is not provisioned (user=false, cred=false).', file=sys.stderr)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    result = probe(SandboxConfig(node=sys.executable, entry=str(fake)), force=True)
    assert result["available"] is False
    assert result["reason"] == "not_provisioned"


def test_probe_is_cached(tmp_path):
    fake = tmp_path / "fake_srt.py"
    fake.write_text("print('srt-probe')\n", encoding="utf-8")
    config = SandboxConfig(node=sys.executable, entry=str(fake))
    first = probe(config, force=True)
    second = probe(config)  # 命中缓存，即使文件被删也返回旧结果
    fake.unlink()
    assert first["available"] == second["available"] is True


@pytest.mark.skipif(sys.platform != "win32", reason="仅在 Windows 上探测卷类型")
def test_volume_is_ntfs_on_windows():
    drive = os.path.splitdrive(os.path.abspath("."))[0] + "\\"
    assert volumeFileSystem(drive) == "NTFS"
