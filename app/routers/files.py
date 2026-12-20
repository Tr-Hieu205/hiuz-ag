from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException

from app.database import DEFAULT_WORKSPACE_ID, get_cleanup_enabled, set_cleanup_enabled
from app.services.identity_service import member_exists
from app.services.storage_service import (
    StorageError,
    delete_item,
    get_item_tree,
    get_item_workspace_id,
    ingest_upload,
    list_items,
    prepare_download_response,
    preview_item_file,
    run_cleanup_grouped,
)
from app.services.workspace_service import (
    WorkspaceError,
    get_workspace_public,
    require_workspace_access,
)

router = APIRouter(tags=["files"])


class CleanupSettingRequest(BaseModel):
    enabled: bool


def _parse_bool(raw: Any, default: bool = True) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def _extract_workspace_token(request: Request) -> str | None:
    token = request.headers.get("x-workspace-token")
    if token:
        return token.strip()
    return None


async def _require_item_access(request: Request, item_id: str) -> str:
    db = request.app.state.db
    token = _extract_workspace_token(request)
    item_ws_id = await asyncio.to_thread(get_item_workspace_id, db, item_id)
    if item_ws_id is None:
        raise HTTPException(status_code=404, detail="Item not found")
    try:
        await asyncio.to_thread(require_workspace_access, db, item_ws_id, token)
    except WorkspaceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return item_ws_id


@router.post("/api/items/upload", status_code=201)
async def upload_items(request: Request) -> dict[str, Any]:
    db = request.app.state.db
    settings = request.app.state.settings
    ws_manager = request.app.state.ws_manager

    try:
        form = await request.form(
            max_files=settings.max_extract_files + 100,
            max_fields=settings.max_extract_files + 100,
        )
    except MultiPartException as exc:
        raise HTTPException(status_code=400, detail=f"Invalid multipart payload: {exc}") from exc

    uploader_id_raw = form.get("uploader_id")
    upload_mode_raw = form.get("upload_mode")
    workspace_id_raw = form.get("workspace_id")
    smart_filter_raw = form.get("smart_filter")
    project_name_raw = form.get("project_name")
    relative_paths_raw = form.get("relative_paths")

    uploader_id = str(uploader_id_raw).strip() if uploader_id_raw is not None else ""
    upload_mode = str(upload_mode_raw).strip() if upload_mode_raw is not None else ""
    workspace_id = (
        str(workspace_id_raw).strip()
        if workspace_id_raw is not None and str(workspace_id_raw).strip()
        else DEFAULT_WORKSPACE_ID
    )
    smart_filter = _parse_bool(smart_filter_raw, default=True)
    project_name = str(project_name_raw) if isinstance(project_name_raw, str) else None
    relative_paths = str(relative_paths_raw) if isinstance(relative_paths_raw, str) else None

    token = _extract_workspace_token(request)
    try:
        ws_row = await asyncio.to_thread(require_workspace_access, db, workspace_id, token)
    except WorkspaceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    if not uploader_id:
        raise HTTPException(status_code=400, detail="uploader_id is required")

    valid_member = await asyncio.to_thread(member_exists, db, uploader_id)
    if not valid_member:
        raise HTTPException(status_code=400, detail="Unknown uploader_id")

    files = [v for v in form.getlist("files") if isinstance(v, UploadFile)]
    if not files:
        raise HTTPException(status_code=400, detail="At least one file is required")

    try:
        items, messages = await ingest_upload(
            db,
            settings,
            uploader_id=uploader_id,
            upload_mode=upload_mode,
            files=files,
            smart_filter=smart_filter,
            project_name=project_name,
            relative_paths_raw=relative_paths,
            workspace_id=ws_row["id"],
        )
    except StorageError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    room_id = ws_row["id"]
    for item in items:
        await ws_manager.broadcast({"type": "item_added", "item": item}, workspace_id=room_id)
    for msg in messages:
        await ws_manager.broadcast({"type": "chat_message", "message": msg}, workspace_id=room_id)

    updated_ws = await asyncio.to_thread(get_workspace_public, db, room_id)
    await ws_manager.broadcast_all({"type": "workspace_updated", "workspace": updated_ws})
    cloud_sync = getattr(request.app.state, "cloud_sync", None)
    if cloud_sync is not None:
        cloud_sync.request_sync()

    return {"items": items}


@router.get("/api/items")
async def get_items(
    request: Request,
    workspace_id: str = Query(default=DEFAULT_WORKSPACE_ID),
) -> dict[str, Any]:
    db = request.app.state.db
    token = _extract_workspace_token(request)
    try:
        ws_row = await asyncio.to_thread(require_workspace_access, db, workspace_id, token)
    except WorkspaceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    items = await asyncio.to_thread(list_items, db, ws_row["id"])
    return {"items": items}


