from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.services.identity_service import format_member_id
from tests.conftest import claim_member, make_settings


def test_sequential_identity_claim_and_1000_formatting(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    app = create_app(settings)

    with TestClient(app) as client:
        m1 = claim_member(client)
        m2 = claim_member(client)
        m3 = claim_member(client)

        assert m1["member_id"] == "001"
        assert m1["reclaimed"] is False
        assert m2["member_id"] == "002"
        assert m2["reclaimed"] is False
        assert m3["member_id"] == "003"
        assert m3["reclaimed"] is False
        assert len({m1["session_token"], m2["session_token"], m3["session_token"]}) == 3

    assert format_member_id(1) == "001"
    assert format_member_id(999) == "999"
    assert format_member_id(1000) == "1000"

    conn = sqlite3.connect(str(settings.db_path))
    try:
        conn.execute("UPDATE counters SET value = 999 WHERE name = 'member_seq'")
        conn.commit()
    finally:
        conn.close()

    with TestClient(create_app(settings)) as client_after:
        m1000 = claim_member(client_after)
        assert m1000["member_id"] == "1000"
        assert m1000["reclaimed"] is False


def test_reclaim_matching_and_mismatched_token(client: TestClient) -> None:
    m1 = claim_member(client)
    assert m1["member_id"] == "001"

    reclaimed = claim_member(
        client,
        member_id=str(m1["member_id"]),
        session_token=str(m1["session_token"]),
    )
    assert reclaimed["member_id"] == "001"
    assert reclaimed["session_token"] == m1["session_token"]
    assert reclaimed["reclaimed"] is True

    wrong_token = claim_member(
        client,
        member_id="001",
        session_token="0" * 32,
    )
    assert wrong_token["member_id"] == "002"
    assert wrong_token["reclaimed"] is False

    unknown_id = claim_member(
        client,
        member_id="999",
        session_token=str(m1["session_token"]),
    )
    assert unknown_id["member_id"] == "003"
    assert unknown_id["reclaimed"] is False


def test_server_restart_preserves_seq_chat_history_and_items(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    payload_bytes = b"print('persisted across restart')\n"

    # First server run
    with TestClient(create_app(settings)) as client1:
        m1 = claim_member(client1)
        m2 = claim_member(client1)
        m3 = claim_member(client1)
        assert [m1["member_id"], m2["member_id"], m3["member_id"]] == ["001", "002", "003"]

        with client1.websocket_connect(f"/ws/{m1['member_id']}?token={m1['session_token']}") as ws1:
            presence = ws1.receive_json()
            assert presence["type"] == "presence"
            for idx in range(1, 5):
                ws1.send_json({"type": "chat_text", "content": f"msg-{idx}"})
                frame = ws1.receive_json()
                assert frame["type"] == "chat_message"
                assert frame["message"]["content"] == f"msg-{idx}"

        upload_resp = client1.post(
            "/api/items/upload",
            data={"uploader_id": "001", "upload_mode": "file", "smart_filter": "true"},
            files=[("files", ("persisted.py", payload_bytes, "text/x-python"))],
        )
        assert upload_resp.status_code == 201, upload_resp.text
        uploaded_item = upload_resp.json()["items"][0]
        item_id = uploaded_item["id"]

    # Simulated restart: brand new create_app(settings) pointing to identical data_dir
    with TestClient(create_app(settings)) as client2:
        m4 = claim_member(client2)
        assert m4["member_id"] == "004"
        assert m4["reclaimed"] is False

        # Reclaiming 001 still succeeds after restart
        m1_reclaim = claim_member(
            client2,
            member_id="001",
            session_token=str(m1["session_token"]),
        )
        assert m1_reclaim["member_id"] == "001"
        assert m1_reclaim["reclaimed"] is True

        # History preserves all 4 text messages + 1 system upload message in ascending id order
        hist_all = client2.get("/api/chat/history?limit=200")
        assert hist_all.status_code == 200
        msgs = hist_all.json()["messages"]
        assert len(msgs) == 5
        assert [m["content"] for m in msgs[:4]] == ["msg-1", "msg-2", "msg-3", "msg-4"]
        assert msgs[4]["msg_type"] == "system"
        assert "persisted.py" in msgs[4]["content"]

        # Latest `limit` pagination ordering returns the most recent N messages sorted ascending
        hist_limited = client2.get("/api/chat/history?limit=3")
        assert hist_limited.status_code == 200
        limited_msgs = hist_limited.json()["messages"]
        assert len(limited_msgs) == 3
        assert [m["content"] for m in limited_msgs[:2]] == ["msg-3", "msg-4"]
        assert limited_msgs[2]["msg_type"] == "system"
        assert limited_msgs[0]["id"] < limited_msgs[1]["id"] < limited_msgs[2]["id"]

        # Uploaded item metadata and disk bytes survive restart
        items_resp = client2.get("/api/items")
        assert items_resp.status_code == 200
        items = items_resp.json()["items"]
        assert len(items) == 1
        assert items[0]["id"] == item_id
        assert items[0]["name"] == "persisted.py"
        assert items[0]["size_bytes"] == len(payload_bytes)

        dl_resp = client2.get(f"/api/items/{item_id}/download")
        assert dl_resp.status_code == 200
        assert dl_resp.content == payload_bytes


def test_member_display_name_rename_and_chat_propagation(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        m1 = claim_member(client)
        assert m1["display_name"] is None

        bad_auth = client.patch(
            "/api/identity/name",
            json={
                "member_id": m1["member_id"],
                "session_token": "wrong-token",
                "display_name": "Hiếu",
            },
        )
        assert bad_auth.status_code == 403

        too_long = client.patch(
            "/api/identity/name",
            json={
                "member_id": m1["member_id"],
                "session_token": m1["session_token"],
                "display_name": "X" * 33,
            },
        )
        assert too_long.status_code == 400

        with client.websocket_connect(
            f"/ws/{m1['member_id']}?token={m1['session_token']}&workspace_id=public"
        ) as ws1:
            ws1.receive_json()  # presence
            renamed = client.patch(
                "/api/identity/name",
                json={
                    "member_id": m1["member_id"],
                    "session_token": m1["session_token"],
                    "display_name": "  Hiếu   Dev  ",
                },
            )
            assert renamed.status_code == 200
            assert renamed.json() == {"member_id": "001", "display_name": "Hiếu Dev"}

            broadcast = ws1.receive_json()
            assert broadcast["type"] == "member_renamed"
            assert broadcast["member_id"] == "001"
            assert broadcast["display_name"] == "Hiếu Dev"

            names_resp = client.get("/api/identity/names?ids=001")
            assert names_resp.status_code == 200
            assert names_resp.json()["member_names"] == {"001": "Hiếu Dev"}

            ws1.send_json({"type": "chat_text", "content": "Xin chào"})
            chat_frame = ws1.receive_json()
            assert chat_frame["type"] == "chat_message"
            assert chat_frame["message"]["sender_name"] == "Hiếu Dev"

        hist = client.get("/api/chat/history?workspace_id=public").json()["messages"]
        assert len(hist) == 1
        assert hist[0]["sender_name"] == "Hiếu Dev"

        reclaimed = claim_member(
            client,
            member_id="001",
            session_token=str(m1["session_token"]),
        )
        assert reclaimed["display_name"] == "Hiếu Dev"

        cleared = client.patch(
            "/api/identity/name",
            json={
                "member_id": "001",
                "session_token": m1["session_token"],
                "display_name": "   ",
            },
        )
        assert cleared.status_code == 200
        assert cleared.json() == {"member_id": "001", "display_name": None}

