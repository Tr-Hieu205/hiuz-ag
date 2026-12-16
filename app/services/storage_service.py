from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import uuid
import zipfile
import zlib
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from starlette.datastructures import UploadFile

from app.config import Settings
from app.database import DEFAULT_WORKSPACE_ID, Database, utc_now_str, utc_offset_str

CHUNK_SIZE = 65536
SYMLINK_MODE = 0o120000
ALLOWED_ARCHIVE_EXTS = frozenset({".zip", ".rar", ".7z"})

WINDOWS_FORBIDDEN_CHARS: frozenset[str] = frozenset('<>:"|?*')

WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

LANGUAGE_MAP: dict[str, str] = {
    ".java": "java",
    ".py": "python",
    ".cs": "csharp",
    ".js": "javascript",
    ".mjs": "javascript",
    ".ts": "typescript",
    ".jsx": "jsx",
    ".tsx": "tsx",
    ".html": "html",
    ".htm": "html",
    ".css": "css",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".c": "c",
    ".h": "c",
    ".sql": "sql",
    ".json": "json",
    ".xml": "xml",
    ".md": "markdown",
    ".sh": "bash",
    ".bash": "bash",
    ".yaml": "yaml",
    ".yml": "yaml",
}


class StorageError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def format_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024**2:
        return f"{size_bytes / 1024:.2f} KB"
    if size_bytes < 1024**3:
        return f"{size_bytes / (1024**2):.2f} MB"
    return f"{size_bytes / (1024**3):.2f} GB"


def detect_language(rel_path: str) -> str:
    ext = Path(rel_path).suffix.lower()
    return LANGUAGE_MAP.get(ext, "plaintext")


def is_ignored_path(rel_posix_path: str, ignore_dirs: frozenset[str]) -> bool:
    normalized = rel_posix_path.replace("\\", "/")
    is_dir = normalized.endswith("/")
    parts = [p for p in normalized.split("/") if p]
    if not parts:
        return False
    check_segments = parts if is_dir else parts[:-1]
    return any(seg in ignore_dirs for seg in check_segments)


def sanitize_rel_path(raw_path: str) -> str:
    if not isinstance(raw_path, str):
        raise StorageError(400, "Invalid or unsafe file path")

    normalized = raw_path.replace("\\", "/")
    if not normalized or "\x00" in normalized:
        raise StorageError(400, "Invalid or unsafe file path")
    if normalized.startswith("/") or normalized.endswith("/"):
        raise StorageError(400, "Invalid or unsafe file path")
    if any(ord(ch) < 32 or ch in WINDOWS_FORBIDDEN_CHARS for ch in normalized):
        raise StorageError(400, "Invalid or unsafe file path")

    segments = normalized.split("/")
    for seg in segments:
        if seg in ("", ".", ".."):
            raise StorageError(400, "Invalid or unsafe file path")
        if seg[-1] in (" ", "."):
            raise StorageError(400, "Invalid or unsafe file path")
        stem = seg.split(".", 1)[0].upper()
        if stem in WINDOWS_RESERVED_NAMES:
            raise StorageError(400, "Invalid or unsafe file path")

    return "/".join(segments)


def _sanitize_project_name(raw_name: str | None, fallback: str) -> str:
    if not raw_name or not raw_name.strip():
        return fallback
    cleaned = raw_name.strip().replace("\\", "/").strip("/")
    if not cleaned or "\x00" in cleaned:
        return fallback
    if any(ord(ch) < 32 or ch in WINDOWS_FORBIDDEN_CHARS for ch in cleaned):
        return fallback
    parts = [p for p in cleaned.split("/") if p not in ("", ".", "..")]
    if not parts:
        return fallback
    candidate = parts[-1].rstrip(" .")
    if not candidate:
        return fallback
    if candidate.split(".", 1)[0].upper() in WINDOWS_RESERVED_NAMES:
        return fallback
    return candidate


def resolve_under_root(files_root: Path, rel_path: str) -> Path:
    safe_rel = sanitize_rel_path(rel_path)
    root_resolved = files_root.resolve()
    current = root_resolved
    for seg in safe_rel.split("/"):
        current = current / seg
        if current.is_symlink():
            raise StorageError(400, "Invalid or unsafe file path")
    resolved_target = current.resolve()
    if not resolved_target.is_relative_to(root_resolved):
        raise StorageError(400, "Invalid or unsafe file path")
    return resolved_target


