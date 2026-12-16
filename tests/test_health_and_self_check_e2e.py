from __future__ import annotations

import sqlite3
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from playwright.sync_api import ConsoleMessage, Page, Response, sync_playwright

from app.config import Settings
from app.main import create_app
from tests.conftest import claim_member

DUPLICATE_MSG = "Tên thư mục này đã tồn tại, vui lòng chọn tên khác."


def test_health_endpoint_ok_db_tables_storage_disk_and_ws_snapshot(
    client: TestClient,
    test_settings: Settings,
) -> None:
    res = client.get("/api/health")
    assert res.status_code == 200
    data = res.json()
    assert data["ok"] is True
    assert data["db_status"] == "ok"
    assert data["db_tables"]["workspaces"] >= 1
    assert data["db_tables"]["items"] == 0
    assert data["db_tables"]["chat_messages"] == 0
    assert data["storage_writable"] is True
    assert isinstance(data["free_disk_mb"], (int, float)) and data["free_disk_mb"] > 0
    assert data["ws_manager"]["status"] == "ok"
    assert data["ws_manager"]["active_rooms"] == 0
    assert data["ws_manager"]["active_connections"] == 0

    # Ensure temporary probe file was cleaned up
    leftovers = list(test_settings.storage_dir.glob(".healthcheck_*.tmp"))
    assert leftovers == []

    # Active WS + uploaded file + chat message reflected in health snapshot
    m1 = claim_member(client)
    up = client.post(
        "/api/items/upload",
        data={"uploader_id": m1["member_id"], "upload_mode": "file"},
        files=[("files", ("probe.py", b"print('ok')\n", "text/plain"))],
    )
    assert up.status_code == 201

    with client.websocket_connect(f"/ws/{m1['member_id']}?token={m1['session_token']}") as ws:
        _ = ws.receive_json()  # presence
        ws.send_json({"type": "chat_text", "content": "health check chat"})
        _ = ws.receive_json()  # chat_message

        live_health = client.get("/api/health").json()
        assert live_health["ok"] is True
        assert live_health["db_tables"]["items"] == 1
        assert live_health["db_tables"]["chat_messages"] >= 2
        assert live_health["ws_manager"]["active_rooms"] == 1
        assert live_health["ws_manager"]["active_connections"] == 1
        assert live_health["ws_manager"]["online_members_total"] == 1


