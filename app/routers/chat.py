from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, WebSocket, WebSocketDisconnect

from app.database import DEFAULT_WORKSPACE_ID, Database, utc_now_str
from app.services.identity_service import get_member_display_name, verify_member_token
from app.services.workspace_service import WorkspaceError, require_workspace_access

MAX_TEXT_LEN = 20000
MAX_SNIPPET_LEN = 50000
MAX_TITLE_LEN = 120
MAX_LANG_LEN = 40

router = APIRouter(tags=["chat"])


def _fetch_chat_history(db: Database, workspace_id: str, limit: int) -> list[dict[str, Any]]:
    safe_limit = max(1, min(limit, 500))
    with db.read() as conn:
        rows = conn.execute(
            """
            SELECT
                c.id,
                c.workspace_id,
                c.sender_id,
                m.display_name AS sender_name,
                c.msg_type,
                c.content,
                c.language,
                c.title,
                c.created_at
            FROM chat_messages c
            LEFT JOIN members m ON m.member_id = c.sender_id
            WHERE c.workspace_id = ?
            ORDER BY c.id DESC
            LIMIT ?
            """,
            (workspace_id, safe_limit),
        ).fetchall()
    rows_asc = list(reversed(rows))
    return [
        {
            "id": int(r["id"]),
            "workspace_id": r["workspace_id"],
            "sender_id": r["sender_id"],
            "sender_name": r["sender_name"],
            "msg_type": r["msg_type"],
            "content": r["content"],
            "language": r["language"],
            "title": r["title"],
            "created_at": r["created_at"],
        }
        for r in rows_asc
    ]


def _insert_chat_message(
    db: Database,
    workspace_id: str,
    sender_id: str,
    msg_type: str,
    content: str,
    language: str | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    now_str = utc_now_str()
    with db.transaction(immediate=True) as conn:
        cur = conn.execute(
            """
            INSERT INTO chat_messages (
                workspace_id, sender_id, msg_type, content, language, title, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (workspace_id, sender_id, msg_type, content, language, title, now_str),
        )
        msg_id = int(cur.lastrowid)
    return {
        "id": msg_id,
        "workspace_id": workspace_id,
        "sender_id": sender_id,
        "sender_name": get_member_display_name(db, sender_id),
        "msg_type": msg_type,
        "content": content,
        "language": language,
        "title": title,
        "created_at": now_str,
    }


@router.get("/api/chat/history")
async def get_chat_history(
    request: Request,
    limit: int = Query(default=200, ge=1, le=500),
    workspace_id: str = Query(default=DEFAULT_WORKSPACE_ID),
) -> dict[str, Any]:
    db = request.app.state.db
    token = request.headers.get("x-workspace-token")
    try:
        ws_row = await asyncio.to_thread(require_workspace_access, db, workspace_id, token)
    except WorkspaceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    messages = await asyncio.to_thread(_fetch_chat_history, db, ws_row["id"], limit)
    return {"messages": messages}


@router.websocket("/ws/{member_id}")
async def websocket_endpoint(
    websocket: WebSocket,
    member_id: str,
    token: str = Query(default=""),
    workspace_id: str = Query(default=DEFAULT_WORKSPACE_ID),
    access_token: str = Query(default=""),
) -> None:
    db = websocket.app.state.db
    ws_manager = websocket.app.state.ws_manager

    is_valid = await asyncio.to_thread(verify_member_token, db, member_id, token)
    if not is_valid:
        await websocket.accept()
        await websocket.close(code=4001)
        return

    try:
        ws_row = await asyncio.to_thread(
            require_workspace_access, db, workspace_id, access_token or None
        )
    except WorkspaceError as exc:
        await websocket.accept()
        await websocket.close(code=4403 if exc.status_code == 403 else 4404)
        return

    room_id = ws_row["id"]
    cloud_sync = getattr(websocket.app.state, "cloud_sync", None)
    await ws_manager.connect(
        member_id,
        websocket,
        workspace_id=room_id,
        access_token=access_token or None,
    )
    try:
        while True:
            raw_text = await websocket.receive_text()
            try:
                frame = json.loads(raw_text)
            except json.JSONDecodeError:
                await ws_manager.send_personal(
                    websocket,
                    {"type": "error", "detail": "Invalid JSON payload"},
                )
                continue

            if not isinstance(frame, dict):
                await ws_manager.send_personal(
                    websocket,
                    {"type": "error", "detail": "Payload must be a JSON object"},
                )
                continue

            frame_type = frame.get("type")
            if frame_type == "ping":
                await ws_manager.send_personal(websocket, {"type": "pong"})
                continue

            if frame_type == "chat_text":
                content = frame.get("content")
                if not isinstance(content, str) or not content.strip():
                    await ws_manager.send_personal(
                        websocket,
                        {"type": "error", "detail": "Message content cannot be empty"},
                    )
                    continue
                if len(content) > MAX_TEXT_LEN:
                    await ws_manager.send_personal(
                        websocket,
                        {"type": "error", "detail": "Message exceeds maximum length"},
                    )
                    continue

                msg = await asyncio.to_thread(
                    _insert_chat_message, db, room_id, member_id, "text", content
                )
                await ws_manager.broadcast(
                    {"type": "chat_message", "message": msg},
                    workspace_id=room_id,
                )
                if cloud_sync is not None:
                    cloud_sync.request_sync()
            elif frame_type == "chat_snippet":
                content = frame.get("content")
                if not isinstance(content, str) or not content.strip():
                    await ws_manager.send_personal(
                        websocket,
                        {"type": "error", "detail": "Snippet content cannot be empty"},
                    )
                    continue
                if len(content) > MAX_SNIPPET_LEN:
                    await ws_manager.send_personal(
                        websocket,
                        {"type": "error", "detail": "Snippet exceeds maximum length"},
                    )
                    continue

                raw_lang = frame.get("language")
                language = (
                    raw_lang.strip()[:MAX_LANG_LEN]
                    if isinstance(raw_lang, str) and raw_lang.strip()
                    else "plaintext"
                )
                raw_title = frame.get("title")
                title = (
                    raw_title.strip()[:MAX_TITLE_LEN]
                    if isinstance(raw_title, str) and raw_title.strip()
                    else None
                )

                msg = await asyncio.to_thread(
                    _insert_chat_message,
                    db,
                    room_id,
                    member_id,
                    "snippet",
                    content,
                    language,
                    title,
                )
                await ws_manager.broadcast(
                    {"type": "chat_message", "message": msg},
                    workspace_id=room_id,
                )
                if cloud_sync is not None:
                    cloud_sync.request_sync()
            else:
                await ws_manager.send_personal(
                    websocket,
                    {"type": "error", "detail": f"Unknown frame type: {frame_type}"},
                )
    except WebSocketDisconnect:
        pass
    finally:
        await ws_manager.disconnect(member_id, websocket, workspace_id=room_id)
