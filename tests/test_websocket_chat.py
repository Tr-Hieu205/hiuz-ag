from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from tests.conftest import claim_member


def _drain_until(ws, target_type: str, max_frames: int = 10) -> dict:
    for _ in range(max_frames):
        frame = ws.receive_json()
        if frame.get("type") == target_type:
            return frame
    raise AssertionError(f"Did not receive frame type {target_type!r} within {max_frames} frames")


def test_ws_presence_multitab_and_invalid_token_4001(client: TestClient) -> None:
    m1 = claim_member(client)
    m2 = claim_member(client)
    assert m1["member_id"] == "001"
    assert m2["member_id"] == "002"

    # Invalid token closes with 4001
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(f"/ws/{m1['member_id']}?token=invalid-token") as ws_bad:
            ws_bad.receive_json()
    assert exc_info.value.code == 4001

    with client.websocket_connect(f"/ws/{m1['member_id']}?token={m1['session_token']}") as ws1_tab1:
        p1 = ws1_tab1.receive_json()
        assert p1 == {"type": "presence", "online_members": ["001"], "count": 1}

        with client.websocket_connect(f"/ws/{m2['member_id']}?token={m2['session_token']}") as ws2:
            p2_for_1 = ws1_tab1.receive_json()
            p2_for_2 = ws2.receive_json()
            assert p2_for_1 == {"type": "presence", "online_members": ["001", "002"], "count": 2}
            assert p2_for_2 == {"type": "presence", "online_members": ["001", "002"], "count": 2}

            online_api = client.get("/api/identity/online").json()
            assert online_api == {"online_members": ["001", "002"], "count": 2}

            # Multi-tab for 001: open tab 2, close tab 1 -> 001 stays online!
            with client.websocket_connect(f"/ws/{m1['member_id']}?token={m1['session_token']}") as ws1_tab2:
                _ = ws1_tab2.receive_json()
                _ = ws1_tab1.receive_json()
                _ = ws2.receive_json()

            # ws1_tab2 exited (closed), ws1_tab1 is still connected -> 001 remains online
            assert client.get("/api/identity/online").json()["online_members"] == ["001", "002"]

        # ws2 disconnected -> only 001 remains
        p_after_2 = _drain_until(ws1_tab1, "presence")
        assert p_after_2 == {"type": "presence", "online_members": ["001"], "count": 1}

    # Last tab for 001 closed -> 0 online
    assert client.get("/api/identity/online").json() == {"online_members": [], "count": 0}


def test_ws_chat_text_snippet_and_invalid_frames(client: TestClient) -> None:
    m1 = claim_member(client)
    m2 = claim_member(client)

    with (
        client.websocket_connect(f"/ws/{m1['member_id']}?token={m1['session_token']}") as ws1,
        client.websocket_connect(f"/ws/{m2['member_id']}?token={m2['session_token']}") as ws2,
    ):
        # Drain initial presence frames
        _ = ws1.receive_json()
        _ = ws1.receive_json()
        _ = ws2.receive_json()

        # Ping / Pong
        ws1.send_json({"type": "ping"})
        assert ws1.receive_json() == {"type": "pong"}

        # Text chat broadcast
        ws1.send_json({"type": "chat_text", "content": "Hello team 002!"})
        f1 = ws1.receive_json()
        f2 = ws2.receive_json()
        assert f1 == f2
        assert f1["type"] == "chat_message"
        assert f1["message"]["sender_id"] == "001"
        assert f1["message"]["msg_type"] == "text"
        assert f1["message"]["content"] == "Hello team 002!"

        # Code snippet broadcast
        ws2.send_json(
            {
                "type": "chat_snippet",
                "language": "python",
                "title": "utils.py",
                "content": "def add(a, b):\n    return a + b",
            }
        )
        s1 = ws1.receive_json()
        s2 = ws2.receive_json()
        assert s1 == s2
        assert s1["type"] == "chat_message"
        assert s1["message"]["sender_id"] == "002"
        assert s1["message"]["msg_type"] == "snippet"
        assert s1["message"]["language"] == "python"
        assert s1["message"]["title"] == "utils.py"
        assert "def add(a, b):" in s1["message"]["content"]

        # Invalid frames return error to sender only without dropping connection
        ws1.send_text("{not-valid-json")
        err_json = ws1.receive_json()
        assert err_json["type"] == "error"

        ws1.send_json({"type": "chat_text", "content": "   "})
        err_empty = ws1.receive_json()
        assert err_empty["type"] == "error"

        ws1.send_json({"type": "unknown_kind"})
        err_unknown = ws1.receive_json()
        assert err_unknown["type"] == "error"

        # Connection still alive after error frames
        ws1.send_json({"type": "chat_text", "content": "Still connected"})
        ok1 = ws1.receive_json()
        ok2 = ws2.receive_json()
        assert ok1["message"]["content"] == "Still connected"
        assert ok2["message"]["content"] == "Still connected"


def test_ws_upload_system_notification_delete_and_cleanup_broadcasts(client: TestClient) -> None:
    m1 = claim_member(client)
    m2 = claim_member(client)

    with (
        client.websocket_connect(f"/ws/{m1['member_id']}?token={m1['session_token']}") as ws1,
        client.websocket_connect(f"/ws/{m2['member_id']}?token={m2['session_token']}") as ws2,
    ):
        _ = ws1.receive_json()
        _ = ws1.receive_json()
        _ = ws2.receive_json()

        payload = b"SELECT * FROM users;\n"
        up = client.post(
            "/api/items/upload",
            data={"uploader_id": "001", "upload_mode": "file"},
            files=[("files", ("query.sql", payload, "text/sql"))],
        )
        assert up.status_code == 201
        item = up.json()["items"][0]

        added_2 = _drain_until(ws2, "item_added")
        assert added_2["item"]["id"] == item["id"]
        sys_2 = _drain_until(ws2, "chat_message")
        assert sys_2["message"]["sender_id"] == "SYSTEM"
        assert sys_2["message"]["msg_type"] == "system"
        assert "001" in sys_2["message"]["content"]
        assert "query.sql" in sys_2["message"]["content"]
        assert item["size_display"] in sys_2["message"]["content"]

        # Drain ws1 frames too
        _ = _drain_until(ws1, "item_added")
        _ = _drain_until(ws1, "chat_message")

        # Cleanup settings toggle broadcasts cleanup_settings
        put = client.put("/api/settings/cleanup", json={"enabled": False})
        assert put.status_code == 200
        assert _drain_until(ws2, "cleanup_settings") == {"type": "cleanup_settings", "enabled": False}

        # Delete broadcasts item_deleted
        d = client.delete(f"/api/items/{item['id']}")
        assert d.status_code == 200
        assert _drain_until(ws2, "item_deleted") == {"type": "item_deleted", "item_id": item["id"]}
