from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import sqlite3
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request as UrlRequest, urlopen

from app.config import Settings

logger = logging.getLogger("codeshare.cloud_sync")

_SNAPSHOT_OBJECT_PATH = "codeshare-snapshot.zip"
_DB_ENTRY_NAME = "codeshare.db"
_STORAGE_PREFIX = "storage/"


class CloudSnapshotSync:
    """Optional free-tier persistence backed by Supabase Storage (no credit card required).

    When `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, and `SUPABASE_BUCKET` are set:
    - On startup: downloads `codeshare-snapshot.zip` if local DB is empty/fresh and restores
      SQLite DB + uploaded files.
    - Periodically (and on graceful shutdown): creates a consistent SQLite backup + storage
      zip snapshot and uploads it only when content has changed.
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.url = settings.supabase_url.rstrip("/")
        self.key = settings.supabase_service_role_key.strip()
        self.bucket = settings.supabase_bucket.strip() or "codeshare-backup"
        self.interval_seconds = max(15, settings.cloud_sync_interval_seconds)
        self._lock = threading.Lock()
        self._last_digest: str | None = None
        self._last_sync_at: float | None = None
        self._last_restore_at: float | None = None
        self._last_error: str | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.url and self.key and self.bucket)

    def _object_endpoint(self) -> str:
        return f"{self.url}/storage/v1/object/{self.bucket}/{_SNAPSHOT_OBJECT_PATH}"

    def _bucket_endpoint(self) -> str:
        return f"{self.url}/storage/v1/bucket"

    def _ensure_bucket(self) -> bool:
        body = json.dumps({"id": self.bucket, "name": self.bucket, "public": False}).encode("utf-8")
        req = UrlRequest(
            self._bucket_endpoint(),
            data=body,
            headers=self._headers({"Content-Type": "application/json"}),
            method="POST",
        )
        try:
            with urlopen(req, timeout=15) as resp:
                return 200 <= getattr(resp, "status", 200) < 300
        except HTTPError as exc:
            # 409 Conflict means the bucket already exists
            return exc.code == 409
        except (URLError, TimeoutError, OSError):
            return False

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.key}",
            "apikey": self.key,
        }
        if extra:
            headers.update(extra)
        return headers

    def restore_on_startup(self) -> bool:
        if not self.enabled:
            return False

        with self._lock:
            try:
                req = UrlRequest(self._object_endpoint(), headers=self._headers(), method="GET")
                with urlopen(req, timeout=20) as resp:
                    payload = resp.read()
            except HTTPError as exc:
                if exc.code in (400, 404):
                    self._last_error = None
                    return False
                self._last_error = f"restore HTTP {exc.code}"
                logger.warning("Cloud snapshot restore failed: HTTP %s", exc.code)
                return False
            except (URLError, TimeoutError, OSError) as exc:
                self._last_error = f"restore network error: {exc}"
                logger.warning("Cloud snapshot restore failed: %s", exc)
                return False

            if not payload:
                return False

            try:
                self._apply_snapshot_bytes(payload)
                self._last_digest = hashlib.sha256(payload).hexdigest()
                self._last_restore_at = time.time()
                self._last_error = None
                logger.info("Restored CodeShare state from Supabase Storage snapshot (%d bytes)", len(payload))
                return True
            except Exception as exc:
                self._last_error = f"restore extract error: {exc}"
                logger.warning("Cloud snapshot extract failed: %s", exc)
                return False

    def _apply_snapshot_bytes(self, payload: bytes) -> None:
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings.storage_dir.mkdir(parents=True, exist_ok=True)
        storage_root = self.settings.storage_dir.resolve()

        with zipfile.ZipFile(io.BytesIO(payload), "r") as zf:
            names = zf.namelist()
            if _DB_ENTRY_NAME in names:
                db_bytes = zf.read(_DB_ENTRY_NAME)
                for suffix in ("-wal", "-shm"):
                    sidecar = Path(f"{self.settings.db_path}{suffix}")
                    sidecar.unlink(missing_ok=True)
                tmp_db = self.settings.data_dir / f".restore_{os.getpid()}.db"
                tmp_db.write_bytes(db_bytes)
                tmp_db.replace(self.settings.db_path)

            for name in names:
                if not name.startswith(_STORAGE_PREFIX) or name.endswith("/"):
                    continue
                rel = name[len(_STORAGE_PREFIX) :].lstrip("/")
                if not rel or ".." in Path(rel).parts:
                    continue
                target = (storage_root / rel).resolve()
                if not target.is_relative_to(storage_root):
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(zf.read(name))

    def _build_snapshot_bytes(self) -> bytes | None:
        if not self.settings.db_path.is_file():
            return None

        tmp_fd, tmp_db_name = tempfile.mkstemp(prefix="codeshare_bk_", suffix=".db")
        os.close(tmp_fd)
        tmp_db_path = Path(tmp_db_name)
        try:
            src_conn = sqlite3.connect(str(self.settings.db_path), timeout=15.0)
            dst_conn = sqlite3.connect(str(tmp_db_path))
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
                src_conn.close()

            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                zf.write(tmp_db_path, arcname=_DB_ENTRY_NAME)
                storage_dir = self.settings.storage_dir
                if storage_dir.is_dir():
                    for file_path in sorted(storage_dir.rglob("*")):
                        if not file_path.is_file():
                            continue
                        if file_path.name.startswith(".healthcheck_"):
                            continue
                        rel = file_path.relative_to(storage_dir).as_posix()
                        zf.write(file_path, arcname=f"{_STORAGE_PREFIX}{rel}")
            return buf.getvalue()
        finally:
            tmp_db_path.unlink(missing_ok=True)

    def sync_now(self, force: bool = False) -> bool:
        if not self.enabled:
            return False

        with self._lock:
            try:
                payload = self._build_snapshot_bytes()
            except Exception as exc:
                self._last_error = f"snapshot build error: {exc}"
                logger.warning("Cloud snapshot build failed: %s", exc)
                return False

            if not payload:
                return False

            digest = hashlib.sha256(payload).hexdigest()
            if not force and digest == self._last_digest:
                return False

            for attempt in range(2):
                req = UrlRequest(
                    self._object_endpoint(),
                    data=payload,
                    headers=self._headers(
                        {
                            "Content-Type": "application/zip",
                            "x-upsert": "true",
                        }
                    ),
                    method="POST",
                )
                try:
                    with urlopen(req, timeout=30) as resp:
                        status = getattr(resp, "status", 200)
                    if 200 <= status < 300:
                        self._last_digest = digest
                        self._last_sync_at = time.time()
                        self._last_error = None
                        return True
                    self._last_error = f"sync HTTP {status}"
                    return False
                except HTTPError as exc:
                    if attempt == 0 and exc.code in (400, 404) and self._ensure_bucket():
                        continue
                    self._last_error = f"sync HTTP {exc.code}"
                    logger.warning("Cloud snapshot upload failed: HTTP %s", exc.code)
                    return False
                except (URLError, TimeoutError, OSError) as exc:
                    self._last_error = f"sync network error: {exc}"
                    logger.warning("Cloud snapshot upload failed: %s", exc)
                    return False
            return False

    def touch_keepalive(self) -> bool:
        """Prevent Supabase Free tier from pausing after 7 days without API activity."""
        if not self.enabled:
            return False
        req = UrlRequest(
            f"{self._bucket_endpoint()}/{self.bucket}",
            headers=self._headers(),
            method="GET",
        )
        try:
            with urlopen(req, timeout=15) as resp:
                return 200 <= getattr(resp, "status", 200) < 300
        except (HTTPError, URLError, TimeoutError, OSError):
            return False

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "provider": "supabase_storage" if self.enabled else "local_only",
            "bucket": self.bucket if self.enabled else None,
            "last_restore_at": self._last_restore_at,
            "last_sync_at": self._last_sync_at,
            "last_error": self._last_error,
        }


async def periodic_cloud_sync_loop(sync: CloudSnapshotSync) -> None:
    if not sync.enabled:
        return
    interval = sync.interval_seconds
    last_touch = time.time()
    keepalive_every = 6 * 3600
    while True:
        try:
            await asyncio.sleep(interval)
            synced = await asyncio.to_thread(sync.sync_now, False)
            now = time.time()
            if synced:
                last_touch = now
            elif now - last_touch >= keepalive_every:
                await asyncio.to_thread(sync.touch_keepalive)
                last_touch = now
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
