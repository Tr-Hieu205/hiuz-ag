from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import ConsoleMessage, Page, Response, sync_playwright

from app.config import Settings
from app.main import create_app
from app.services import ai_service
from tests.conftest import build_zip_bytes, claim_member


class _FakeModels:
    def __init__(self, handler) -> None:
        self._handler = handler

    def generate_content(self, *, model: str, contents: str, config=None):
        return self._handler(model=model, contents=contents, config=config)


class _FakeGenAIClient:
    def __init__(self, handler) -> None:
        self.models = _FakeModels(handler)


def test_ai_missing_key_and_error_classification(
    monkeypatch: pytest.MonkeyPatch,
    test_settings: Settings,
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    no_key_settings = replace(test_settings, gemini_api_key="")
    app = create_app(no_key_settings)
    with TestClient(app) as client:
        res = client.post("/api/ai/ask", json={"workspace_id": "public", "prompt": "Giải thích code"})
        assert res.status_code == 503
        assert "GEMINI_API_KEY" in res.json()["detail"]

    # Invalid key -> 401 Vietnamese message
    key_settings = replace(test_settings, gemini_api_key="dummy-test-key")
    app2 = create_app(key_settings)

    def _raise_401(**kwargs):
        raise RuntimeError("401 UNAUTHENTICATED: API_KEY_INVALID")

    monkeypatch.setattr(ai_service.genai, "Client", lambda api_key: _FakeGenAIClient(_raise_401))
    with TestClient(app2) as client2:
        r401 = client2.post("/api/ai/ask", json={"workspace_id": "public", "prompt": "Hi"})
        assert r401.status_code == 401
        assert "không hợp lệ" in r401.json()["detail"].lower()

    # Rate limit -> 429 Vietnamese message
    def _raise_429(**kwargs):
        raise RuntimeError("429 RESOURCE_EXHAUSTED: Quota exceeded")

    monkeypatch.setattr(ai_service.genai, "Client", lambda api_key: _FakeGenAIClient(_raise_429))
    with TestClient(app2) as client3:
        r429 = client3.post("/api/ai/ask", json={"workspace_id": "public", "prompt": "Hi"})
        assert r429.status_code == 429
        assert "hạn mức" in r429.json()["detail"].lower() or "rate limit" in r429.json()["detail"].lower()


def test_ai_security_workspace_isolation_traversal_and_smart_ignore(
    monkeypatch: pytest.MonkeyPatch,
    test_settings: Settings,
) -> None:
    captured_prompts: list[str] = []

    def _fake_generate(*, model: str, contents: str, config=None):
        captured_prompts.append(contents)
        return SimpleNamespace(text="### Phân tích\n\n```python\nprint('fixed')\n```")

    monkeypatch.setattr(ai_service.genai, "Client", lambda api_key: _FakeGenAIClient(_fake_generate))

    settings = replace(test_settings, gemini_api_key="dummy-test-key")
    app = create_app(settings)
    with TestClient(app) as client:
        m1 = claim_member(client)

        # Create a locked workspace and upload a zip with ignored node_modules + real code
        ws_resp = client.post(
            "/api/workspaces",
            json={
                "name": "LockedAI",
                "is_private": True,
                "password": "secret",
                "created_by": m1["member_id"],
            },
        ).json()
        wid = ws_resp["workspace"]["id"]
        token = ws_resp["unlock_token"]
        headers = {"X-Workspace-Token": token}

        zip_bytes = build_zip_bytes(
            {
                "src/calc.py": "def add(a, b):\n    return a - b  # bug\n",
                "node_modules/heavy/index.js": "SHOULD_NEVER_BE_INCLUDED\n",
            }
        )
        up = client.post(
            "/api/items/upload",
            headers=headers,
            data={
                "uploader_id": m1["member_id"],
                "upload_mode": "archive",
                "workspace_id": wid,
                "smart_filter": "false",  # even if unfiltered on upload, AI skips node_modules
            },
            files=[("files", ("demo.zip", zip_bytes, "application/zip"))],
        )
        assert up.status_code == 201
        priv_item_id = up.json()["items"][0]["id"]

        # Unauthenticated AI access to locked workspace -> 403
        assert client.get(f"/api/ai/context?workspace_id={wid}").status_code == 403
        assert client.post("/api/ai/ask", json={"workspace_id": wid, "prompt": "hi"}).status_code == 403

        # Cross-workspace IDOR: trying to read priv_item_id from public workspace -> 403
        idor = client.post(
            "/api/ai/ask",
            json={
                "workspace_id": "public",
                "prompt": "steal code",
                "file_paths": [f"{priv_item_id}::src/calc.py"],
            },
        )
        assert idor.status_code == 403

        # Path traversal blocked -> 400
        trav = client.post(
            "/api/ai/ask",
            headers=headers,
            json={
                "workspace_id": wid,
                "prompt": "escape",
                "file_paths": [f"{priv_item_id}::../../etc/passwd"],
            },
        )
        assert trav.status_code == 400

        # Context listing omits node_modules
        ctx_res = client.get(f"/api/ai/context?workspace_id={wid}", headers=headers)
        assert ctx_res.status_code == 200
        labels = [e["label"] for e in ctx_res.json()["entries"]]
        assert any("src/calc.py" in lbl for lbl in labels)
        assert not any("node_modules" in lbl for lbl in labels)

        # Private AI ask reads src/calc.py, skips node_modules, does NOT persist to chat_messages
        ask_priv = client.post(
            "/api/ai/ask",
            headers=headers,
            json={
                "workspace_id": wid,
                "prompt": "Tìm bug trong dự án",
                "file_paths": [priv_item_id],
                "share_to_room": False,
                "sender_id": m1["member_id"],
            },
        )
        assert ask_priv.status_code == 200
        body = ask_priv.json()
        assert body["shared"] is False
        assert any("src/calc.py" in f for f in body["included_files"])
        assert "def add(a, b):" in captured_prompts[-1]
        assert "SHOULD_NEVER_BE_INCLUDED" not in captured_prompts[-1]

        hist_before = client.get(f"/api/chat/history?workspace_id={wid}", headers=headers).json()["messages"]
        assert not any(m["msg_type"] == "ai" for m in hist_before)

        # Shared AI ask persists msg_type='ai' and broadcasts to WS room
        with client.websocket_connect(
            f"/ws/{m1['member_id']}?token={m1['session_token']}&workspace_id={wid}&access_token={token}"
        ) as ws:
            _ = ws.receive_json()  # presence
            ask_shared = client.post(
                "/api/ai/ask",
                headers=headers,
                json={
                    "workspace_id": wid,
                    "prompt": "Sửa hàm add giúp phòng",
                    "file_paths": [f"{priv_item_id}::src/calc.py"],
                    "share_to_room": True,
                    "sender_id": m1["member_id"],
                },
            )
            assert ask_shared.status_code == 200
            assert ask_shared.json()["shared"] is True
            ws_frame = ws.receive_json()
            assert ws_frame["type"] == "chat_message"
            assert ws_frame["message"]["msg_type"] == "ai"
            assert ws_frame["message"]["sender_id"] == "AI"

        hist_after = client.get(f"/api/chat/history?workspace_id={wid}", headers=headers).json()["messages"]
        assert any(m["msg_type"] == "ai" for m in hist_after)


def test_e2e_ai_tab_mention_drag_drop_private_and_shared(
    monkeypatch: pytest.MonkeyPatch,
    live_server: str,
    tmp_path: Path,
) -> None:
    def _fake_generate(*, model: str, contents: str, config=None):
        return SimpleNamespace(
            text="Đã kiểm tra file `buggy.py`.\n\n```python\ndef fix(x):\n    return x + 1\n```"
        )

    monkeypatch.setattr(ai_service.genai, "Client", lambda api_key: _FakeGenAIClient(_fake_generate))
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-e2e-key")

    buggy_file = tmp_path / "buggy.py"
    buggy_file.write_text("def fix(x):\n    return x - 1\n", encoding="utf-8")

    console_errors: list[str] = []
    page_errors: list[str] = []
    http_5xx: list[str] = []
    external_requests: list[str] = []

    def attach(page: Page) -> None:
        page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.on("response", lambda r: http_5xx.append(f"{r.status} {r.url}") if r.status >= 500 else None)
        page.on(
            "request",
            lambda req: external_requests.append(req.url)
            if not req.url.startswith((live_server, "data:", "blob:"))
            else None,
        )

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            ctx1 = browser.new_context(viewport={"width": 1440, "height": 900}, permissions=["clipboard-read", "clipboard-write"])
            ctx2 = browser.new_context(viewport={"width": 1440, "height": 900})
            p1 = ctx1.new_page()
            p2 = ctx2.new_page()
            attach(p1)
            attach(p2)

            p1.goto(live_server, wait_until="networkidle")
            p2.goto(live_server, wait_until="networkidle")
            p1.locator("#ws-status.ws-connected").wait_for(timeout=10000)
            p2.locator("#ws-status.ws-connected").wait_for(timeout=10000)

            # Upload buggy.py so workspace has context files
            p1.locator("#input-files").set_input_files(str(buggy_file))
            p1.locator(".item-card", has_text="buggy.py").wait_for(timeout=10000)

            # Switch to 3rd tab: Hỏi AI -> switches into dedicated #ai-messages space (separated from #chat-messages)
            p1.locator("#chat-mode-ai").click()
            p1.locator("#ai-controls-bar").wait_for(state="visible")
            p1.locator("#ai-messages").wait_for(state="visible")
            assert p1.locator("#chat-messages").is_hidden() is True
            p1.locator("#btn-ai-new-chat").wait_for(state="visible")

            # Type "@" -> autocomplete menu opens with buggy.py -> click to attach Context Chip
            p1.locator("#chat-input").fill("@")
            p1.locator("#ai-mention-menu").wait_for(state="visible", timeout=5000)
            p1.locator("#ai-mention-menu .ai-mention-item", has_text="buggy.py").click()
            p1.locator("#ai-context-chips .ai-chip", has_text="buggy.py").wait_for(state="visible")

            # Remove chip via "x" button, then re-attach via Drag & Drop from Explorer item card
            p1.locator("#ai-context-chips .ai-chip-remove").click()
            assert p1.locator("#ai-context-chips .ai-chip").count() == 0

            p1.locator(".item-card", has_text="buggy.py").drag_to(p1.locator("#chat-form"))
            p1.locator("#ai-context-chips .ai-chip", has_text="buggy.py").wait_for(state="visible", timeout=5000)

            # Private ask ("Chỉ mình tôi" default) -> rendered ONLY inside #ai-messages, NOT in #chat-messages
            p1.locator("#chat-input").fill("Giải thích lỗi trong file này")
            p1.locator("#chat-send-btn").click()
            p1.locator("#ai-messages .chat-msg-ai-private .md-code-block").wait_for(state="visible", timeout=10000)
            p1.locator("#ai-messages .chat-msg-ai-private .copy-ai-code-btn").wait_for(state="visible")
            assert p1.locator("#chat-messages .chat-msg-ai").count() == 0
            assert p2.locator("#chat-messages .chat-msg-ai").count() == 0

            # Shared ask ("Chia sẻ phòng") -> appears in p1 #ai-messages AND broadcasts to p2 #chat-messages
            p1.locator("label.ai-vis-option", has_text="Chia sẻ phòng").click()
            p1.locator("#chat-input").fill("Chia sẻ cách sửa cho cả phòng")
            p1.locator("#chat-send-btn").click()
            p2.locator("#chat-messages .chat-msg-ai .md-code-block").wait_for(state="visible", timeout=10000)
            assert "def fix(x):" in p2.locator("#chat-messages .chat-msg-ai").inner_text()

            # "+ Hội thoại mới" clears #ai-messages without touching #chat-messages
            p1.locator("#btn-ai-new-chat").click()
            assert p1.locator("#ai-messages .chat-msg-ai").count() == 0
            p1.locator("#view-tab-chat").click()
            p1.locator("#chat-messages").wait_for(state="visible")
            assert p1.locator("#ai-messages").is_hidden() is True
            assert p1.locator("#chat-messages .chat-msg-ai").count() == 1

            for pg in (p1, p2):
                assert pg.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth") is True
            assert console_errors == [], f"Console errors: {console_errors}"
            assert page_errors == [], f"Page errors: {page_errors}"
            assert http_5xx == [], f"HTTP 5xx: {http_5xx}"
            assert external_requests == [], f"External requests: {external_requests}"
        finally:
            browser.close()
