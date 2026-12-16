from __future__ import annotations

import asyncio

from fastapi import APIRouter, Body, HTTPException, Query, Request
from pydantic import BaseModel

from app.database import DEFAULT_WORKSPACE_ID
from app.services.identity_service import claim_identity
from app.services.workspace_service import WorkspaceError, require_workspace_access

router = APIRouter(prefix="/api/identity", tags=["identity"])


class ClaimRequest(BaseModel):
    member_id: str | None = None
    session_token: str | None = None


@router.post("/claim")
async def claim_member_identity(
    request: Request,
    payload: ClaimRequest | None = Body(default=None),
) -> dict[str, object]:
    db = request.app.state.db
    member_id = payload.member_id if payload is not None else None
    session_token = payload.session_token if payload is not None else None
    result = await asyncio.to_thread(claim_identity, db, member_id, session_token)
    return dict(result)


@router.get("/online")
async def get_online_members(
    request: Request,
    workspace_id: str = Query(default=DEFAULT_WORKSPACE_ID),
) -> dict[str, object]:
    db = request.app.state.db
    ws_manager = request.app.state.ws_manager
    token = request.headers.get("x-workspace-token")
    try:
        ws_row = await asyncio.to_thread(require_workspace_access, db, workspace_id, token)
    except WorkspaceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    online = await ws_manager.online_members(ws_row["id"])
    return {"online_members": online, "count": len(online)}