class _CollisionGuard:
    def __init__(self) -> None:
        self._seen_lower: set[str] = set()
        self._dir_prefixes_lower: set[str] = set()
        self._file_paths_lower: set[str] = set()

    def register(self, safe_rel: str) -> None:
        lower = safe_rel.lower()
        if lower in self._seen_lower or lower in self._dir_prefixes_lower:
            raise StorageError(400, f"Path collision detected: {safe_rel}")

        parts = lower.split("/")
        for idx in range(1, len(parts)):
            prefix = "/".join(parts[:idx])
            if prefix in self._file_paths_lower:
                raise StorageError(400, f"Path collision detected: {safe_rel}")
            self._dir_prefixes_lower.add(prefix)

        self._seen_lower.add(lower)
        self._file_paths_lower.add(lower)


def _decode_text_check(raw_bytes: bytes, truncated: bool = False) -> tuple[bool, str]:
    if b"\x00" in raw_bytes[:8192]:
        return True, ""
    try:
        return False, raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        if truncated and exc.start >= max(0, len(raw_bytes) - 4):
            try:
                return False, raw_bytes[: exc.start].decode("utf-8")
            except UnicodeDecodeError:
                return True, ""
        return True, ""


def _build_content_disposition(filename: str) -> str:
    clean = filename.replace("\r", "").replace("\n", "").replace('"', "_")
    ascii_chars: list[str] = []
    for ch in clean:
        if 32 <= ord(ch) < 127 and ch not in {'"', "\\", ";"}:
            ascii_chars.append(ch)
        else:
            ascii_chars.append("_")
    ascii_fallback = "".join(ascii_chars).strip() or "download"
    encoded_utf8 = quote(clean, safe="")
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded_utf8}'


def _row_to_item_summary(row: Any) -> dict[str, Any]:
    size_bytes = int(row["size_bytes"])
    keys = row.keys() if hasattr(row, "keys") else ()
    workspace_id = row["workspace_id"] if "workspace_id" in keys else DEFAULT_WORKSPACE_ID
    return {
        "id": row["id"],
        "workspace_id": workspace_id,
        "name": row["name"],
        "item_type": row["item_type"],
        "original_ext": row["original_ext"] or "",
        "uploader_id": row["uploader_id"],
        "size_bytes": size_bytes,
        "size_display": format_size(size_bytes),
        "file_count": int(row["file_count"]),
        "filtered_count": int(row["filtered_count"]),
        "smart_filter_used": bool(row["smart_filter_used"]),
        "created_at": row["created_at"],
        "expires_at": row["expires_at"],
    }


def _row_to_chat_message(row: Any) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "sender_id": row["sender_id"],
        "msg_type": row["msg_type"],
        "content": row["content"],
        "language": row["language"],
        "title": row["title"],
        "created_at": row["created_at"],
    }


def _make_system_upload_text(uploader_id: str, item_summary: dict[str, Any]) -> str:
    item_type = item_summary["item_type"]
    name = item_summary["name"]
    size_display = item_summary["size_display"]
    if item_type in ("zip_project", "folder"):
        label = f"dự án {name}"
    else:
        label = name
    return f"Hệ thống: {uploader_id} đã tải lên {label} ({size_display}) vào thư mục này"


