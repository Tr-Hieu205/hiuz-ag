from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import ConsoleMessage, Page, Response, sync_playwright
from starlette.websockets import WebSocketDisconnect

from tests.conftest import claim_member

DUPLICATE_MSG = "Tên thư mục này đã tồn tại, vui lòng chọn tên khác."


def test_workspace_crud_password_hashing_and_default_protection(
    client: TestClient,
    test_settings,
) -> None:
    m1 = claim_member(client)

    res = client.get("/api/workspaces")
    assert res.status_code == 200
    workspaces = res.json()["workspaces"]
    assert len(workspaces) == 1
    assert workspaces[0]["id"] == "public"
    assert workspaces[0]["is_default"] is True
    assert workspaces[0]["is_private"] is False
    assert "password_hash" not in workspaces[0]

    # Default workspace cannot be edited, locked, or deleted
    assert client.patch("/api/workspaces/public", json={"name": "Hacked"}).status_code == 400
    assert (
        client.patch(
            "/api/workspaces/public",
            json={"is_private": True, "password": "secret"},
        ).status_code
        == 400
    )
    assert client.delete("/api/workspaces/public").status_code == 400

    # Private workspace requires a password
    bad_create = client.post(
        "/api/workspaces",
        json={"name": "NoPw", "is_private": True, "password": "", "created_by": m1["member_id"]},
    )
    assert bad_create.status_code == 400

    # Create private workspace -> password scrypt-hashed in SQLite, never returned in API
    created_resp = client.post(
        "/api/workspaces",
        json={
            "name": "DoAn_HePhanTan",
            "is_private": True,
            "password": "my-strong-password",
            "created_by": m1["member_id"],
        },
    )
    assert created_resp.status_code == 200
    payload = created_resp.json()
    ws = payload["workspace"]
    unlock_token = payload["unlock_token"]
    assert ws["name"] == "DoAn_HePhanTan"
    assert ws["is_private"] is True
    assert ws["created_by"] == m1["member_id"]
    assert "password_hash" not in ws
    assert isinstance(unlock_token, str) and "." in unlock_token

    conn = sqlite3.connect(str(test_settings.db_path))
    row = conn.execute("SELECT password_hash FROM workspaces WHERE id = ?", (ws["id"],)).fetchone()
    conn.close()
    assert row is not None
    assert row[0].startswith("scrypt$")
    assert "my-strong-password" not in row[0]

    # Unlock with wrong password -> 403; right password -> 200 + token
    assert client.post(f"/api/workspaces/{ws['id']}/unlock", json={"password": "wrong"}).status_code == 403
    ok_unlock = client.post(
        f"/api/workspaces/{ws['id']}/unlock",
        json={"password": "my-strong-password"},
    )
    assert ok_unlock.status_code == 200
    assert ok_unlock.json()["unlock_token"]


