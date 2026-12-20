from __future__ import annotations

import io
import os
import sqlite3
import zipfile
from pathlib import Path
from urllib.error import HTTPError

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.services.cloud_sync import CloudSnapshotSync
from tests.conftest import claim_member, make_settings


class _FakeResponse(io.BytesIO):
    def __init__(self, data: bytes, status: int = 200) -> None:
        super().__init__(data)
        self.status = status

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def test_cloud_sync_chunked_v2_roundtrip_and_delete_cleanup(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("app.services.cloud_sync.MAX_CHUNK_BYTES", 1024)

    src_data = tmp_path / "src_data"
    src_storage = src_data / "storage"
    src_storage.mkdir(parents=True)
    src_db = src_data / "codeshare.db"

    conn = sqlite3.connect(str(src_db))
    conn.execute("CREATE TABLE demo (id INTEGER PRIMARY KEY, val TEXT)")
    conn.execute("INSERT INTO demo (val) VALUES ('persisted_row')")
    conn.commit()
    conn.close()

    large_payload = os.urandom(5000)
    big_file = src_storage / "item_big" / "files" / "archive.rar"
    big_file.parent.mkdir(parents=True)
    big_file.write_bytes(large_payload)

    small_file = src_storage / "item_small" / "files" / "hello.py"
    small_file.parent.mkdir(parents=True)
    small_file.write_text("print('hiuz-ag')\n", encoding="utf-8")

    stored_objects: dict[str, bytes] = {}

    def fake_urlopen(req, timeout=20):
        method = req.get_method()
        url = req.full_url
        if method == "POST":
            stored_objects[url] = req.data
            return _FakeResponse(b'{"Key":"ok"}', 200)
        if method == "GET":
            if url not in stored_objects:
                raise HTTPError(url, 404, "Not found", {}, None)
            return _FakeResponse(stored_objects[url], 200)
        if method == "DELETE":
            stored_objects.pop(url, None)
            return _FakeResponse(b"{}", 200)
        raise AssertionError(f"Unexpected method {method}")

    monkeypatch.setattr("app.services.cloud_sync.urlopen", fake_urlopen)

    src_settings = Settings(
        base_dir=tmp_path,
        data_dir=src_data,
        db_path=src_db,
        storage_dir=src_storage,
        static_dir=tmp_path,
        supabase_url="https://demo.supabase.co",
        supabase_service_role_key="service-role-secret",
        supabase_bucket="codeshare-backup",
    )
    sync_up = CloudSnapshotSync(src_settings)
    assert sync_up.enabled is True
    assert sync_up.sync_now() is True
    assert sync_up.sync_now() is False  # unchanged skipped
    assert any("part_0004" in u for u in stored_objects)

    dst_data = tmp_path / "dst_data"
    dst_storage = dst_data / "storage"
    dst_db = dst_data / "codeshare.db"
    dst_settings = Settings(
        base_dir=tmp_path,
        data_dir=dst_data,
        db_path=dst_db,
        storage_dir=dst_storage,
        static_dir=tmp_path,
        supabase_url="https://demo.supabase.co",
        supabase_service_role_key="service-role-secret",
        supabase_bucket="codeshare-backup",
    )
    sync_down = CloudSnapshotSync(dst_settings)
    assert sync_down.restore_on_startup() is True

    restored_conn = sqlite3.connect(str(dst_db))
    rows = restored_conn.execute("SELECT val FROM demo").fetchall()
    restored_conn.close()
    assert rows == [("persisted_row",)]
    assert (dst_storage / "item_big" / "files" / "archive.rar").read_bytes() == large_payload
    assert (dst_storage / "item_small" / "files" / "hello.py").read_text(encoding="utf-8") == "print('hiuz-ag')\n"

    # Deleting item_small locally cleans up its cloud objects on next sync
    import shutil
    shutil.rmtree(src_storage / "item_small")
    assert sync_up.sync_now() is True
    assert not any("/dirs/item_small/" in u for u in stored_objects)


def test_cloud_sync_legacy_snapshot_fallback_and_auto_bucket(tmp_path: Path, monkeypatch) -> None:
    src_data = tmp_path / "src_data"
    src_storage = src_data / "storage"
    src_storage.mkdir(parents=True)
    src_db = src_data / "codeshare.db"
    conn = sqlite3.connect(str(src_db))
    conn.execute("CREATE TABLE demo (id INTEGER PRIMARY KEY, val TEXT)")
    conn.execute("INSERT INTO demo (val) VALUES ('from_legacy')")
    conn.commit()
    conn.close()

    legacy_buf = io.BytesIO()
    with zipfile.ZipFile(legacy_buf, "w") as zf:
        zf.write(src_db, arcname="codeshare.db")

    bucket_created = False
    stored: dict[str, bytes] = {
        "https://demo.supabase.co/storage/v1/object/codeshare-backup/codeshare-snapshot.zip": legacy_buf.getvalue()
    }

    def fake_urlopen(req, timeout=20):
        nonlocal bucket_created
        url = req.full_url
        method = req.get_method()
        if url.endswith("/storage/v1/bucket") and method == "POST":
            bucket_created = True
            return _FakeResponse(b'{"name":"codeshare-backup"}', 200)
        if "/storage/v1/object/" in url and method == "POST":
            if not bucket_created:
                raise HTTPError(url, 404, "Bucket not found", {}, None)
            stored[url] = req.data
            return _FakeResponse(b'{"Key":"ok"}', 200)
        if "/storage/v1/object/" in url and method == "GET":
            if url not in stored:
                raise HTTPError(url, 404, "Not found", {}, None)
            return _FakeResponse(stored[url], 200)
        raise AssertionError(f"Unexpected call {method} {url}")

    monkeypatch.setattr("app.services.cloud_sync.urlopen", fake_urlopen)

    dst_data = tmp_path / "dst_data"
    dst_db = dst_data / "codeshare.db"
    dst_settings = Settings(
        base_dir=tmp_path,
        data_dir=dst_data,
        db_path=dst_db,
        storage_dir=dst_data / "storage",
        static_dir=tmp_path,
        supabase_url="https://demo.supabase.co",
        supabase_service_role_key="service-role-secret",
        supabase_bucket="codeshare-backup",
    )
    sync_down = CloudSnapshotSync(dst_settings)
    assert sync_down.restore_on_startup() is True
    rconn = sqlite3.connect(str(dst_db))
    assert rconn.execute("SELECT val FROM demo").fetchall() == [("from_legacy",)]
    rconn.close()

    src_settings = Settings(
        base_dir=tmp_path,
        data_dir=src_data,
        db_path=src_db,
        storage_dir=src_storage,
        static_dir=tmp_path,
        supabase_url="https://demo.supabase.co",
        supabase_service_role_key="service-role-secret",
        supabase_bucket="codeshare-backup",
    )
    sync = CloudSnapshotSync(src_settings)
    assert sync.sync_now() is True
    assert bucket_created is True
    assert any(u.endswith("/db/codeshare-db.zip") for u in stored)
    assert any(u.endswith("/cloud-manifest.json") for u in stored)


def test_force_ttl_wipe_blocked_and_public_docs_disabled(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        assert client.get("/docs").status_code == 404
        assert client.get("/openapi.json").status_code == 404

        m1 = claim_member(client)
        up = client.post(
            "/api/items/upload",
            data={"uploader_id": m1["member_id"], "upload_mode": "file"},
            files=[("files", ("important.txt", b"keep-me-safe", "text/plain"))],
        )
        assert up.status_code == 201

        wipe = client.post("/api/cleanup/run", params={"force_ttl_seconds": 0})
        assert wipe.status_code == 403

        items = client.get("/api/items").json()["items"]
        assert len(items) == 1
        assert items[0]["name"] == "important.txt"