def _extract_zip_sync(
    zip_path: Path,
    files_root: Path,
    settings: Settings,
    smart_filter: bool,
) -> tuple[list[tuple[str, int, int]], int, int]:
    """Extract .zip safely in 64KB chunks; return (file_records, total_bytes, filtered_count)."""
    guard = _CollisionGuard()
    records: list[tuple[str, int, int]] = []
    total_extracted_bytes = 0
    extracted_file_count = 0
    filtered_count = 0

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                if ((info.external_attr >> 16) & 0o170000) == SYMLINK_MODE:
                    continue

                safe_rel = sanitize_rel_path(info.filename)

                if smart_filter and is_ignored_path(safe_rel, settings.ignore_dirs):
                    filtered_count += 1
                    continue

                guard.register(safe_rel)
                extracted_file_count += 1
                if extracted_file_count > settings.max_extract_files:
                    raise StorageError(400, "Archive exceeds maximum allowed file count")

                target = resolve_under_root(files_root, safe_rel)
                target.parent.mkdir(parents=True, exist_ok=True)

                file_size = 0
                head = bytearray()
                with zf.open(info, "r") as src, open(target, "wb") as dst:
                    while True:
                        chunk = src.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        total_extracted_bytes += len(chunk)
                        if total_extracted_bytes > settings.max_extract_bytes:
                            raise StorageError(400, "Archive exceeds maximum extracted size")
                        file_size += len(chunk)
                        if len(head) < 8192:
                            need = 8192 - len(head)
                            head.extend(chunk[:need])
                        dst.write(chunk)

                is_bin, _ = _decode_text_check(bytes(head), truncated=file_size > len(head))
                records.append((safe_rel, file_size, 1 if is_bin else 0))
    except StorageError:
        raise
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError) as exc:
        raise StorageError(400, f"Invalid or corrupted ZIP archive: {exc}") from exc

    if extracted_file_count == 0:
        raise StorageError(400, "No non-ignored files remain to upload")

    return records, total_extracted_bytes, filtered_count


async def _stream_upload_file_to_path(
    upload_file: UploadFile,
    dest_path: Path | None,
    running_total: int,
    max_upload_bytes: int,
) -> tuple[int, int, bytes]:
    """Stream UploadFile in 64KB chunks; return (file_bytes, new_running_total, head_8kb)."""
    dest_path_handle = None
    if dest_path is not None:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path_handle = open(dest_path, "wb")

    file_size = 0
    head = bytearray()
    try:
        while True:
            chunk = await upload_file.read(CHUNK_SIZE)
            if not chunk:
                break
            running_total += len(chunk)
            if running_total > max_upload_bytes:
                raise StorageError(413, "Upload exceeds maximum allowed size")
            file_size += len(chunk)
            if len(head) < 8192:
                need = 8192 - len(head)
                head.extend(chunk[:need])
            if dest_path_handle is not None:
                dest_path_handle.write(chunk)
    finally:
        if dest_path_handle is not None:
            dest_path_handle.close()

    return file_size, running_total, bytes(head)


