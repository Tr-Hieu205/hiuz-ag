from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app.services.identity_service import member_exists
from app.services.workspace_service import (
    WorkspaceError,
    create_workspace,
    delete_workspace,
    list_workspaces,
    unlock_workspace,
    update_workspace,
)

router = APIRouter(prefix="/api/workspaces", tags=["workspaces"])


class CreateWorkspaceRequest(BaseModel):
    name: str
    is_private: bool = False
    password: str | None = None
    created_by: str = "SYSTEM"


class UnlockWorkspaceRequest(BaseModel):
    password: str


class UpdateWorkspaceRequest(BaseModel):
    name: str | None = None
    is_private: bool | None = None
    password: str | None = None


def _extract_workspace_token(request: Request) -> str | None:
    token = request.headers.get("x-workspace-token")
    if token:
        return token.strip()
    return None


@router.get("")
async def get_workspaces(request: Request) -> dict[str, Any]:
    db = request.app.state.db
    workspaces = await asyncio.to_thread(list_workspaces, db)
    return {"workspaces": workspaces}


@router.post("")
async def post_workspace(
    request: Request,
    payload: CreateWorkspaceRequest,
) -> dict[str, Any]:
    db = request.app.state.db
    ws_manager = request.app.state.ws_manager

    creator = (payload.created_by or "").strip()
    if creator != "SYSTEM":
        exists = await asyncio.to_thread(member_exists, db, creator)
        if not exists:
            raise HTTPException(status_code=400, detail="Mã thành viên tạo thư mục không hợp lệ")

    try:
        result = await asyncio.to_thread(
            create_workspace,
            db,
            payload.name,
            payload.is_private,
            payload.password,
            creator,
        )
    except WorkspaceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    await ws_manager.broadcast_all(
        {"type": "workspace_created", "workspace": result["workspace"]}
    )
    cloud_sync = getattr(request.app.state, "cloud_sync", None)
    if cloud_sync is not None:
        cloud_sync.request_sync()
    return result


@router.post("/{workspace_id}/unlock")
async def post_unlock_workspace(
    request: Request,
    workspace_id: str,
    payload: UnlockWorkspaceRequest,
) -> dict[str, Any]:
    db = request.app.state.db
    try:
        return await asyncio.to_thread(unlock_workspace, db, workspace_id, payload.password)
    except WorkspaceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.patch("/{workspace_id}")
async def patch_workspace(
    request: Request,
    workspace_id: str,
    payload: UpdateWorkspaceRequest,
) -> dict[str, Any]:
    db = request.app.state.db
    ws_manager = request.app.state.ws_manager
    token = _extract_workspace_token(request)

    try:
        result = await asyncio.to_thread(
            update_workspace,
            db,
            workspace_id,
            token,
            name=payload.name,
            is_private=payload.is_private,
            new_password=payload.password,
        )
    except WorkspaceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    await ws_manager.broadcast_all(
        {"type": "workspace_updated", "workspace": result["workspace"]}
    )
    if result.get("credentials_changed"):
        await ws_manager.revoke_room(
            workspace_id,
            {
                "type": "workspace_revoked",
                "workspace_id": workspace_id,
                "reason": "password_changed",
            },
            close_code=4403,
            exclude_token=token,
        )

    cloud_sync = getattr(request.app.state, "cloud_sync", None)
    if cloud_sync is not None:
        cloud_sync.request_sync()

    return {
        "workspace": result["workspace"],
        "unlock_token": result["unlock_token"],
    }


@router.delete("/{workspace_id}")
async def remove_workspace(
    request: Request,
    workspace_id: str,
) -> dict[str, Any]:
    db = request.app.state.db
    settings = request.app.state.settings
    ws_manager = request.app.state.ws_manager
    token = _extract_workspace_token(request)

    try:
        result = await asyncio.to_thread(
            delete_workspace, db, settings, workspace_id, token
        )
    except WorkspaceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    await ws_manager.revoke_room(
        workspace_id,
        {
            "type": "workspace_deleted",
            "workspace_id": workspace_id,
        },
        close_code=4404,
    )
    await ws_manager.broadcast_all(
        {"type": "workspace_deleted", "workspace_id": workspace_id}
    )
    cloud_sync = getattr(request.app.state, "cloud_sync", None)
    if cloud_sync is not None:
        cloud_sync.request_sync()
    return result
