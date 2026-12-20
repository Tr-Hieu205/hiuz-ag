from __future__ import annotations

import asyncio

from fastapi import APIRouter, Body, HTTPException, Query, Request
from pydantic import BaseModel

from app.database import DEFAULT_WORKSPACE_ID
from app.services.identity_service import (
    IdentityError,
    claim_identity,
    get_member_names_map,
    update_member_display_name,
)
from app.services.workspace_service import WorkspaceError, require_workspace_access

router = APIRouter(prefix="/api/identity", tags=["identity"])


class ClaimRequest(BaseModel):
    member_id: str | None = None
    session_token: str | None = None


class RenameRequest(BaseModel):
    member_id: str
    session_token: str
    display_name: str | None = None


@router.post("/claim")
async def claim_member_identity(
    request: Request,
    payload: ClaimRequest | None = Body(default=None),
) -> dict[str, object]:
    db = request.app.state.db
    member_id = payload.member_id if payload is not None else None
    session_token = payload.session_token if payload is not None else None
    result = await asyncio.to_thread(claim_identity, db, member_id, session_token)
    if not result.get("reclaimed"):
        cloud_sync = getattr(request.app.state, "cloud_sync", None)
        if cloud_sync is not None:
            cloud_sync.request_sync()
    return dict(result)


@router.patch("/name")
async def rename_member_identity(
    request: Request,
    payload: RenameRequest,
) -> dict[str, object]:
    db = request.app.state.db
    ws_manager = request.app.state.ws_manager
    try:
        result = await asyncio.to_thread(
            update_member_display_name,
            db,
            payload.member_id,
            payload.session_token,
            payload.display_name,
        )
    except IdentityError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    await ws_manager.broadcast_all(
        {
            "type": "member_renamed",
            "member_id": result["member_id"],
            "display_name": result["display_name"],
        }
    )
    cloud_sync = getattr(request.app.state, "cloud_sync", None)
    if cloud_sync is not None:
        cloud_sync.request_sync()
    return dict(result)


@router.get("/names")
async def get_member_names(
    request: Request,
    ids: str = Query(default=""),
) -> dict[str, object]:
    db = request.app.state.db
    member_ids = [part.strip() for part in ids.split(",") if part.strip()][:200]
    member_names = await asyncio.to_thread(get_member_names_map, db, member_ids)
    return {"member_names": member_names}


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
    return {
        "online_members": online,
        "count": len(online),
    }
