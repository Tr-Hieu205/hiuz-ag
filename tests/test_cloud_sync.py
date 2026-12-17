from __future__ import annotations

import io
import sqlite3
from pathlib import Path

from app.config import Settings
from app.services.cloud_sync import CloudSnapshotSync


class _FakeResponse(io.BytesIO):
    def __init__(self, data: bytes, status: int = 200) -> None:
        super().__init__(data)
        self.status = status

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def test_cloud_sync_snapshot_roundtrip(tmp_path: Path, monkeypatch) -> None:
    src_data = tmp_path / "src_data"
    src_storage = src_data / "storage"
    src_storage.mkdir(parents=True)
    src_db = src_data / "codeshare.db"

    conn = sqlite3.connect(str(src_db))
    conn.execute("CREATE TABLE demo (id INTEGER PRIMARY KEY, val TEXT)")
    conn.execute("INSERT INTO demo (val) VALUES ('persisted_row')")
    conn.commit()
    conn.close()

    nested_file = src_storage / "ws1" / "hello.py"
    nested_file.parent.mkdir(parents=True)
    nested_file.write_text("print('hiuz-ag')\n", encoding="utf-8")

    stored_objects: dict[str, bytes] = {}

    def fake_urlopen(req, timeout=20):
        method = req.get_method()
        url = req.full_url
        if method == "POST":
            stored_objects[url] = req.data
            return _FakeResponse(b'{"Key":"codeshare-backup/codeshare-snapshot.zip"}', 200)
        if method == "GET":
            assert url in stored_objects
            return _FakeResponse(stored_objects[url], 200)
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
    assert sync_up.sync_now() is False  # unchanged digest skipped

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
    assert (dst_storage / "ws1" / "hello.py").read_text(encoding="utf-8") == "print('hiuz-ag')\n"


def test_cloud_sync_auto_creates_missing_bucket(tmp_path: Path, monkeypatch) -> None:
    from urllib.error import HTTPError

    src_data = tmp_path / "src_data"
    src_storage = src_data / "storage"
    src_storage.mkdir(parents=True)
    src_db = src_data / "codeshare.db"
    conn = sqlite3.connect(str(src_db))
    conn.execute("CREATE TABLE demo (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()

    bucket_created = False
    stored: dict[str, bytes] = {}

    def fake_urlopen(req, timeout=20):
        nonlocal bucket_created
        url = req.full_url
        if url.endswith("/storage/v1/bucket") and req.get_method() == "POST":
            bucket_created = True
            return _FakeResponse(b'{"name":"codeshare-backup"}', 200)
        if "/storage/v1/object/" in url and req.get_method() == "POST":
            if not bucket_created:
                raise HTTPError(url, 404, "Bucket not found", {}, None)
            stored[url] = req.data
            return _FakeResponse(b'{"Key":"ok"}', 200)
        raise AssertionError(f"Unexpected call {req.get_method()} {url}")

    monkeypatch.setattr("app.services.cloud_sync.urlopen", fake_urlopen)

    settings = Settings(
        base_dir=tmp_path,
        data_dir=src_data,
        db_path=src_db,
        storage_dir=src_storage,
        static_dir=tmp_path,
        supabase_url="https://demo.supabase.co",
        supabase_service_role_key="service-role-secret",
        supabase_bucket="codeshare-backup",
    )
    sync = CloudSnapshotSync(settings)
    assert sync.sync_now() is True
    assert bucket_created is True
    assert len(stored) == 1