def test_workspace_duplicate_name_conflict_409_create_and_rename(client: TestClient) -> None:
    m1 = claim_member(client)

    # Cannot duplicate default "Thư mục chung" regardless of case/spacing
    for variant in ("Thư mục chung", "thư mục chung", "  THƯ   MỤC   CHUNG  "):
        r = client.post(
            "/api/workspaces",
            json={"name": variant, "is_private": False, "created_by": m1["member_id"]},
        )
        assert r.status_code == 409
        assert r.json()["detail"] == DUPLICATE_MSG

    # Create "Nhóm 1" (public) and "Nhóm 2" (private)
    ws1 = client.post(
        "/api/workspaces",
        json={"name": "  Nhóm   1 ", "is_private": False, "created_by": m1["member_id"]},
    ).json()["workspace"]
    assert ws1["name"] == "Nhóm 1"

    ws2_payload = client.post(
        "/api/workspaces",
        json={
            "name": "Nhóm 2",
            "is_private": True,
            "password": "pw2",
            "created_by": m1["member_id"],
        },
    ).json()
    ws2 = ws2_payload["workspace"]
    ws2_token = ws2_payload["unlock_token"]

    # Duplicate create variants -> 409
    for dup in ("nhóm 1", "NHÓM 1", "  Nhóm   1  ", "nhóm 2"):
        r = client.post(
            "/api/workspaces",
            json={"name": dup, "is_private": False, "created_by": m1["member_id"]},
        )
        assert r.status_code == 409
        assert r.json()["detail"] == DUPLICATE_MSG

    # Duplicate rename ws2 -> "  nhóm 1 " -> 409
    r_dup_rename = client.patch(
        f"/api/workspaces/{ws2['id']}",
        headers={"X-Workspace-Token": ws2_token},
        json={"name": "  nhóm   1 "},
    )
    assert r_dup_rename.status_code == 409
    assert r_dup_rename.json()["detail"] == DUPLICATE_MSG

    # Updating ws2 password while keeping its own name ("  Nhóm 2 ") -> 200 (self-excluded)
    r_same_name = client.patch(
        f"/api/workspaces/{ws2['id']}",
        headers={"X-Workspace-Token": ws2_token},
        json={"name": "  Nhóm   2 ", "is_private": True, "password": "pw2-new"},
    )
    assert r_same_name.status_code == 200
    assert r_same_name.json()["workspace"]["name"] == "Nhóm 2"
    assert r_same_name.json()["unlock_token"] != ws2_token


def test_workspace_unlocked_management_api_isolation_and_delete_cleanup(
    client: TestClient,
    test_settings,
) -> None:
    m1 = claim_member(client)
    m2 = claim_member(client)

    priv_resp = client.post(
        "/api/workspaces",
        json={
            "name": "SecretRoom",
            "is_private": True,
            "password": "pw1",
            "created_by": m1["member_id"],
        },
    ).json()
    wid = priv_resp["workspace"]["id"]

    # Unauthenticated reads/writes/manage on locked workspace are blocked (403)
    assert client.get(f"/api/items?workspace_id={wid}").status_code == 403
    assert client.get(f"/api/chat/history?workspace_id={wid}").status_code == 403
    assert client.get(f"/api/identity/online?workspace_id={wid}").status_code == 403
    assert client.patch(f"/api/workspaces/{wid}", json={"name": "NoAuth"}).status_code == 403
    assert client.delete(f"/api/workspaces/{wid}").status_code == 403

    # Member 2 unlocks with password -> gets full upload/read/rename/delete access
    m2_unlock_token = client.post(
        f"/api/workspaces/{wid}/unlock",
        json={"password": "pw1"},
    ).json()["unlock_token"]
    m2_headers = {"X-Workspace-Token": m2_unlock_token}

    up_resp = client.post(
        "/api/items/upload",
        headers=m2_headers,
        data={"uploader_id": m2["member_id"], "upload_mode": "file", "workspace_id": wid},
        files=[("files", ("secret.py", b"SECRET = 42\n", "text/plain"))],
    )
    assert up_resp.status_code == 201
    item_id = up_resp.json()["items"][0]["id"]

    # Public workspace does NOT see private item or system message
    assert client.get("/api/items").json()["items"] == []
    assert client.get("/api/chat/history").json()["messages"] == []

    # Cross-workspace IDOR without token -> 403
    assert client.get(f"/api/items/{item_id}/tree").status_code == 403
    assert client.get(f"/api/items/{item_id}/preview?path=secret.py").status_code == 403
    assert client.get(f"/api/items/{item_id}/download").status_code == 403
    assert client.delete(f"/api/items/{item_id}").status_code == 403

    # Unlocked member 2 can preview, download, rename, and delete workspace
    assert client.get(f"/api/items/{item_id}/preview?path=secret.py", headers=m2_headers).json()["content"] == "SECRET = 42\n"
    assert client.get(f"/api/items/{item_id}/download", headers=m2_headers).content == b"SECRET = 42\n"
    assert client.patch(f"/api/workspaces/{wid}", headers=m2_headers, json={"name": "SecretRoom_Edited"}).status_code == 200

    item_disk_dir = test_settings.storage_dir / item_id
    assert item_disk_dir.is_dir()

    del_resp = client.delete(f"/api/workspaces/{wid}", headers=m2_headers)
    assert del_resp.status_code == 200
    assert item_id in del_resp.json()["deleted_item_ids"]
    assert not item_disk_dir.exists()
    assert client.get(f"/api/items?workspace_id={wid}", headers=m2_headers).status_code == 404

    # Non-default public workspace can be edited, locked, and deleted by anyone
    pub_ws = client.post(
        "/api/workspaces",
        json={"name": "OpenRoom", "is_private": False, "created_by": m1["member_id"]},
    ).json()["workspace"]
    lock_resp = client.patch(
        f"/api/workspaces/{pub_ws['id']}",
        json={"name": "NowLockedRoom", "is_private": True, "password": "lockpw"},
    )
    assert lock_resp.status_code == 200
    new_tok = lock_resp.json()["unlock_token"]
    assert new_tok
    assert client.delete(f"/api/workspaces/{pub_ws['id']}").status_code == 403
    assert client.delete(f"/api/workspaces/{pub_ws['id']}", headers={"X-Workspace-Token": new_tok}).status_code == 200


