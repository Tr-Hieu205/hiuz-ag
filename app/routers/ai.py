from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.database import DEFAULT_WORKSPACE_ID, Database, utc_now_str
from app.services.identity_service import get_member_display_name
from app.services.ai_service import (
    AIError,
    collect_context_snippets,
    generate_ai_reply,
    list_workspace_context_entries,
)
from app.services.workspace_service import WorkspaceError, require_workspace_access

router = APIRouter(prefix="/api/ai", tags=["ai"])


class InlineFileInput(BaseModel):
    name: str
    content: str


class AskAIRequest(BaseModel):
    workspace_id: str = DEFAULT_WORKSPACE_ID
    prompt: str
    file_paths: list[str] = Field(default_factory=list)
    inline_files: list[InlineFileInput] = Field(default_factory=list)
    share_to_room: bool = False
    sender_id: str = "001"


def _extract_workspace_token(request: Request) -> str | None:
    token = request.headers.get("x-workspace-token")
    if token:
        return token.strip()
    return None


def _persist_shared_ai_message(
    db: Database,
    workspace_id: str,
    sender_id: str,
    prompt: str,
    answer: str,
    model_used: str,
    included_files: list[str],
) -> dict[str, Any]:
    now_str = utc_now_str()
    clean_sender = (sender_id or "001").strip()[:24]
    sender_name = get_member_display_name(db, clean_sender)
    sender_label = f"{sender_name} ({clean_sender})" if sender_name else clean_sender
    short_prompt = " ".join(prompt.strip().split())
    if len(short_prompt) > 100:
        short_prompt = short_prompt[:97] + "..."
    ctx_suffix = f" ({len(included_files)} file)" if included_files else ""
    title = f"[{sender_label}] {short_prompt}{ctx_suffix}"

    with db.transaction(immediate=True) as conn:
        cur = conn.execute(
            """
            INSERT INTO chat_messages (
                workspace_id, sender_id, msg_type, content, language, title, created_at
            )
            VALUES (?, 'AI', 'ai', ?, ?, ?, ?)
            """,
            (workspace_id, answer, model_used, title, now_str),
        )
        msg_id = int(cur.lastrowid)

    return {
        "id": msg_id,
        "workspace_id": workspace_id,
        "sender_id": "AI",
        "msg_type": "ai",
        "content": answer,
        "language": model_used,
        "title": title,
        "created_at": now_str,
    }


@router.get("/context")
async def get_ai_context(
    request: Request,
    workspace_id: str = Query(default=DEFAULT_WORKSPACE_ID),
) -> dict[str, Any]:
    db = request.app.state.db
    settings = request.app.state.settings
    token = _extract_workspace_token(request)
    try:
        ws_row = await asyncio.to_thread(require_workspace_access, db, workspace_id, token)
    except WorkspaceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    entries = await asyncio.to_thread(
        list_workspace_context_entries, db, settings, ws_row["id"]
    )
    return {"entries": entries}


@router.post("/ask")
async def ask_ai(
    request: Request,
    payload: AskAIRequest,
) -> dict[str, Any]:
    db = request.app.state.db
    settings = request.app.state.settings
    ws_manager = request.app.state.ws_manager
    token = _extract_workspace_token(request)

    try:
        ws_row = await asyncio.to_thread(
            require_workspace_access, db, payload.workspace_id, token
        )
    except WorkspaceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    room_id = ws_row["id"]
    inline_dicts = [{"name": f.name, "content": f.content} for f in payload.inline_files]

    try:
        ctx = await asyncio.to_thread(
            collect_context_snippets,
            db,
            settings,
            room_id,
            payload.file_paths,
            inline_dicts,
        )
        answer, model_used = await asyncio.to_thread(
            generate_ai_reply,
            settings,
            payload.prompt,
            ctx["snippets"],
        )
    except AIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    shared_message: dict[str, Any] | None = None
    if payload.share_to_room:
        shared_message = await asyncio.to_thread(
            _persist_shared_ai_message,
            db,
            room_id,
            payload.sender_id,
            payload.prompt,
            answer,
            model_used,
            ctx["included_files"],
        )
        await ws_manager.broadcast(
            {"type": "chat_message", "message": shared_message},
            workspace_id=room_id,
        )
        cloud_sync = getattr(request.app.state, "cloud_sync", None)
        if cloud_sync is not None:
            cloud_sync.request_sync()

    return {
        "answer": answer,
        "model": model_used,
        "included_files": ctx["included_files"],
        "skipped_count": ctx["skipped_count"],
        "truncated": ctx["truncated"],
        "shared": bool(payload.share_to_room),
        "message": shared_message,
    }
