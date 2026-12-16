from __future__ import annotations

import asyncio
import shutil
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.config import Settings
from app.database import Database, utc_now_str

router = APIRouter(tags=["health"])

REQUIRED_TABLES = ("workspaces", "items", "chat_messages")


def _probe_database(db: Database) -> tuple[bool, str, dict[str, int]]:
    counts: dict[str, int] = {}
    try:
        with db.read() as conn:
            conn.execute("SELECT 1").fetchone()
            existing = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            missing = [t for t in REQUIRED_TABLES if t not in existing]
            if missing:
                return False, f"missing tables: {', '.join(missing)}", counts
            for table in REQUIRED_TABLES:
                row = conn.execute(f"SELECT COUNT(*) AS cnt FROM {table}").fetchone()
                counts[table] = int(row["cnt"]) if row is not None else 0
        return True, "ok", counts
    except Exception as exc:
        return False, f"error: {exc}", counts


def _probe_storage(storage_dir: Path) -> tuple[bool, float, str | None]:
    free_disk_mb = 0.0
    probe_file: Path | None = None
    try:
        storage_dir.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(storage_dir)
        free_disk_mb = round(usage.free / (1024 * 1024), 2)

        token = f"health-{uuid.uuid4().hex}".encode("ascii")
        probe_file = storage_dir / f".healthcheck_{uuid.uuid4().hex}.tmp"
        probe_file.write_bytes(token)
        read_back = probe_file.read_bytes()
        if read_back != token:
            return False, free_disk_mb, "storage readback mismatch"
        return True, free_disk_mb, None
    except Exception as exc:
        return False, free_disk_mb, str(exc)
    finally:
        if probe_file is not None:
            try:
                probe_file.unlink(missing_ok=True)
            except OSError:
                pass


@router.get("/api/health")
async def get_health(request: Request) -> JSONResponse:
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    ws_manager = request.app.state.ws_manager

    db_ok, db_status, db_tables = await asyncio.to_thread(_probe_database, db)
    storage_writable, free_disk_mb, storage_error = await asyncio.to_thread(
        _probe_storage, settings.storage_dir
    )

    ws_ok = False
    ws_info: dict[str, Any]
    try:
        ws_info = await ws_manager.health_snapshot()
        ws_ok = ws_info.get("status") == "ok"
    except Exception as exc:
        ws_info = {"status": f"error: {exc}", "active_rooms": 0, "active_connections": 0}

    cloud_sync = getattr(request.app.state, "cloud_sync", None)
    cloud_sync_info = (
        cloud_sync.status_snapshot()
        if cloud_sync is not None
        else {"enabled": False, "provider": "local_only"}
    )

    overall_ok = bool(db_ok and storage_writable and ws_ok)
    payload: dict[str, Any] = {
        "ok": overall_ok,
        "db_status": db_status,
        "db_tables": db_tables,
        "storage_writable": storage_writable,
        "storage_dir": str(settings.storage_dir),
        "free_disk_mb": free_disk_mb,
        "ws_manager": ws_info,
        "cloud_sync": cloud_sync_info,
        "timestamp": utc_now_str(),
    }
    if storage_error is not None:
        payload["storage_error"] = storage_error

    return JSONResponse(status_code=200 if overall_ok else 503, content=payload)
