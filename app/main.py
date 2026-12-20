from __future__ import annotations

import asyncio
import mimetypes
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.config import Settings, get_settings
from app.database import Database, get_cleanup_enabled
from app.routers import ai, chat, files, health, identity, workspaces
from app.services.cloud_sync import CloudSnapshotSync, periodic_cloud_sync_loop
from app.services.storage_service import run_cleanup_grouped
from app.services.workspace_service import WorkspaceError, get_workspace_public
from app.services.ws_manager import ConnectionManager

_FORCED_STATIC_MIME: dict[str, str] = {
    ".js": "application/javascript",
    ".mjs": "application/javascript",
    ".css": "text/css",
    ".svg": "image/svg+xml",
}


def _register_static_mimetypes() -> None:
    if not mimetypes.inited:
        mimetypes.init()
    for ext, mime in _FORCED_STATIC_MIME.items():
        mimetypes.add_type(mime, ext, strict=True)
        mimetypes.types_map[ext] = mime


_register_static_mimetypes()


class _SafeStaticFiles(StaticFiles):
    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        full_path = args[0] if args else kwargs.get("full_path", "")
        ext = Path(str(full_path)).suffix.lower()
        forced = _FORCED_STATIC_MIME.get(ext)
        if forced:
            content_type = (
                f"{forced}; charset=utf-8"
                if forced.startswith(("text/", "application/javascript"))
                else forced
            )
            response.media_type = forced
            response.headers["content-type"] = content_type
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response


async def _periodic_cleanup_loop(app: FastAPI) -> None:
    settings: Settings = app.state.settings
    db: Database = app.state.db
    ws_manager: ConnectionManager = app.state.ws_manager
    interval = max(1, settings.cleanup_interval_seconds)

    while True:
        try:
            await asyncio.sleep(interval)
            enabled = await asyncio.to_thread(get_cleanup_enabled, db)
            if not enabled:
                continue
            grouped = await asyncio.to_thread(run_cleanup_grouped, db, settings, None)
            if grouped:
                cloud_sync = getattr(app.state, "cloud_sync", None)
                if cloud_sync is not None:
                    cloud_sync.request_sync()
            for wid, deleted_ids in grouped.items():
                await ws_manager.broadcast(
                    {"type": "cleanup_completed", "deleted_ids": deleted_ids},
                    workspace_id=wid,
                )
                try:
                    updated_ws = await asyncio.to_thread(get_workspace_public, db, wid)
                    await ws_manager.broadcast_all(
                        {"type": "workspace_updated", "workspace": updated_ws}
                    )
                except WorkspaceError:
                    pass
        except asyncio.CancelledError:
            raise
        except Exception:
            # Keep background cleanup resilient against transient OS/IO errors
            pass


def create_app(settings: Settings | None = None) -> FastAPI:
    _register_static_mimetypes()
    resolved_settings = settings if settings is not None else get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        resolved_settings.data_dir.mkdir(parents=True, exist_ok=True)
        resolved_settings.storage_dir.mkdir(parents=True, exist_ok=True)

        cloud_sync: CloudSnapshotSync = app.state.cloud_sync
        if cloud_sync.enabled and not resolved_settings.db_path.is_file():
            await asyncio.to_thread(cloud_sync.restore_on_startup)

        app.state.db.init_schema(
            auto_cleanup_enabled=resolved_settings.auto_cleanup_enabled
        )

        try:
            if await asyncio.to_thread(get_cleanup_enabled, app.state.db):
                await asyncio.to_thread(run_cleanup_grouped, app.state.db, resolved_settings, None)
        except Exception:
            pass

        cleanup_task = asyncio.create_task(_periodic_cleanup_loop(app))
        cloud_sync_task = (
            asyncio.create_task(periodic_cloud_sync_loop(cloud_sync))
            if cloud_sync.enabled
            else None
        )
        try:
            yield
        finally:
            cleanup_task.cancel()
            try:
                await cleanup_task
            except asyncio.CancelledError:
                pass
            if cloud_sync_task is not None:
                cloud_sync_task.cancel()
                try:
                    await cloud_sync_task
                except asyncio.CancelledError:
                    pass
                await asyncio.to_thread(cloud_sync.sync_now, False)

    enable_docs = (os.getenv("CODESHARE_ENABLE_DOCS") or "").strip() == "1"
    app = FastAPI(
        title="CodeShare",
        lifespan=lifespan,
        docs_url="/docs" if enable_docs else None,
        redoc_url="/redoc" if enable_docs else None,
        openapi_url="/openapi.json" if enable_docs else None,
    )
    app.state.settings = resolved_settings
    app.state.db = Database(resolved_settings.db_path)
    app.state.ws_manager = ConnectionManager()
    app.state.cloud_sync = CloudSnapshotSync(resolved_settings)

    app.include_router(identity.router)
    app.include_router(workspaces.router)
    app.include_router(chat.router)
    app.include_router(files.router)
    app.include_router(health.router)
    app.include_router(ai.router)

    app.mount(
        "/static",
        _SafeStaticFiles(directory=str(resolved_settings.static_dir), check_dir=False),
        name="static",
    )

    @app.get("/")
    async def serve_index() -> FileResponse:
        index_path = resolved_settings.static_dir / "index.html"
        if not index_path.is_file():
            raise HTTPException(status_code=404, detail="Frontend index.html not found")
        return FileResponse(
            str(index_path),
            headers={"Cache-Control": "no-cache, must-revalidate"},
        )

    return app


app = create_app()