def test_workspace_websocket_isolation_and_password_revocation_excludes_caller(
    client: TestClient,
) -> None:
    m1 = claim_member(client)
    m2 = claim_member(client)

    priv_resp = client.post(
        "/api/workspaces",
        json={
            "name": "LockedWS",
            "is_private": True,
            "password": "alpha",
            "created_by": m1["member_id"],
        },
    ).json()
    wid = priv_resp["workspace"]["id"]
    m1_token = priv_resp["unlock_token"]
    m2_token = client.post(f"/api/workspaces/{wid}/unlock", json={"password": "alpha"}).json()["unlock_token"]
    assert m1_token != m2_token

    # WS without access_token to locked workspace -> 4403
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(
            f"/ws/{m1['member_id']}?token={m1['session_token']}&workspace_id={wid}"
        ) as ws_bad:
            ws_bad.receive_json()
    assert exc_info.value.code == 4403

    # Room isolation & selective revocation: m2 changes password -> m1 gets revoked, m2 stays alive
    with (
        client.websocket_connect(
            f"/ws/{m1['member_id']}?token={m1['session_token']}&workspace_id={wid}&access_token={m1_token}"
        ) as ws_m1,
        client.websocket_connect(
            f"/ws/{m2['member_id']}?token={m2['session_token']}&workspace_id={wid}&access_token={m2_token}"
        ) as ws_m2,
    ):
        assert ws_m1.receive_json() == {"type": "presence", "online_members": ["001"], "count": 1}
        assert ws_m1.receive_json() == {"type": "presence", "online_members": ["001", "002"], "count": 2}
        assert ws_m2.receive_json() == {"type": "presence", "online_members": ["001", "002"], "count": 2}

        # m2 changes password using m2_token -> bumps access_version and returns token_v2
        patch_resp = client.patch(
            f"/api/workspaces/{wid}",
            headers={"X-Workspace-Token": m2_token},
            json={"name": "LockedWS_v2", "is_private": True, "password": "beta"},
        )
        assert patch_resp.status_code == 200
        token_v2 = patch_resp.json()["unlock_token"]
        assert token_v2 and token_v2 != m2_token

        # m1 receives workspace_revoked
        seen_m1 = []
        for _ in range(5):
            f = ws_m1.receive_json()
            seen_m1.append(f.get("type"))
            if f.get("type") == "workspace_revoked":
                break
        assert "workspace_revoked" in seen_m1

        # m2 was NOT revoked (exclude_token=m2_token) and still responds to ping
        ws_m2.send_json({"type": "ping"})
        seen_m2 = []
        for _ in range(5):
            f = ws_m2.receive_json()
            seen_m2.append(f.get("type"))
            if f.get("type") == "pong":
                break
        assert "pong" in seen_m2
        assert "workspace_revoked" not in seen_m2

    # Old tokens rejected on HTTP and WS; new token succeeds
    assert client.get(f"/api/items?workspace_id={wid}", headers={"X-Workspace-Token": m1_token}).status_code == 403
    assert client.get(f"/api/items?workspace_id={wid}", headers={"X-Workspace-Token": token_v2}).status_code == 200
    with pytest.raises(WebSocketDisconnect) as exc_old:
        with client.websocket_connect(
            f"/ws/{m1['member_id']}?token={m1['session_token']}&workspace_id={wid}&access_token={m1_token}"
        ) as ws_old:
            ws_old.receive_json()
    assert exc_old.value.code == 4403


