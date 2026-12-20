from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import shutil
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

MAX_CHUNK_BYTES = 24 * 1024 * 1024
_IO_BUF_BYTES = 1024 * 1024
_PRECOMPRESSED_EXTS = frozenset({
    ".zip", ".rar", ".7z", ".gz", ".bz2", ".xz", ".tar",
    ".png", ".jpg", ".jpeg", ".webp", ".gif",
    ".mp4", ".mov", ".webm", ".mp3", ".wav", ".pdf",
})

_SNAPSHOT_OBJECT_PATH = "codeshare-snapshot.zip"
_MANIFEST_OBJECT_PATH = "cloud-manifest.json"
_DB_OBJECT_PATH = "db/codeshare-db.zip"
_DB_ENTRY_NAME = "codeshare.db"
_STORAGE_PREFIX = "storage/"


def _safe_dir_key(name: str) -> bool:
    return bool(name) and "/" not in name and "\\" not in name and name not in (".", "..")


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_IO_BUF_BYTES)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


class CloudSnapshotSync:
    """Free-tier persistence backed by Supabase Storage (streaming & chunked for <=50MB object cap).

    - SQLite DB (`db/codeshare-db.zip`) syncs independently so large uploads never block DB safety.
    - Each storage directory (`dirs/<name>/part_XXXX` + `manifest.json`) streams on disk in
      <=24 MB chunks to stay safely below Render's 512 MB RAM and Supabase Free's 50 MB object limit.
    - Falls back transparently to legacy `codeshare-snapshot.zip` if upgrading from an older bucket.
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
        self._last_db_digest: str | None = None
        self._synced_dirs: dict[str, str] = {}
        self._synced_dir_signatures: dict[str, tuple[tuple[str, int, int], ...]] = {}
        self._dirty_event: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.url and self.key and self.bucket)

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        if self._dirty_event is None:
            self._dirty_event = asyncio.Event()

    def request_sync(self) -> None:
        """Wake the background sync task so writes persist quickly instead of waiting full interval."""
        if not self.enabled or self._loop is None or self._dirty_event is None:
            return
        try:
            self._loop.call_soon_threadsafe(self._dirty_event.set)
        except RuntimeError:
            pass

    def _object_endpoint(self, obj_path: str = _SNAPSHOT_OBJECT_PATH) -> str:
        clean_path = obj_path.lstrip("/")
        return f"{self.url}/storage/v1/object/{self.bucket}/{clean_path}"

    def _bucket_endpoint(self) -> str:
        return f"{self.url}/storage/v1/bucket"

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.key}",
            "apikey": self.key,
        }
        if extra:
            headers.update(extra)
        return headers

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
            return exc.code == 409
        except (URLError, TimeoutError, OSError):
            return False

    def _upload_object(self, obj_path: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        for attempt in range(2):
            req = UrlRequest(
                self._object_endpoint(obj_path),
                data=data,
                headers=self._headers(
                    {
                        "Content-Type": content_type,
                        "x-upsert": "true",
                    }
                ),
                method="POST",
            )
            try:
                with urlopen(req, timeout=60) as resp:
                    status = getattr(resp, "status", 200)
                if 200 <= status < 300:
                    return
                raise RuntimeError(f"HTTP {status} for {obj_path}")
            except HTTPError as exc:
                if attempt == 0 and exc.code in (400, 404) and self._ensure_bucket():
                    continue
                raise

    def _delete_object(self, obj_path: str) -> None:
        req = UrlRequest(
            self._object_endpoint(obj_path),
            headers=self._headers(),
            method="DELETE",
        )
        try:
            with urlopen(req, timeout=15):
                pass
        except (HTTPError, URLError, TimeoutError, OSError):
            pass

    def _download_object_bytes(self, obj_path: str, timeout: int = 30) -> bytes | None:
        req = UrlRequest(self._object_endpoint(obj_path), headers=self._headers(), method="GET")
        try:
            with urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except HTTPError as exc:
            if exc.code in (400, 404):
                return None
            raise

    def _download_object_append(self, obj_path: str, out_file, hasher, timeout: int = 60) -> int:
        req = UrlRequest(self._object_endpoint(obj_path), headers=self._headers(), method="GET")
        written = 0
        with urlopen(req, timeout=timeout) as resp:
            while True:
                buf = resp.read(_IO_BUF_BYTES)
                if not buf:
                    break
                out_file.write(buf)
                hasher.update(buf)
                written += len(buf)
        return written

    def _dir_signature(self, dir_path: Path) -> tuple[tuple[str, int, int], ...]:
        entries: list[tuple[str, int, int]] = []
        for file_path in sorted(dir_path.rglob("*")):
            if not file_path.is_file() or file_path.name.startswith(".healthcheck_"):
                continue
            st = file_path.stat()
            entries.append((file_path.relative_to(dir_path).as_posix(), st.st_size, st.st_mtime_ns))
        return tuple(entries)

    def _build_db_archive_to_file(self, dst_zip: Path) -> None:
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

            with zipfile.ZipFile(dst_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                zf.write(tmp_db_path, arcname=_DB_ENTRY_NAME)
                storage_dir = self.settings.storage_dir
                if storage_dir.is_dir():
                    for file_path in sorted(storage_dir.iterdir()):
                        if file_path.is_file() and not file_path.name.startswith(".healthcheck_"):
                            zf.write(file_path, arcname=f"{_STORAGE_PREFIX}{file_path.name}")
        finally:
            tmp_db_path.unlink(missing_ok=True)

    def _zip_directory_to_file(self, dir_path: Path, dir_name: str, dst_zip: Path) -> None:
        with zipfile.ZipFile(dst_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as zf:
            for file_path in sorted(dir_path.rglob("*")):
                if not file_path.is_file() or file_path.name.startswith(".healthcheck_"):
                    continue
                rel = file_path.relative_to(dir_path).as_posix()
                arcname = f"{_STORAGE_PREFIX}{dir_name}/{rel}"
                compress_type = (
                    zipfile.ZIP_STORED
                    if file_path.suffix.lower() in _PRECOMPRESSED_EXTS
                    else zipfile.ZIP_DEFLATED
                )
                zf.write(file_path, arcname=arcname, compress_type=compress_type)

    def _apply_zip_file(self, zip_path: Path, *, restore_db: bool = True) -> None:
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings.storage_dir.mkdir(parents=True, exist_ok=True)
        storage_root = self.settings.storage_dir.resolve()

        with zipfile.ZipFile(zip_path, "r") as zf:
            for info in zf.infolist():
                name = info.filename
                if restore_db and name == _DB_ENTRY_NAME:
                    for suffix in ("-wal", "-shm"):
                        Path(f"{self.settings.db_path}{suffix}").unlink(missing_ok=True)
                    tmp_db = self.settings.data_dir / f".restore_{os.getpid()}.db"
                    with zf.open(info, "r") as src, tmp_db.open("wb") as dst:
                        shutil.copyfileobj(src, dst, _IO_BUF_BYTES)
                    tmp_db.replace(self.settings.db_path)
                    continue

                if not name.startswith(_STORAGE_PREFIX) or name.endswith("/"):
                    continue
                rel = name[len(_STORAGE_PREFIX) :].lstrip("/")
                if not rel or ".." in Path(rel).parts:
                    continue
                target = (storage_root / rel).resolve()
                if not target.is_relative_to(storage_root):
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, target.open("wb") as dst:
                    shutil.copyfileobj(src, dst, _IO_BUF_BYTES)

    def restore_on_startup(self) -> bool:
        if not self.enabled:
            return False

        with self._lock:
            try:
                manifest_raw = self._download_object_bytes(_MANIFEST_OBJECT_PATH, timeout=20)
            except HTTPError as exc:
                self._last_error = f"restore HTTP {exc.code}"
                logger.warning("Cloud manifest restore failed: HTTP %s", exc.code)
                return False
            except (URLError, TimeoutError, OSError) as exc:
                self._last_error = f"restore network error: {exc}"
                logger.warning("Cloud manifest restore failed: %s", exc)
                return False

            if manifest_raw is not None:
                return self._restore_v2(manifest_raw)

            return self._restore_legacy()

    def _restore_v2(self, manifest_raw: bytes) -> bool:
        try:
            manifest = json.loads(manifest_raw.decode("utf-8"))
        except Exception as exc:
            self._last_error = f"restore manifest parse error: {exc}"
            return False

        restored_any = False
        tmp_fd, tmp_db_zip_name = tempfile.mkstemp(prefix="codeshare_r_db_", suffix=".zip")
        os.close(tmp_fd)
        tmp_db_zip = Path(tmp_db_zip_name)
        try:
            with tmp_db_zip.open("wb") as fh:
                hasher = hashlib.sha256()
                try:
                    written = self._download_object_append(_DB_OBJECT_PATH, fh, hasher, timeout=30)
                except HTTPError as exc:
                    if exc.code not in (400, 404):
                        raise
                    written = 0
            if written > 0:
                self._apply_zip_file(tmp_db_zip, restore_db=True)
                self._last_db_digest = manifest.get("db_sha256") or hasher.hexdigest()
                restored_any = True
        except Exception as exc:
            self._last_error = f"restore db error: {exc}"
            logger.warning("Cloud DB restore failed: %s", exc)
            return False
        finally:
            tmp_db_zip.unlink(missing_ok=True)

        dirs = manifest.get("dirs") or {}
        if isinstance(dirs, list):
            dir_items = [(str(d), None) for d in dirs]
        elif isinstance(dirs, dict):
            dir_items = [(str(k), str(v) if v else None) for k, v in dirs.items()]
        else:
            dir_items = []

        for dir_name, expected_sha in dir_items:
            if not _safe_dir_key(dir_name):
                continue
            try:
                dir_meta_raw = self._download_object_bytes(f"dirs/{dir_name}/manifest.json", timeout=20)
                if not dir_meta_raw:
                    continue
                dir_meta = json.loads(dir_meta_raw.decode("utf-8"))
                chunks = int(dir_meta.get("chunks", 0))
                if chunks <= 0:
                    continue
                tmp_fd2, tmp_dir_zip_name = tempfile.mkstemp(prefix="codeshare_r_dir_", suffix=".zip")
                os.close(tmp_fd2)
                tmp_dir_zip = Path(tmp_dir_zip_name)
                try:
                    hasher = hashlib.sha256()
                    with tmp_dir_zip.open("wb") as out_f:
                        for idx in range(chunks):
                            self._download_object_append(
                                f"dirs/{dir_name}/part_{idx:04d}", out_f, hasher, timeout=60
                            )
                    actual_sha = hasher.hexdigest()
                    meta_sha = dir_meta.get("sha256") or expected_sha
                    if meta_sha and actual_sha != meta_sha:
                        logger.warning("Directory %s checksum mismatch during restore", dir_name)
                        continue
                    self._apply_zip_file(tmp_dir_zip, restore_db=False)
                    restored_dir = self.settings.storage_dir / dir_name
                    self._synced_dirs[dir_name] = actual_sha
                    if restored_dir.is_dir():
                        self._synced_dir_signatures[dir_name] = self._dir_signature(restored_dir)
                    restored_any = True
                finally:
                    tmp_dir_zip.unlink(missing_ok=True)
            except Exception as exc:
                self._last_error = f"restore dir {dir_name} error: {exc}"
                logger.warning("Cloud dir %s restore failed: %s", dir_name, exc)

        if restored_any:
            self._last_restore_at = time.time()
            self._last_error = None
        return restored_any

    def _restore_legacy(self) -> bool:
        try:
            payload = self._download_object_bytes(_SNAPSHOT_OBJECT_PATH, timeout=20)
        except HTTPError as exc:
            self._last_error = f"restore HTTP {exc.code}"
            logger.warning("Cloud snapshot restore failed: HTTP %s", exc.code)
            return False
        except (URLError, TimeoutError, OSError) as exc:
            self._last_error = f"restore network error: {exc}"
            logger.warning("Cloud snapshot restore failed: %s", exc)
            return False

        if not payload:
            self._last_error = None
            return False

        tmp_fd, tmp_zip_name = tempfile.mkstemp(prefix="codeshare_r_leg_", suffix=".zip")
        os.close(tmp_fd)
        tmp_zip = Path(tmp_zip_name)
        try:
            tmp_zip.write_bytes(payload)
            self._apply_zip_file(tmp_zip, restore_db=True)
            self._last_digest = hashlib.sha256(payload).hexdigest()
            self._last_restore_at = time.time()
            self._last_error = None
            logger.info("Restored CodeShare state from legacy snapshot (%d bytes)", len(payload))
            return True
        except Exception as exc:
            self._last_error = f"restore extract error: {exc}"
            logger.warning("Cloud snapshot extract failed: %s", exc)
            return False
        finally:
            tmp_zip.unlink(missing_ok=True)

    def _sync_single_directory(self, dir_name: str, dir_path: Path, force: bool) -> bool:
        sig = self._dir_signature(dir_path)
        if not force and self._synced_dir_signatures.get(dir_name) == sig and dir_name in self._synced_dirs:
            return False

        tmp_fd, tmp_zip_name = tempfile.mkstemp(prefix="codeshare_dir_", suffix=".zip")
        os.close(tmp_fd)
        tmp_zip = Path(tmp_zip_name)
        try:
            self._zip_directory_to_file(dir_path, dir_name, tmp_zip)
            zip_sha = _file_sha256(tmp_zip)
            if not force and self._synced_dirs.get(dir_name) == zip_sha:
                self._synced_dir_signatures[dir_name] = sig
                return False

            total_bytes = tmp_zip.stat().st_size
            chunk_idx = 0
            with tmp_zip.open("rb") as fh:
                while True:
                    chunk = fh.read(MAX_CHUNK_BYTES)
                    if not chunk and chunk_idx > 0:
                        break
                    self._upload_object(
                        f"dirs/{dir_name}/part_{chunk_idx:04d}",
                        chunk,
                        "application/octet-stream",
                    )
                    chunk_idx += 1
                    if len(chunk) < MAX_CHUNK_BYTES:
                        break

            dir_manifest = json.dumps(
                {"chunks": chunk_idx, "sha256": zip_sha, "total_bytes": total_bytes}
            ).encode("utf-8")
            self._upload_object(f"dirs/{dir_name}/manifest.json", dir_manifest, "application/json")
            self._synced_dirs[dir_name] = zip_sha
            self._synced_dir_signatures[dir_name] = sig
            return True
        finally:
            tmp_zip.unlink(missing_ok=True)

    def _remove_deleted_dir_from_cloud(self, dir_name: str) -> None:
        try:
            meta_raw = self._download_object_bytes(f"dirs/{dir_name}/manifest.json", timeout=15)
            chunks = 0
            if meta_raw:
                chunks = int(json.loads(meta_raw.decode("utf-8")).get("chunks", 0))
            for idx in range(chunks):
                self._delete_object(f"dirs/{dir_name}/part_{idx:04d}")
            self._delete_object(f"dirs/{dir_name}/manifest.json")
        except Exception:
            pass
        self._synced_dirs.pop(dir_name, None)
        self._synced_dir_signatures.pop(dir_name, None)

    def sync_now(self, force: bool = False) -> bool:
        if not self.enabled:
            return False

        with self._lock:
            if not self.settings.db_path.is_file():
                return False

            changed = False
            errors: list[str] = []

            # 1) Sync SQLite DB independently (small, critical metadata & messages)
            tmp_fd, tmp_db_zip_name = tempfile.mkstemp(prefix="codeshare_db_", suffix=".zip")
            os.close(tmp_fd)
            tmp_db_zip = Path(tmp_db_zip_name)
            try:
                self._build_db_archive_to_file(tmp_db_zip)
                db_sha = _file_sha256(tmp_db_zip)
                if force or db_sha != self._last_db_digest:
                    self._upload_object(_DB_OBJECT_PATH, tmp_db_zip.read_bytes(), "application/zip")
                    self._last_db_digest = db_sha
                    changed = True
            except HTTPError as exc:
                errors.append(f"db HTTP {exc.code}")
                logger.warning("Cloud DB upload failed: HTTP %s", exc.code)
            except Exception as exc:
                errors.append(f"db error: {exc}")
                logger.warning("Cloud DB upload failed: %s", exc)
            finally:
                tmp_db_zip.unlink(missing_ok=True)

            # 2) Sync each storage directory separately in <=24MB streamed chunks
            active_dirs: dict[str, Path] = {}
            storage_dir = self.settings.storage_dir
            if storage_dir.is_dir():
                for entry in sorted(storage_dir.iterdir()):
                    if entry.is_dir() and _safe_dir_key(entry.name):
                        active_dirs[entry.name] = entry

            removed_dirs = [d for d in list(self._synced_dirs.keys()) if d not in active_dirs]
            for d in removed_dirs:
                self._remove_deleted_dir_from_cloud(d)
                changed = True

            for dir_name, dir_path in active_dirs.items():
                try:
                    if self._sync_single_directory(dir_name, dir_path, force=force):
                        changed = True
                except HTTPError as exc:
                    errors.append(f"dir {dir_name} HTTP {exc.code}")
                    logger.warning("Cloud dir %s upload failed: HTTP %s", dir_name, exc.code)
                except Exception as exc:
                    errors.append(f"dir {dir_name} error: {exc}")
                    logger.warning("Cloud dir %s upload failed: %s", dir_name, exc)

            # 3) Write root cloud-manifest.json whenever anything changed
            if changed or force:
                try:
                    manifest_bytes = json.dumps(
                        {
                            "version": 2,
                            "db_sha256": self._last_db_digest,
                            "dirs": dict(sorted(self._synced_dirs.items())),
                            "updated_at": time.time(),
                        }
                    ).encode("utf-8")
                    self._upload_object(_MANIFEST_OBJECT_PATH, manifest_bytes, "application/json")
                except HTTPError as exc:
                    errors.append(f"manifest HTTP {exc.code}")
                except Exception as exc:
                    errors.append(f"manifest error: {exc}")

            if errors:
                self._last_error = "; ".join(errors)
            else:
                self._last_error = None
                if changed:
                    self._last_sync_at = time.time()

            return changed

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
            "synced_dirs_count": len(self._synced_dirs),
            "last_restore_at": self._last_restore_at,
            "last_sync_at": self._last_sync_at,
            "last_error": self._last_error,
        }


async def periodic_cloud_sync_loop(sync: CloudSnapshotSync) -> None:
    if not sync.enabled:
        return
    sync.bind_loop(asyncio.get_running_loop())
    interval = sync.interval_seconds
    last_touch = time.time()
    keepalive_every = 6 * 3600
    dirty_event = sync._dirty_event
    while True:
        try:
            if dirty_event is not None:
                try:
                    await asyncio.wait_for(dirty_event.wait(), timeout=interval)
                    dirty_event.clear()
                    # Short debounce to batch rapid multi-file updates together
                    await asyncio.sleep(1.5)
                    dirty_event.clear()
                except asyncio.TimeoutError:
                    pass
            else:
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