def test_health_endpoint_reports_503_when_storage_unwritable_or_db_missing_table(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "broken_storage_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    # Place a regular file where storage_dir expects a directory -> write probe fails
    blocker_file = data_dir / "storage_blocker"
    blocker_file.write_text("not a directory", encoding="utf-8")

    bad_settings = Settings(
        base_dir=Path(__file__).resolve().parent.parent,
        data_dir=data_dir,
        db_path=data_dir / "codeshare.db",
        storage_dir=blocker_file,
        static_dir=Path(__file__).resolve().parent.parent / "static",
    )
    app = create_app(bad_settings)
    app.state.db.init_schema(auto_cleanup_enabled=True)
    client = TestClient(app)

    res = client.get("/api/health")
    assert res.status_code == 503
    body = res.json()
    assert body["ok"] is False
    assert body["db_status"] == "ok"
    assert body["storage_writable"] is False

    # Missing required SQLite table -> 503 with db_status error
    ok_storage = data_dir / "good_storage"
    ok_storage.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "missing_table.db"
    settings_missing_tbl = Settings(
        base_dir=Path(__file__).resolve().parent.parent,
        data_dir=data_dir,
        db_path=db_path,
        storage_dir=ok_storage,
        static_dir=Path(__file__).resolve().parent.parent / "static",
    )
    app2 = create_app(settings_missing_tbl)
    app2.state.db.init_schema(auto_cleanup_enabled=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("DROP TABLE workspaces;")
    conn.commit()
    conn.close()

    client2 = TestClient(app2)
    res2 = client2.get("/api/health")
    assert res2.status_code == 503
    body2 = res2.json()
    assert body2["ok"] is False
    assert "missing tables" in body2["db_status"]
    assert body2["storage_writable"] is True


def test_e2e_full_self_check_playwright(live_server: str) -> None:
    console_errors: list[str] = []
    page_errors: list[str] = []
    http_5xx: list[str] = []
    external_requests: list[str] = []

    def attach(page: Page) -> None:
        def on_console(msg: ConsoleMessage) -> None:
            if msg.type == "error":
                console_errors.append(msg.text)

        def on_resp(resp: Response) -> None:
            if resp.status >= 500:
                http_5xx.append(f"{resp.status} {resp.url}")

        def on_req(req) -> None:
            if not req.url.startswith((live_server, "data:", "blob:")):
                external_requests.append(req.url)

        page.on("console", on_console)
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.on("response", on_resp)
        page.on("request", on_req)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            ctx1 = browser.new_context(viewport={"width": 1440, "height": 900})
            ctx2 = browser.new_context(viewport={"width": 1440, "height": 900})
            p1 = ctx1.new_page()
            p2 = ctx2.new_page()
            attach(p1)
            attach(p2)

            p1.goto(live_server, wait_until="networkidle")
            p2.goto(live_server, wait_until="networkidle")
            p1.locator("#ws-status.ws-connected").wait_for(timeout=10000)
            p2.locator("#ws-status.ws-connected").wait_for(timeout=10000)

            # 1) Live /api/health reports healthy DB, writable storage, disk space, and >=2 WS connections
            health_resp = httpx.get(f"{live_server}/api/health", timeout=5.0)
            assert health_resp.status_code == 200
            health = health_resp.json()
            assert health["ok"] is True
            assert health["db_status"] == "ok"
            assert health["storage_writable"] is True
            assert health["free_disk_mb"] > 0
            assert health["ws_manager"]["active_connections"] >= 2

            # 2) Create Public workspace ("Phòng Công Khai") & Private workspace ("Phòng Bí Mật")
            p1.locator("#workspace-switcher-btn").click()
            p1.locator("#btn-open-create-workspace").click()
            p1.locator("#modal-create-workspace").wait_for(state="visible")
            p1.locator("#create-ws-name").fill("Phòng Công Khai")
            p1.locator("#btn-submit-create-workspace").click()
            p1.locator("#workspace-current-label").filter(has_text="Phòng Công Khai").wait_for(timeout=10000)
            p1.locator("#ws-status.ws-connected").wait_for(timeout=10000)
            p1.locator("#btn-header-manage-workspace").wait_for(state="visible")

            # Duplicate name check (UI live warning + backend 409)
            p1.locator("#workspace-switcher-btn").click()
            p1.locator("#btn-open-create-workspace").click()
            p1.locator("#modal-create-workspace").wait_for(state="visible")
            p1.locator("#create-ws-name").fill("  phòng   công khai ")
            p1.locator("#create-ws-name-error").wait_for(state="visible")
            assert DUPLICATE_MSG in p1.locator("#create-ws-name-error").inner_text()
            assert "is-invalid" in (p1.locator("#create-ws-name").get_attribute("class") or "")

            api_409 = httpx.post(
                f"{live_server}/api/workspaces",
                json={"name": "PHÒNG CÔNG KHAI", "is_private": False, "created_by": "SYSTEM"},
                timeout=5.0,
            )
            assert api_409.status_code == 409
            assert api_409.json()["detail"] == DUPLICATE_MSG

            # Now create Private workspace ("Phòng Bí Mật", password "pass123")
            p1.locator("#create-ws-name").fill("Phòng Bí Mật")
            p1.locator("#modal-create-workspace label.access-option", has_text="Khóa mật khẩu").click()
            p1.locator("#create-ws-password").fill("pass123")
            p1.locator("#btn-submit-create-workspace").click()
            p1.locator("#workspace-current-label").filter(has_text="Phòng Bí Mật").wait_for(timeout=10000)
            p1.locator("#ws-status.ws-connected").wait_for(timeout=10000)

            # 3) p2 unlocks "Phòng Bí Mật" -> confirms header ⚙️ Quản lý appears
            p2.locator("#workspace-switcher-btn").click()
            p2.locator("#workspace-list .workspace-item", has_text="Phòng Bí Mật").locator(".workspace-item-main").click()
            p2.locator("#modal-unlock-workspace").wait_for(state="visible")
            p2.locator("#unlock-ws-password").fill("pass123")
            p2.locator("#btn-submit-unlock-workspace").click()
            p2.locator("#workspace-current-label").filter(has_text="Phòng Bí Mật").wait_for(timeout=10000)
            p2.locator("#ws-status.ws-connected").wait_for(timeout=10000)
            p2.locator("#btn-header-manage-workspace").wait_for(state="visible")

            # 4) WebSocket isolation across 2 rooms: p1 in "Phòng Công Khai", p2 in "Phòng Bí Mật"
            p1.locator("#workspace-switcher-btn").click()
            p1.locator("#workspace-list .workspace-item", has_text="Phòng Công Khai").locator(".workspace-item-main").click()
            p1.locator("#workspace-current-label").filter(has_text="Phòng Công Khai").wait_for(timeout=10000)
            p1.locator("#ws-status.ws-connected").wait_for(timeout=10000)

            # Rename member display name from chat header button & verify in message
            p1.locator("#btn-rename-member").click()
            p1.locator("#modal-rename-member").wait_for(state="visible", timeout=5000)
            p1.locator("#rename-member-input").fill("Hiếu E2E")
            p1.locator("#btn-save-member-name").click()
            p1.locator("#modal-rename-member").wait_for(state="hidden", timeout=5000)
            p1.locator("#member-badge").filter(has_text="Hiếu E2E").wait_for(timeout=5000)

            p1.locator("#chat-input").fill("Tin nhan phong cong khai 111")
            p1.locator("#chat-send-btn").click()
            p1.locator("#chat-messages").filter(has_text="Tin nhan phong cong khai 111").wait_for(timeout=10000)
            p1.locator("#chat-messages .chat-sender", has_text="Hiếu E2E").first.wait_for(timeout=5000)

            p2.locator("#chat-input").fill("Tin nhan phong bi mat 222")
            p2.locator("#chat-send-btn").click()
            p2.locator("#chat-messages").filter(has_text="Tin nhan phong bi mat 222").wait_for(timeout=10000)

            # Send code snippets in each room too
            p1.locator("#chat-mode-snippet").click()
            p1.locator("#chat-input").fill("const PUBLIC_ONLY = 111;")
            p1.locator("#chat-send-btn").click()
            p1.locator("#chat-messages").filter(has_text="PUBLIC_ONLY").wait_for(timeout=10000)

            p2.locator("#chat-mode-snippet").click()
            p2.locator("#chat-input").fill("const PRIVATE_ONLY = 222;")
            p2.locator("#chat-send-btn").click()
            p2.locator("#chat-messages").filter(has_text="PRIVATE_ONLY").wait_for(timeout=10000)

            # Assert ZERO cross-room leakage
            p1_chat_text = p1.locator("#chat-messages").inner_text()
            p2_chat_text = p2.locator("#chat-messages").inner_text()
            assert "Tin nhan phong bi mat 222" not in p1_chat_text
            assert "PRIVATE_ONLY" not in p1_chat_text
            assert "Tin nhan phong cong khai 111" not in p2_chat_text
            assert "PUBLIC_ONLY" not in p2_chat_text

            # 5) Password change & immediate old-token revocation
            # p1 returns to "Phòng Bí Mật" (still unlocked from creation)
            p1.locator("#workspace-switcher-btn").click()
            p1.locator("#workspace-list .workspace-item", has_text="Phòng Bí Mật").locator(".workspace-item-main").click()
            p1.locator("#workspace-current-label").filter(has_text="Phòng Bí Mật").wait_for(timeout=10000)
            p1.locator("#ws-status.ws-connected").wait_for(timeout=10000)
            p1.locator("#chat-messages").filter(has_text="Tin nhan phong bi mat 222").wait_for(timeout=10000)

            # p2 renames + changes password to "pass456" via Header ⚙️ Quản lý
            p2.locator("#btn-header-manage-workspace").click()
            p2.locator("#modal-manage-workspace").wait_for(state="visible")
            p2.locator("#manage-ws-name").fill("Phòng Bí Mật v2")
            p2.locator("#manage-ws-password").fill("pass456")
            p2.locator("#btn-submit-manage-workspace").click()
            p2.locator("#workspace-current-label").filter(has_text="Phòng Bí Mật v2").wait_for(timeout=10000)
            p2.locator("#ws-status.ws-connected").wait_for(timeout=10000)

            # p1 is immediately revoked and prompted for the new password
            p1.locator("#modal-unlock-workspace").wait_for(state="visible", timeout=10000)
            p1.locator("#unlock-ws-password").fill("pass123")  # old password rejected (403)
            p1.locator("#btn-submit-unlock-workspace").click()
            p1.locator("#unlock-ws-error").wait_for(state="visible", timeout=10000)

            p1.locator("#unlock-ws-password").fill("pass456")  # new password succeeds
            p1.locator("#btn-submit-unlock-workspace").click()
            p1.locator("#workspace-current-label").filter(has_text="Phòng Bí Mật v2").wait_for(timeout=10000)
            p1.locator("#ws-status.ws-connected").wait_for(timeout=10000)

            # 6) Smart Filter persistence across F5 (unchecked -> stays unchecked; checked -> stays checked)
            assert p1.locator("#smart-filter-toggle").is_checked() is True
            p1.locator("#smart-filter-toggle").uncheck()
            p1.reload(wait_until="networkidle")
            p1.locator("#ws-status.ws-connected").wait_for(timeout=10000)
            assert p1.locator("#smart-filter-toggle").is_checked() is False

            p1.locator("#smart-filter-toggle").check()
            p1.reload(wait_until="networkidle")
            p1.locator("#ws-status.ws-connected").wait_for(timeout=10000)
            assert p1.locator("#smart-filter-toggle").is_checked() is True

            # 7) Light / Dark mode persistence across F5 in both directions
            assert p1.evaluate("() => document.documentElement.getAttribute('data-theme')") == "dark"
            p1.locator("#theme-toggle-btn").click()
            p1.reload(wait_until="networkidle")
            p1.locator("#ws-status.ws-connected").wait_for(timeout=10000)
            assert p1.evaluate("() => document.documentElement.getAttribute('data-theme')") == "light"
            assert p1.locator("#theme-toggle-label").inner_text() == "Sáng"

            p1.locator("#theme-toggle-btn").click()
            p1.reload(wait_until="networkidle")
            p1.locator("#ws-status.ws-connected").wait_for(timeout=10000)
            assert p1.evaluate("() => document.documentElement.getAttribute('data-theme')") == "dark"
            assert p1.locator("#theme-toggle-label").inner_text() == "Tối"

            # 8) Delete workspace via Header ⚙️ Quản lý (Không cancels, Xóa deletes)
            p2.locator("#btn-header-manage-workspace").click()
            p2.locator("#modal-manage-workspace").wait_for(state="visible")
            p2.locator("#btn-delete-workspace").click()
            p2.locator("#modal-confirm-delete-workspace").wait_for(state="visible")
            p2.locator("#btn-cancel-delete-workspace").click()
            assert p2.locator("#modal-confirm-delete-workspace").is_hidden() is True

            p2.locator("#btn-delete-workspace").click()
            p2.locator("#modal-confirm-delete-workspace").wait_for(state="visible")
            p2.locator("#btn-confirm-delete-workspace").click()

            p2.locator("#workspace-current-label").filter(has_text="Thư mục chung").wait_for(timeout=10000)
            p1.locator("#workspace-current-label").filter(has_text="Thư mục chung").wait_for(timeout=10000)
            assert p2.locator("#btn-header-manage-workspace").is_hidden() is True

            # 9) Strict browser & layout hygiene gate
            for pg in (p1, p2):
                assert pg.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth") is True
            unexpected_console = [e for e in console_errors if "403 (Forbidden)" not in e]
            assert unexpected_console == [], f"Unexpected console errors: {unexpected_console}"
            assert page_errors == [], f"Page errors: {page_errors}"
            assert http_5xx == [], f"HTTP 5xx: {http_5xx}"
            assert external_requests == [], f"External requests: {external_requests}"
        finally:
            browser.close()
