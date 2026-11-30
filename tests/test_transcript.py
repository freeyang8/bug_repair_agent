"""Transcript 层：append-only、uuid 去重、parentUuid 建链、封口。"""
import json

import pytest

import agent_logging
from agent_logging import config, transcript


def _entries(types=("user", "assistant", "tool_result")):
    items = []
    for index, name in enumerate(types):
        items.append({"type": name, "uuid": f"u{index}", "message": {"index": index}})
    return items


def test_append_three_entries_builds_chain():
    for item in _entries():
        assert transcript.recordTranscript("s1", item) == item["uuid"]
    path = config.transcriptPath("s1")
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    parsed = [json.loads(line) for line in lines]
    for item in parsed:
        assert {"type", "uuid", "parentUuid", "sessionId", "timestamp", "cwd", "version", "message"} <= set(item)
    assert parsed[0]["parentUuid"] is None
    assert parsed[1]["parentUuid"] == parsed[0]["uuid"]
    assert parsed[2]["parentUuid"] == parsed[1]["uuid"]
    assert parsed[0]["sessionId"] == "s1"
    assert parsed[0]["cwd"] == str(config.PROJECT_ROOT)


def test_duplicate_uuid_ignored():
    item = {"type": "user", "uuid": "u-dup", "message": {}}
    assert transcript.recordTranscript("s1", item) == "u-dup"
    assert transcript.recordTranscript("s1", item) is None
    assert len(transcript.readTranscript("s1")) == 1
    assert transcript.getTranscriptStats()["duplicates_ignored"] == 1


def test_append_only_keeps_existing_lines():
    path = config.transcriptPath("s1")
    path.parent.mkdir(parents=True, exist_ok=True)
    sentinel = json.dumps({"type": "user", "uuid": "sentinel", "message": {"k": 1}}, ensure_ascii=False)
    path.write_text(sentinel + "\n", encoding="utf-8")
    transcript.recordTranscript("s1", {"type": "assistant", "uuid": "u-new", "message": {}})
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == sentinel
    assert json.loads(lines[1])["parentUuid"] == "sentinel"


def test_read_tolerates_partial_line():
    transcript.recordTranscript("s1", {"type": "user", "uuid": "u1", "message": {}})
    path = config.transcriptPath("s1")
    with open(path, "a", encoding="utf-8") as handle:
        handle.write('{"type": "us')
    assert len(transcript.readTranscript("s1")) == 1


def test_seal_blocks_appends():
    transcript.recordTranscript("s1", {"type": "user", "uuid": "u1", "message": {}})
    result = transcript.sealTranscriptAppendsForShutdown("s1")
    assert result["sealed_sessions"] == 1
    assert transcript.recordTranscript("s1", {"type": "user", "uuid": "u2", "message": {}}) is None
    assert len(transcript.readTranscript("s1")) == 1
    assert transcript.getTranscriptStats()["rejected_after_seal"] == 1


def test_invalid_type_raises():
    with pytest.raises(ValueError):
        transcript.recordTranscript("s1", {"type": "nope"})


def test_unsafe_session_id_stays_inside_projects_dir():
    transcript.recordTranscript("a/b", {"type": "user", "uuid": "u1", "message": {}})
    path = config.transcriptPath("a/b")
    assert str(path).startswith(str(config.projectsDir()))
    assert len(transcript.readTranscript("a/b")) == 1


def test_stats_and_touched_sessions():
    for item in _entries():
        transcript.recordTranscript("s1", item)
    stats = transcript.getTranscriptStats()
    assert stats["appended"] == 3
    assert stats["bytes_written"] > 0
    assert "s1" in agent_logging.listTouchedSessions()


def test_lazy_debug_hook_does_not_break_when_debug_off():
    transcript.recordTranscript("s1", {"type": "user", "uuid": "u1", "message": {}})
    assert agent_logging.isDebugMode() is False