def test_e2e_workspace_unlocked_manage_header_btn_duplicate_name_and_prefs(
    live_server: str,
    tmp_path: Path,
) -> None:
    console_errors: list[str] = []
    page_errors: list[str] = []
    http_5xx: list[str] = []
    external_requests: list[str] = []

    secret_file = tmp_path / "vault.py"
    secret_file.write_text("TOKEN_MODE = 'hmac-scrypt'\n", encoding="utf-8")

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
            ctx1 = browser.new_context(viewport={"width": 1440, "height": 900}, accept_downloads=True)
            ctx2 = browser.new_context(viewport={"width": 1440, "height": 900}, accept_downloads=True)
            p1 = ctx1.new_page()
            p2 = ctx2.new_page()
            attach(p1)
            attach(p2)

            p1.goto(live_server, wait_until="networkidle")
            p2.goto(live_server, wait_until="networkidle")
            p1.locator("#ws-status.ws-connected").wait_for(timeout=10000)
            p2.locator("#ws-status.ws-connected").wait_for(timeout=10000)

            # In default Thư mục chung, header Manage button MUST be hidden
            assert p1.locator("#btn-header-manage-workspace").is_hidden() is True

            # Smart filter F5 persistence + Theme F5 persistence
            assert p1.locator("#smart-filter-toggle").is_checked() is True
            p1.locator("#smart-filter-toggle").uncheck()
            p1.locator("#theme-toggle-btn").click()
            p1.reload(wait_until="networkidle")
            p1.locator("#ws-status.ws-connected").wait_for(timeout=10000)
            assert p1.locator("#smart-filter-toggle").is_checked() is False
            assert p1.evaluate("() => document.documentElement.getAttribute('data-theme')") == "light"

            # Open Create modal -> live duplicate warning against "Thư mục chung" keeps modal open
            p1.locator("#workspace-switcher-btn").click()
            p1.locator("#btn-open-create-workspace").click()
            p1.locator("#modal-create-workspace").wait_for(state="visible")

            p1.locator("#create-ws-name").fill("  thư mục chung ")
            p1.locator("#create-ws-name-error").wait_for(state="visible")
            assert DUPLICATE_MSG in p1.locator("#create-ws-name-error").inner_text()
            assert "is-invalid" in (p1.locator("#create-ws-name").get_attribute("class") or "")
            p1.locator("#btn-submit-create-workspace").click()
            assert p1.locator("#modal-create-workspace").is_visible() is True

            # Create Private workspace "Nhóm 1"
            p1.locator("#create-ws-name").fill("Nhóm 1")
            assert p1.locator("#create-ws-name-error").is_hidden() is True
            p1.locator("#modal-create-workspace label.access-option", has_text="Khóa mật khẩu").click()
            p1.locator("#create-ws-password").fill("secret123")
            p1.locator("#btn-submit-create-workspace").click()

            p1.locator("#workspace-current-label").filter(has_text="Nhóm 1").wait_for(timeout=10000)
            p1.locator("#ws-status.ws-connected").wait_for(timeout=10000)
            # Header Manage button is visible inside non-default workspace
            p1.locator("#btn-header-manage-workspace").wait_for(state="visible")

            # Upload file inside Nhóm 1
            p1.locator("#input-files").set_input_files(str(secret_file))
            p1.locator(".item-card", has_text="vault.py").wait_for(timeout=10000)

            # p2 unlocks Nhóm 1 -> sees file AND sees header Manage button + dropdown gear button
            p2.locator("#workspace-switcher-btn").click()
            p2_row = p2.locator("#workspace-list .workspace-item", has_text="Nhóm 1")
            assert p2_row.locator(".ws-manage-btn").count() == 1
            p2_row.locator(".workspace-item-main").click()
            p2.locator("#modal-unlock-workspace").wait_for(state="visible")
            p2.locator("#unlock-ws-password").fill("secret123")
            p2.locator("#btn-submit-unlock-workspace").click()

            p2.locator("#workspace-current-label").filter(has_text="Nhóm 1").wait_for(timeout=10000)
            p2.locator(".item-card", has_text="vault.py").wait_for(timeout=10000)
            p2.locator("#btn-header-manage-workspace").wait_for(state="visible")

            # p2 clicks header Manage button -> test duplicate rename warning -> change password
            p2.locator("#btn-header-manage-workspace").click()
            p2.locator("#modal-manage-workspace").wait_for(state="visible")
            p2.locator("#manage-ws-name").fill("THƯ MỤC CHUNG")
            p2.locator("#manage-ws-name-error").wait_for(state="visible")
            assert DUPLICATE_MSG in p2.locator("#manage-ws-name-error").inner_text()
            p2.locator("#btn-submit-manage-workspace").click()
            assert p2.locator("#modal-manage-workspace").is_visible() is True

            # Keep valid new name + new password -> p2 stays inside room, p1 is revoked
            p2.locator("#manage-ws-name").fill("Nhóm 1 - Đã đổi")
            p2.locator("#manage-ws-password").fill("newpass456")
            p2.locator("#btn-submit-manage-workspace").click()

            p2.locator("#workspace-current-label").filter(has_text="Nhóm 1 - Đã đổi").wait_for(timeout=10000)
            p2.locator("#ws-status.ws-connected").wait_for(timeout=10000)
            p2.locator(".item-card", has_text="vault.py").wait_for(timeout=10000)
            # p1 was revoked from old password and returned to public with unlock modal
            p1.locator("#modal-unlock-workspace").wait_for(state="visible", timeout=10000)
            p1.locator("#modal-unlock-workspace .modal-close-btn").click()

            # p2 clicks Xóa thư mục -> explicit Xóa / Không confirmation modal
            p2.locator("#btn-header-manage-workspace").click()
            p2.locator("#modal-manage-workspace").wait_for(state="visible")
            p2.locator("#btn-delete-workspace").click()
            p2.locator("#modal-confirm-delete-workspace").wait_for(state="visible")
            # Clicking "Không" cancels deletion safely
            p2.locator("#btn-cancel-delete-workspace").click()
            assert p2.locator("#modal-confirm-delete-workspace").is_hidden() is True
            assert "Nhóm 1 - Đã đổi" in p2.locator("#workspace-current-label").inner_text()

            # Clicking "Xóa" deletes the workspace and returns to Thư mục chung
            p2.locator("#btn-delete-workspace").click()
            p2.locator("#modal-confirm-delete-workspace").wait_for(state="visible")
            p2.locator("#btn-confirm-delete-workspace").click()

            p2.locator("#workspace-current-label").filter(has_text="Thư mục chung").wait_for(timeout=10000)
            assert p2.locator("#btn-header-manage-workspace").is_hidden() is True

            for pg in (p1, p2):
                assert pg.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth") is True
            assert console_errors == [], f"Console errors: {console_errors}"
            assert page_errors == [], f"Page errors: {page_errors}"
            assert http_5xx == [], f"HTTP 5xx: {http_5xx}"
            assert external_requests == [], f"External requests: {external_requests}"
        finally:
            browser.close()