def _persist_items_and_messages_sync(
    db: Database,
    item_rows: list[tuple[Any, ...]],
    file_rows_by_item: dict[str, list[tuple[str, int, int]]],
    uploader_id: str,
    item_summaries: list[dict[str, Any]],
    now_str: str,
    workspace_id: str = DEFAULT_WORKSPACE_ID,
) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    with db.transaction(immediate=True) as conn:
        for row in item_rows:
            conn.execute(
                """
                INSERT INTO items (
                    id, workspace_id, name, item_type, original_ext, uploader_id,
                    size_bytes, file_count, filtered_count, smart_filter_used,
                    storage_relpath, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (row[0], workspace_id, *row[1:]),
            )
            item_id = row[0]
            f_rows = file_rows_by_item.get(item_id, [])
            if f_rows:
                conn.executemany(
                    """
                    INSERT INTO item_files (item_id, rel_path, size_bytes, is_binary)
                    VALUES (?, ?, ?, ?)
                    """,
                    [(item_id, rel, sz, is_bin) for rel, sz, is_bin in f_rows],
                )

        for summary in item_summaries:
            sys_text = _make_system_upload_text(uploader_id, summary)
            cur = conn.execute(
                """
                INSERT INTO chat_messages (
                    workspace_id, sender_id, msg_type, content, language, title, created_at
                )
                VALUES (?, 'SYSTEM', 'system', ?, NULL, NULL, ?)
                """,
                (workspace_id, sys_text, now_str),
            )
            msg_id = int(cur.lastrowid)
            messages.append(
                {
                    "id": msg_id,
                    "workspace_id": workspace_id,
                    "sender_id": "SYSTEM",
                    "msg_type": "system",
                    "content": sys_text,
                    "language": None,
                    "title": None,
                    "created_at": now_str,
                }
            )
    return messages


async def ingest_upload(
    db: Database,
    settings: Settings,
    *,
    uploader_id: str,
    upload_mode: str,
    files: list[UploadFile],
    smart_filter: bool = True,
    project_name: str | None = None,
    relative_paths_raw: str | None = None,
    workspace_id: str = DEFAULT_WORKSPACE_ID,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if upload_mode not in ("file", "archive", "folder"):
        raise StorageError(400, f"Unsupported upload_mode: {upload_mode}")
    if not files:
        raise StorageError(400, "At least one file is required")

    if upload_mode == "archive" and len(files) != 1:
        raise StorageError(400, "Archive mode requires exactly 1 file")

    rel_paths: list[str] = []
    if upload_mode == "folder":
        if relative_paths_raw is not None and relative_paths_raw.strip() != "":
            try:
                parsed = json.loads(relative_paths_raw)
            except json.JSONDecodeError as exc:
                raise StorageError(400, "Invalid relative_paths JSON") from exc
            if not isinstance(parsed, list) or not all(isinstance(p, str) for p in parsed):
                raise StorageError(400, "relative_paths must be a JSON list of strings")
            if len(parsed) != len(files):
                raise StorageError(400, "relative_paths length must match files length")
            rel_paths = parsed
        else:
            rel_paths = [f.filename or "" for f in files]

    created_dirs: list[Path] = []
    item_rows: list[tuple[Any, ...]] = []
    file_rows_by_item: dict[str, list[tuple[str, int, int]]] = {}
    item_summaries: list[dict[str, Any]] = []

    now_str = utc_now_str()
    expires_str = utc_offset_str(settings.cleanup_ttl_seconds)
    running_upload_bytes = 0

    try:
        if upload_mode == "file":
            for upload_file in files:
                raw_name = upload_file.filename or ""
                safe_rel = sanitize_rel_path(raw_name)
                safe_name = safe_rel.rsplit("/", 1)[-1]
                item_id = uuid.uuid4().hex[:16]
                item_dir = settings.storage_dir / item_id
                files_root = item_dir / "files"
                files_root.mkdir(parents=True, exist_ok=True)
                created_dirs.append(item_dir)

                target = resolve_under_root(files_root, safe_name)
                file_size, running_upload_bytes, head = await _stream_upload_file_to_path(
                    upload_file, target, running_upload_bytes, settings.max_upload_bytes
                )
                is_bin, _ = _decode_text_check(head, truncated=file_size > len(head))
                ext = Path(safe_name).suffix.lower()

                row = (
                    item_id,
                    safe_name,
                    "file",
                    ext,
                    uploader_id,
                    file_size,
                    1,
                    0,
                    1 if smart_filter else 0,
                    item_id,
                    now_str,
                    expires_str,
                )
                item_rows.append(row)
                file_rows_by_item[item_id] = [(safe_name, file_size, 1 if is_bin else 0)]
                item_summaries.append(
                    {
                        "id": item_id,
                        "name": safe_name,
                        "item_type": "file",
                        "original_ext": ext,
                        "uploader_id": uploader_id,
                        "size_bytes": file_size,
                        "size_display": format_size(file_size),
                        "file_count": 1,
                        "filtered_count": 0,
                        "smart_filter_used": bool(smart_filter),
                        "created_at": now_str,
                        "expires_at": expires_str,
                    }
                )

        elif upload_mode == "archive":
            upload_file = files[0]
            safe_rel = sanitize_rel_path(upload_file.filename or "")
            safe_name = safe_rel.rsplit("/", 1)[-1]
            ext = Path(safe_name).suffix.lower()
            if ext not in ALLOWED_ARCHIVE_EXTS:
                raise StorageError(400, "Unsupported archive format. Allowed: .zip, .rar, .7z")

            item_id = uuid.uuid4().hex[:16]
            item_dir = settings.storage_dir / item_id
            files_root = item_dir / "files"
            files_root.mkdir(parents=True, exist_ok=True)
            created_dirs.append(item_dir)

            if ext in (".rar", ".7z"):
                target = resolve_under_root(files_root, safe_name)
                file_size, running_upload_bytes, _ = await _stream_upload_file_to_path(
                    upload_file, target, running_upload_bytes, settings.max_upload_bytes
                )
                item_rows.append(
                    (
                        item_id,
                        safe_name,
                        "raw_archive",
                        ext,
                        uploader_id,
                        file_size,
                        1,
                        0,
                        1 if smart_filter else 0,
                        item_id,
                        now_str,
                        expires_str,
                    )
                )
                file_rows_by_item[item_id] = [(safe_name, file_size, 1)]
                item_summaries.append(
                    {
                        "id": item_id,
                        "name": safe_name,
                        "item_type": "raw_archive",
                        "original_ext": ext,
                        "uploader_id": uploader_id,
                        "size_bytes": file_size,
                        "size_display": format_size(file_size),
                        "file_count": 1,
                        "filtered_count": 0,
                        "smart_filter_used": bool(smart_filter),
                        "created_at": now_str,
                        "expires_at": expires_str,
                    }
                )
            else:
                tmp_zip = item_dir / "_upload.zip"
                try:
                    _, running_upload_bytes, _ = await _stream_upload_file_to_path(
                        upload_file, tmp_zip, running_upload_bytes, settings.max_upload_bytes
                    )
                    records, total_extracted_bytes, filtered_count = await asyncio.to_thread(
                        _extract_zip_sync, tmp_zip, files_root, settings, smart_filter
                    )
                finally:
                    if tmp_zip.exists():
                        try:
                            tmp_zip.unlink()
                        except OSError:
                            pass

                file_count = len(records)
                item_rows.append(
                    (
                        item_id,
                        safe_name,
                        "zip_project",
                        ".zip",
                        uploader_id,
                        total_extracted_bytes,
                        file_count,
                        filtered_count,
                        1 if smart_filter else 0,
                        item_id,
                        now_str,
                        expires_str,
                    )
                )
                file_rows_by_item[item_id] = records
                item_summaries.append(
                    {
                        "id": item_id,
                        "name": safe_name,
                        "item_type": "zip_project",
                        "original_ext": ".zip",
                        "uploader_id": uploader_id,
                        "size_bytes": total_extracted_bytes,
                        "size_display": format_size(total_extracted_bytes),
                        "file_count": file_count,
                        "filtered_count": filtered_count,
                        "smart_filter_used": bool(smart_filter),
                        "created_at": now_str,
                        "expires_at": expires_str,
                    }
                )

        elif upload_mode == "folder":
            item_id = uuid.uuid4().hex[:16]
            item_dir = settings.storage_dir / item_id
            files_root = item_dir / "files"
            files_root.mkdir(parents=True, exist_ok=True)
            created_dirs.append(item_dir)

            guard = _CollisionGuard()
            records: list[tuple[str, int, int]] = []
            stored_bytes = 0
            filtered_count = 0

            for upload_file, raw_rel in zip(files, rel_paths):
                safe_rel = sanitize_rel_path(raw_rel)
                if smart_filter and is_ignored_path(safe_rel, settings.ignore_dirs):
                    filtered_count += 1
                    _, running_upload_bytes, _ = await _stream_upload_file_to_path(
                        upload_file, None, running_upload_bytes, settings.max_upload_bytes
                    )
                    continue

                guard.register(safe_rel)
                if len(records) + 1 > settings.max_extract_files:
                    raise StorageError(400, "Folder upload exceeds maximum allowed file count")

                target = resolve_under_root(files_root, safe_rel)
                file_size, running_upload_bytes, head = await _stream_upload_file_to_path(
                    upload_file, target, running_upload_bytes, settings.max_upload_bytes
                )
                is_bin, _ = _decode_text_check(head, truncated=file_size > len(head))
                stored_bytes += file_size
                records.append((safe_rel, file_size, 1 if is_bin else 0))

            if not records:
                raise StorageError(400, "No non-ignored files remain to upload")

            top_dirs = {rel.split("/", 1)[0] for rel, _, _ in records if "/" in rel}
            inferred_name = next(iter(top_dirs)) if len(top_dirs) == 1 else "folder"
            display_name = _sanitize_project_name(project_name, inferred_name)
            file_count = len(records)

            item_rows.append(
                (
                    item_id,
                    display_name,
                    "folder",
                    "",
                    uploader_id,
                    stored_bytes,
                    file_count,
                    filtered_count,
                    1 if smart_filter else 0,
                    item_id,
                    now_str,
                    expires_str,
                )
            )
            file_rows_by_item[item_id] = records
            item_summaries.append(
                {
                    "id": item_id,
                    "name": display_name,
                    "item_type": "folder",
                    "original_ext": "",
                    "uploader_id": uploader_id,
                    "size_bytes": stored_bytes,
                    "size_display": format_size(stored_bytes),
                    "file_count": file_count,
                    "filtered_count": filtered_count,
                    "smart_filter_used": bool(smart_filter),
                    "created_at": now_str,
                    "expires_at": expires_str,
                }
            )

        for summary in item_summaries:
            summary["workspace_id"] = workspace_id

        messages = await asyncio.to_thread(
            _persist_items_and_messages_sync,
            db,
            item_rows,
            file_rows_by_item,
            uploader_id,
            item_summaries,
            now_str,
            workspace_id,
        )
        return item_summaries, messages
    except Exception:
        for d in created_dirs:
            shutil.rmtree(d, ignore_errors=True)
        raise


def list_items(db: Database, workspace_id: str = DEFAULT_WORKSPACE_ID) -> list[dict[str, Any]]:
    wid = (workspace_id or DEFAULT_WORKSPACE_ID).strip() or DEFAULT_WORKSPACE_ID
    with db.read() as conn:
        rows = conn.execute(
            """
            SELECT id, workspace_id, name, item_type, original_ext, uploader_id,
                   size_bytes, file_count, filtered_count, smart_filter_used,
                   storage_relpath, created_at, expires_at
            FROM items
            WHERE workspace_id = ?
            ORDER BY created_at DESC, rowid DESC
            """,
            (wid,),
        ).fetchall()
    return [_row_to_item_summary(r) for r in rows]


def get_item_workspace_id(db: Database, item_id: str) -> str | None:
    with db.read() as conn:
        row = conn.execute(
            "SELECT workspace_id FROM items WHERE id = ?",
            (item_id,),
        ).fetchone()
    return str(row["workspace_id"]) if row is not None else None


def _build_tree_nodes(file_rows: list[Any]) -> list[dict[str, Any]]:
    root_dirs: dict[str, dict[str, Any]] = {}
    root_files: list[dict[str, Any]] = []

    for row in file_rows:
        rel_path = row["rel_path"]
        size_bytes = int(row["size_bytes"])
        is_binary = bool(row["is_binary"])
        parts = rel_path.split("/")

        if len(parts) == 1:
            root_files.append(
                {
                    "name": parts[0],
                    "path": rel_path,
                    "type": "file",
                    "size_bytes": size_bytes,
                    "size_display": format_size(size_bytes),
                    "language": "binary" if is_binary else detect_language(rel_path),
                    "is_binary": is_binary,
                }
            )
            continue

        curr_dirs = root_dirs
        curr_files: list[dict[str, Any]] | None = None
        prefix_parts: list[str] = []
        for idx, seg in enumerate(parts[:-1]):
            prefix_parts.append(seg)
            dir_path = "/".join(prefix_parts)
            node = curr_dirs.get(seg)
            if node is None:
                node = {
                    "name": seg,
                    "path": dir_path,
                    "type": "dir",
                    "_dirs": {},
                    "_files": [],
                }
                curr_dirs[seg] = node
            curr_dirs = node["_dirs"]
            curr_files = node["_files"]

        assert curr_files is not None
        curr_files.append(
            {
                "name": parts[-1],
                "path": rel_path,
                "type": "file",
                "size_bytes": size_bytes,
                "size_display": format_size(size_bytes),
                "language": "binary" if is_binary else detect_language(rel_path),
                "is_binary": is_binary,
            }
        )

    def _finalize(dirs_map: dict[str, dict[str, Any]], files_list: list[dict[str, Any]]) -> list[dict[str, Any]]:
        sorted_dirs = sorted(
            dirs_map.values(),
            key=lambda d: (d["name"].lower(), d["name"]),
        )
        out: list[dict[str, Any]] = []
        for d in sorted_dirs:
            out.append(
                {
                    "name": d["name"],
                    "path": d["path"],
                    "type": "dir",
                    "children": _finalize(d["_dirs"], d["_files"]),
                }
            )
        sorted_files = sorted(
            files_list,
            key=lambda f: (f["name"].lower(), f["name"]),
        )
        out.extend(sorted_files)
        return out

    return _finalize(root_dirs, root_files)


def get_item_tree(db: Database, item_id: str) -> dict[str, Any]:
    with db.read() as conn:
        item_row = conn.execute(
            """
            SELECT id, name, item_type, original_ext, uploader_id,
                   size_bytes, file_count, filtered_count, smart_filter_used,
                   storage_relpath, created_at, expires_at
            FROM items WHERE id = ?
            """,
            (item_id,),
        ).fetchone()
        if item_row is None:
            raise StorageError(404, "Item not found")

        file_rows = conn.execute(
            "SELECT rel_path, size_bytes, is_binary FROM item_files WHERE item_id = ?",
            (item_id,),
        ).fetchall()

    return {
        "item": _row_to_item_summary(item_row),
        "tree": _build_tree_nodes(file_rows),
    }


def preview_item_file(
    db: Database,
    settings: Settings,
    item_id: str,
    rel_path: str | None = None,
) -> dict[str, Any]:
    with db.read() as conn:
        item_row = conn.execute(
            "SELECT id, item_type, storage_relpath FROM items WHERE id = ?",
            (item_id,),
        ).fetchone()
        if item_row is None:
            raise StorageError(404, "Item not found")

        selected_rel = rel_path
        if not selected_rel:
            if item_row["item_type"] in ("file", "raw_archive"):
                first = conn.execute(
                    "SELECT rel_path FROM item_files WHERE item_id = ? LIMIT 1",
                    (item_id,),
                ).fetchone()
                if first is not None:
                    selected_rel = first["rel_path"]
        if not selected_rel:
            raise StorageError(400, "File path is required for preview")

    files_root = settings.storage_dir / item_row["storage_relpath"] / "files"
    safe_rel = sanitize_rel_path(selected_rel)
    target = resolve_under_root(files_root, safe_rel)
    if not target.exists() or not target.is_file() or target.is_symlink():
        raise StorageError(404, "File not found")

    size_bytes = target.stat().st_size
    if item_row["item_type"] == "raw_archive" or target.suffix.lower() in (".rar", ".7z"):
        return {
            "path": safe_rel,
            "name": target.name,
            "language": "binary",
            "size_bytes": size_bytes,
            "is_binary": True,
            "truncated": False,
            "content": "",
        }

    with open(target, "rb") as fh:
        raw = fh.read(settings.max_preview_bytes + 1)

    truncated = len(raw) > settings.max_preview_bytes
    raw_slice = raw[: settings.max_preview_bytes]
    is_bin, text = _decode_text_check(raw_slice, truncated=truncated)
    if is_bin:
        return {
            "path": safe_rel,
            "name": target.name,
            "language": "binary",
            "size_bytes": size_bytes,
            "is_binary": True,
            "truncated": False,
            "content": "",
        }

    return {
        "path": safe_rel,
        "name": target.name,
        "language": detect_language(safe_rel),
        "size_bytes": size_bytes,
        "is_binary": False,
        "truncated": truncated,
        "content": text,
    }


def _safe_unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _pack_zip_tempfile_sync(files_root: Path, rel_paths: list[str]) -> str:
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
    tmp_path = tmp.name
    tmp.close()
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for rel_path in rel_paths:
                target = resolve_under_root(files_root, rel_path)
                if target.exists() and target.is_file() and not target.is_symlink():
                    zf.write(target, arcname=rel_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return tmp_path


async def prepare_download_response(
    db: Database,
    settings: Settings,
    item_id: str,
    rel_path: str | None = None,
    fmt: str | None = None,
) -> FileResponse:
    def _lookup() -> tuple[Any, list[str]]:
        with db.read() as conn:
            item_row = conn.execute(
                "SELECT id, name, item_type, storage_relpath FROM items WHERE id = ?",
                (item_id,),
            ).fetchone()
            if item_row is None:
                raise StorageError(404, "Item not found")
            file_rows = conn.execute(
                "SELECT rel_path FROM item_files WHERE item_id = ? ORDER BY rel_path ASC",
                (item_id,),
            ).fetchall()
            return item_row, [r["rel_path"] for r in file_rows]

    item_row, all_rel_paths = await asyncio.to_thread(_lookup)
    files_root = settings.storage_dir / item_row["storage_relpath"] / "files"

    if rel_path is not None and rel_path != "":
        safe_rel = sanitize_rel_path(rel_path)
        target = resolve_under_root(files_root, safe_rel)
        if not target.exists() or not target.is_file() or target.is_symlink():
            raise StorageError(404, "File not found")
        return FileResponse(
            path=str(target),
            media_type="application/octet-stream",
            headers={"Content-Disposition": _build_content_disposition(target.name)},
        )

    if item_row["item_type"] in ("file", "raw_archive") and fmt != "zip":
        if not all_rel_paths:
            raise StorageError(404, "File not found")
        target = resolve_under_root(files_root, all_rel_paths[0])
        if not target.exists() or not target.is_file() or target.is_symlink():
            raise StorageError(404, "File not found")
        return FileResponse(
            path=str(target),
            media_type="application/octet-stream",
            headers={"Content-Disposition": _build_content_disposition(target.name)},
        )

    if not all_rel_paths:
        raise StorageError(404, "No files available to download")

    tmp_zip_path = await asyncio.to_thread(_pack_zip_tempfile_sync, files_root, all_rel_paths)
    base_name = item_row["name"]
    archive_name = base_name if base_name.lower().endswith(".zip") else f"{base_name}.zip"
    return FileResponse(
        path=tmp_zip_path,
        media_type="application/zip",
        headers={"Content-Disposition": _build_content_disposition(archive_name)},
        background=BackgroundTask(_safe_unlink, tmp_zip_path),
    )


def delete_item(db: Database, settings: Settings, item_id: str) -> bool:
    storage_relpath: str | None = None
    with db.transaction(immediate=True) as conn:
        row = conn.execute(
            "SELECT storage_relpath FROM items WHERE id = ?",
            (item_id,),
        ).fetchone()
        if row is None:
            return False
        storage_relpath = row["storage_relpath"]
        conn.execute("DELETE FROM items WHERE id = ?", (item_id,))

    if storage_relpath:
        shutil.rmtree(settings.storage_dir / storage_relpath, ignore_errors=True)
    return True


def run_cleanup_grouped(
    db: Database,
    settings: Settings,
    force_ttl_seconds: int | None = None,
) -> dict[str, list[str]]:
    deleted_rows: list[tuple[str, str, str]] = []
    with db.transaction(immediate=True) as conn:
        if force_ttl_seconds is not None:
            cutoff = utc_offset_str(-force_ttl_seconds)
            rows = conn.execute(
                "SELECT id, workspace_id, storage_relpath FROM items WHERE created_at <= ?",
                (cutoff,),
            ).fetchall()
        else:
            now_str = utc_now_str()
            rows = conn.execute(
                "SELECT id, workspace_id, storage_relpath FROM items WHERE expires_at <= ?",
                (now_str,),
            ).fetchall()

        deleted_rows = [(r["id"], r["workspace_id"], r["storage_relpath"]) for r in rows]
        if deleted_rows:
            placeholders = ",".join("?" for _ in deleted_rows)
            conn.execute(
                f"DELETE FROM items WHERE id IN ({placeholders})",
                [item_id for item_id, _, _ in deleted_rows],
            )

    grouped: dict[str, list[str]] = {}
    for item_id, wid, storage_relpath in deleted_rows:
        grouped.setdefault(wid, []).append(item_id)
        try:
            shutil.rmtree(settings.storage_dir / storage_relpath, ignore_errors=True)
        except Exception:
            pass

    return grouped


def run_cleanup(
    db: Database,
    settings: Settings,
    force_ttl_seconds: int | None = None,
) -> list[str]:
    grouped = run_cleanup_grouped(db, settings, force_ttl_seconds)
    return [item_id for ids in grouped.values() for item_id in ids]
