"""服务层收口：前端页面 / 静态资源 / 会话列表。不联网、不调模型。"""
import json

from fastapi.testclient import TestClient

import server
import session_store


def test_index_serves_ui():
    with TestClient(server.api) as client:
        response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "Bug Repair Agent" in response.text
    assert "/static/app.js" in response.text


def test_static_assets_served():
    with TestClient(server.api) as client:
        css = client.get("/static/style.css")
        js = client.get("/static/app.js")
    assert css.status_code == 200
    assert "text/css" in css.headers["content-type"]
    assert "--accent" in css.text
    assert js.status_code == 200
    assert "javascript" in js.headers["content-type"]
    assert "collectContextData" not in js.text  # 前端只调接口，不含后端逻辑


def test_ui_has_approval_card_and_mode_selector():
    js = (server.WEB_DIR / "app.js").read_text(encoding="utf-8")
    css = (server.WEB_DIR / "style.css").read_text(encoding="utf-8")
    html = (server.WEB_DIR / "index.html").read_text(encoding="utf-8")
    assert "/pending" in js and "/decide" in js
    for decision in ("allow_once", "allow_always", "deny_once", "deny_always"):
        assert decision in js
    assert "bypassPermissions" in js
    assert "mode-menu" in js
    assert ".approval-actions" in css
    assert 'id="approvals"' in html
    assert 'id="modeMenu"' not in html  # 菜单是动态创建的


def test_ui_has_workspace_registry_and_file_browser():
    js = (server.WEB_DIR / "app.js").read_text(encoding="utf-8")
    css = (server.WEB_DIR / "style.css").read_text(encoding="utf-8")
    html = (server.WEB_DIR / "index.html").read_text(encoding="utf-8")

    assert 'id="workspaceTree"' in html
    assert 'id="browseModal"' in html
    assert 'id="fileModal"' in html
    assert "/workspaces" in js
    assert "/fs/list" in js
    assert "/files" in js
    assert ".browse-item" in css
    assert ".file-preview-body" in css


def test_ui_workspace_switcher_reflects_active_workspace():
    js = (server.WEB_DIR / "app.js").read_text(encoding="utf-8")
    html = (server.WEB_DIR / "index.html").read_text(encoding="utf-8")

    assert 'id="workspaceBtn"' in html
    assert 'id="workspaceLabel"' in html
    assert "<span>bug_repair_agent</span>" not in html  # 不再硬编码默认工作区
    assert "function updateWorkspaceLabel()" in js
    assert "openWorkspaceMenu(" in js
    assert "workspaceLabel.textContent" in js


def test_ui_has_interrupt_and_progress_controls():
    js = (server.WEB_DIR / "app.js").read_text(encoding="utf-8")
    css = (server.WEB_DIR / "style.css").read_text(encoding="utf-8")
    html = (server.WEB_DIR / "index.html").read_text(encoding="utf-8")

    assert 'id="runStatus"' in html
    assert 'id="runStop"' in html
    assert 'id="runResume"' in html
    assert "/progress" in js
    assert "/stop" in js
    assert "/resume" in js
    assert ".run-status" in css
    assert ".run-event" in css
    # 点新会话不应立刻创建空会话身份
    assert "function newChat()" in js
    assert "async function ensureSession()" in js


def test_ui_shows_tool_calls_between_messages():
    """中间步骤要看得见：每轮工具调用有卡片，返回行带工具名，空轮不留空图标行。"""
    js = (server.WEB_DIR / "app.js").read_text(encoding="utf-8")
    css = (server.WEB_DIR / "style.css").read_text(encoding="utf-8")

    assert "function toolCallNode(" in js
    assert "调用工具" in js
    assert "m.tool_calls" in js  # /history 给的调用不能在映射时丢掉
    assert "m.tool_call_id" in js
    assert "message.toolCalls" in js
    assert "if (!text && !calls.length) return null;" in js
    assert "工具返回 ·" in js
    assert ".tool-call" in css


def test_history_keeps_tool_calls_and_tool_names(tmp_path):
    """中间步骤不能丢：工具调用（名称 + 参数）与结果来源的工具名都要给前端。"""
    session_id = "history-tools"
    session_store.SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    (session_store.SESSIONS_DIR / f"{session_id}.json").write_text(
        json.dumps(
            [
                {"type": "human", "content": "修一下"},
                {
                    "type": "ai",
                    "content": "",
                    "tool_calls": [{"id": "c1", "name": "Read", "args": {"file_path": "a.py"}}],
                },
                {"type": "tool", "content": "ok", "tool_call_id": "c1", "name": "Read"},
                {"type": "ai", "content": "修好了", "tool_calls": []},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    with TestClient(server.api) as client:
        data = client.get(f"/history/{session_id}").json()

    human, call, result, final = data["messages"]
    assert (human["role"], human["content"]) == ("human", "修一下")
    assert call["role"] == "ai"
    assert call["tool_calls"] == [{"id": "c1", "name": "Read", "args": {"file_path": "a.py"}}]
    assert (result["role"], result["content"]) == ("tool", "ok")
    assert result["name"] == "Read"
    assert result["tool_call_id"] == "c1"
    # 没有工具调用的消息不多出空字段
    assert (final["role"], final["content"]) == ("ai", "修好了")
    assert "tool_calls" not in final


def test_sessions_lists_saved_session(tmp_path, monkeypatch):
    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path)
    payload = [
        {"type": "human", "content": "你好，帮我看看这个 bug"},
        {"type": "ai", "content": "好的", "tool_calls": []},
        {"type": "tool", "content": "ok", "tool_call_id": "c1"},
        {"type": "ai", "content": "修好了"},
    ]
    (tmp_path / "abc.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    with TestClient(server.api) as client:
        data = client.get("/sessions").json()

    assert len(data["sessions"]) == 1
    item = data["sessions"][0]
    assert item["session_id"] == "abc"
    assert item["title"] == "你好，帮我看看这个 bug"
    assert item["message_count"] == 3  # human + 两条 ai，tool 不计
    assert item["updated_at"]


def test_sessions_skips_broken_file(tmp_path, monkeypatch):
    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path)
    (tmp_path / "broken.json").write_text("{not json", encoding="utf-8")
    with TestClient(server.api) as client:
        data = client.get("/sessions").json()
    assert data["sessions"] == []


def test_session_title_falls_back_when_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path)
    (tmp_path / "no-human.json").write_text(
        json.dumps([{"type": "ai", "content": "只有一条回复"}], ensure_ascii=False),
        encoding="utf-8",
    )
    with TestClient(server.api) as client:
        data = client.get("/sessions").json()
    assert data["sessions"][0]["title"] == "未命名会话"
    assert data["sessions"][0]["message_count"] == 1