@router.get("/api/items/{item_id}/tree")
async def get_tree(request: Request, item_id: str) -> dict[str, Any]:
    await _require_item_access(request, item_id)
    db = request.app.state.db
    try:
        return await asyncio.to_thread(get_item_tree, db, item_id)
    except StorageError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.get("/api/items/{item_id}/preview")
async def get_preview(
    request: Request,
    item_id: str,
    path: str | None = Query(default=None),
) -> dict[str, Any]:
    await _require_item_access(request, item_id)
    db = request.app.state.db
    settings = request.app.state.settings
    try:
        return await asyncio.to_thread(preview_item_file, db, settings, item_id, path)
    except StorageError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.get("/api/items/{item_id}/download")
async def download_item(
    request: Request,
    item_id: str,
    path: str | None = Query(default=None),
    format: str | None = Query(default=None),
):
    await _require_item_access(request, item_id)
    db = request.app.state.db
    settings = request.app.state.settings
    try:
        return await prepare_download_response(db, settings, item_id, rel_path=path, fmt=format)
    except StorageError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.delete("/api/items/{item_id}")
async def remove_item(request: Request, item_id: str) -> dict[str, Any]:
    item_ws_id = await _require_item_access(request, item_id)
    db = request.app.state.db
    settings = request.app.state.settings
    ws_manager = request.app.state.ws_manager

    deleted = await asyncio.to_thread(delete_item, db, settings, item_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Item not found")

    await ws_manager.broadcast(
        {"type": "item_deleted", "item_id": item_id},
        workspace_id=item_ws_id,
    )
    updated_ws = await asyncio.to_thread(get_workspace_public, db, item_ws_id)
    await ws_manager.broadcast_all({"type": "workspace_updated", "workspace": updated_ws})
    cloud_sync = getattr(request.app.state, "cloud_sync", None)
    if cloud_sync is not None:
        cloud_sync.request_sync()
    return {"deleted": True, "item_id": item_id}


@router.get("/api/settings/cleanup")
async def get_cleanup_setting(request: Request) -> dict[str, Any]:
    db = request.app.state.db
    settings = request.app.state.settings
    enabled = await asyncio.to_thread(get_cleanup_enabled, db)
    return {
        "enabled": enabled,
        "ttl_hours": settings.cleanup_ttl_seconds // 3600,
        "ttl_seconds": settings.cleanup_ttl_seconds,
    }


@router.put("/api/settings/cleanup")
async def update_cleanup_setting(
    request: Request,
    payload: CleanupSettingRequest,
) -> dict[str, Any]:
    db = request.app.state.db
    settings = request.app.state.settings
    ws_manager = request.app.state.ws_manager
    enabled = await asyncio.to_thread(set_cleanup_enabled, db, payload.enabled)
    await ws_manager.broadcast_all({"type": "cleanup_settings", "enabled": enabled})
    cloud_sync = getattr(request.app.state, "cloud_sync", None)
    if cloud_sync is not None:
        cloud_sync.request_sync()
    return {
        "enabled": enabled,
        "ttl_hours": settings.cleanup_ttl_seconds // 3600,
        "ttl_seconds": settings.cleanup_ttl_seconds,
    }


@router.post("/api/cleanup/run")
async def trigger_cleanup(
    request: Request,
    force_ttl_seconds: int | None = Query(default=None, ge=0),
) -> dict[str, Any]:
    if force_ttl_seconds is not None:
        raise HTTPException(
            status_code=403,
            detail="Custom force_ttl_seconds wipe is disabled for data safety",
        )
    db = request.app.state.db
    settings = request.app.state.settings
    ws_manager = request.app.state.ws_manager

    grouped = await asyncio.to_thread(run_cleanup_grouped, db, settings, None)
    all_deleted: list[str] = []
    for wid, ids in grouped.items():
        all_deleted.extend(ids)
        await ws_manager.broadcast(
            {"type": "cleanup_completed", "deleted_ids": ids},
            workspace_id=wid,
        )
        try:
            updated_ws = await asyncio.to_thread(get_workspace_public, db, wid)
            await ws_manager.broadcast_all({"type": "workspace_updated", "workspace": updated_ws})
        except WorkspaceError:
            pass
    if all_deleted:
        cloud_sync = getattr(request.app.state, "cloud_sync", None)
        if cloud_sync is not None:
            cloud_sync.request_sync()
    return {"deleted_ids": all_deleted, "deleted_count": len(all_deleted)}
