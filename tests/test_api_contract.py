"""前后端 API 契约闸门：OpenAPI 快照 + 前端调用静态核对。"""
import json

import pytest
from fastapi.testclient import TestClient

import server
import session_store
from scripts import api_contract


def test_frontend_calls_match_backend_contract():
    problems = api_contract.check_contract()
    assert problems == [], "\n".join(problems)


def test_committed_openapi_snapshot_is_current():
    problems = api_contract.check_openapi_snapshot()
    assert problems == [], "\n".join(problems)


def test_parser_extracts_paths_methods_query_and_body():
    source = """
    async function api(path, options = {}) {
      return fetch(path, options);
    }
    await api('/a');
    await api(`/b/${encodeURIComponent(id)}?x=${encodeURIComponent(v)}`, {
      method: 'POST',
      body: JSON.stringify({ ok: 1, shorthand }),
    });
    const dynamic = '/c';
    await api(dynamic);
    """
    calls = api_contract._frontend_calls(source)

    assert [(item.method, item.path) for item in calls] == [
        ("GET", "/a"),
        ("POST", "/b/{}"),
    ]
    assert calls[1].query_keys == ("x",)
    assert calls[1].body_keys == ("ok", "shorthand")


def test_parser_scans_download_href():
    calls = api_contract._frontend_calls(
        '<a href="/workspace/${sessionId}/files/download?path=${encodeURIComponent(path)}">下载</a>'
    )

    assert len(calls) == 1
    assert calls[0].method == "GET"
    assert calls[0].path == "/workspace/{}/files/download"
    assert calls[0].query_keys == ("path",)


def test_missing_route_is_reported(tmp_path, monkeypatch):
    app_js = tmp_path / "app.js"
    app_js.write_text("await api('/definitely-missing');", encoding="utf-8")
    monkeypatch.setattr(api_contract, "APP_JS", app_js)

    problems = api_contract.check_contract()

    assert any("no matching backend route" in item for item in problems)


def test_method_mismatch_is_reported(tmp_path, monkeypatch):
    app_js = tmp_path / "app.js"
    app_js.write_text("await api('/chat');", encoding="utf-8")
    monkeypatch.setattr(api_contract, "APP_JS", app_js)

    problems = api_contract.check_contract()

    assert any("method mismatch" in item for item in problems)


def test_unknown_query_param_is_reported(tmp_path, monkeypatch):
    app_js = tmp_path / "app.js"
    app_js.write_text("await api('/sessions?unknown=1');", encoding="utf-8")
    monkeypatch.setattr(api_contract, "APP_JS", app_js)

    problems = api_contract.check_contract()

    assert any("query params not declared" in item for item in problems)


def test_unknown_body_field_is_reported(tmp_path, monkeypatch):
    app_js = tmp_path / "app.js"
    app_js.write_text(
        "await api('/chat', { method: 'POST', body: JSON.stringify({ prompt: 'x' }) });",
        encoding="utf-8",
    )
    monkeypatch.setattr(api_contract, "APP_JS", app_js)

    problems = api_contract.check_contract()

    assert any("JSON body fields not declared" in item for item in problems)


def test_snapshot_drift_is_reported(tmp_path, monkeypatch):
    snapshot = tmp_path / "openapi.json"
    snapshot.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(api_contract, "OPENAPI_SNAPSHOT", snapshot)

    problems = api_contract.check_openapi_snapshot()

    assert problems
    assert any("paths" in item for item in problems)


def test_validation_error_shape_is_frontend_parseable(tmp_path, monkeypatch):
    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path / "sessions")
    with TestClient(server.api) as client:
        response = client.post("/chat", json={"session_id": "missing-message"})

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["error_code"] == "validation_error"
    assert detail["message"]
    assert isinstance(detail["errors"], list)


def test_snapshot_can_be_written(tmp_path, monkeypatch):
    snapshot = tmp_path / "docs" / "openapi.json"
    monkeypatch.setattr(api_contract, "OPENAPI_SNAPSHOT", snapshot)

    written = api_contract.write_openapi_snapshot()

    assert written == snapshot
    data = json.loads(snapshot.read_text(encoding="utf-8"))
    assert "/sessions" in data["paths"]
