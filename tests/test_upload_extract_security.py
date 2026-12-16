from __future__ import annotations

import io
import json
import sqlite3
import struct
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.database import utc_offset_str
from app.main import create_app
from app.services.storage_service import StorageError, format_size, sanitize_rel_path
from tests.conftest import build_zip_bytes, claim_member, make_settings


def test_loose_py_upload_preview_download_and_system_message(client: TestClient) -> None:
    m1 = claim_member(client)
    code_bytes = ("def greet(name: str) -> str:\n" "    return f'Xin chào {name}'\n").encode("utf-8")

    resp = client.post(
        "/api/items/upload",
        data={"uploader_id": m1["member_id"], "upload_mode": "file", "smart_filter": "true"},
        files=[("files", ("hello.py", code_bytes, "text/x-python"))],
    )
    assert resp.status_code == 201, resp.text
    item = resp.json()["items"][0]
    assert item["name"] == "hello.py"
    assert item["item_type"] == "file"
    assert item["uploader_id"] == "001"
    assert item["size_bytes"] == len(code_bytes)
    assert item["size_display"] == format_size(len(code_bytes))

    preview = client.get(f"/api/items/{item['id']}/preview")
    assert preview.status_code == 200
    pdata = preview.json()
    assert pdata["language"] == "python"
    assert pdata["is_binary"] is False
    assert pdata["content"] == code_bytes.decode("utf-8")

    dl = client.get(f"/api/items/{item['id']}/download")
    assert dl.status_code == 200
    assert dl.content == code_bytes

    history = client.get("/api/chat/history").json()["messages"]
    assert len(history) == 1
    sys_msg = history[0]
    assert sys_msg["sender_id"] == "SYSTEM"
    assert sys_msg["msg_type"] == "system"
    assert "001" in sys_msg["content"]
    assert "hello.py" in sys_msg["content"]
    assert item["size_display"] in sys_msg["content"]


def test_zip_extract_smart_filter_preview_and_utf8_download(client: TestClient) -> None:
    m1 = claim_member(client)

    archive_entries: dict[str, bytes | str] = {
        "src/Main.java": "public class Main { public static void main(String[] a) {} }\n",
        "src/app.py": "def run():\n    return 42\n",
        "src/index.js": "export const x = 1;\n",
        "db/schema.sql": "SELECT id, name FROM items;\n",
        "src/build_helper.py": "HELPER = True\n",
        "src/Hướng_dẫn.py": "# Tiếng Việt UTF-8\nprint('Chào')\n",
        "node_modules/pkg/index.js": "module.exports = {};",
        ".git/HEAD": "ref: refs/heads/main\n",
        "target/classes/Main.class": b"\xca\xfe\xba\xbe",
        "build/out.txt": "built",
        "dist/bundle.js": "bundle",
        "__pycache__/app.cpython-312.pyc": b"\x00\x01\x02",
        ".venv/pyvenv.cfg": "home = /usr/bin\n",
    }
    zip_bytes = build_zip_bytes(archive_entries)

    # Smart filter ON (default)
    resp_filtered = client.post(
        "/api/items/upload",
        data={"uploader_id": m1["member_id"], "upload_mode": "archive", "smart_filter": "true"},
        files=[("files", ("Đồ_án_Java.zip", zip_bytes, "application/zip"))],
    )
    assert resp_filtered.status_code == 201, resp_filtered.text
    item_filtered = resp_filtered.json()["items"][0]
    assert item_filtered["item_type"] == "zip_project"
    assert item_filtered["name"] == "Đồ_án_Java.zip"
    assert item_filtered["file_count"] == 6
    assert item_filtered["filtered_count"] == 7
    assert item_filtered["smart_filter_used"] is True

    tree_resp = client.get(f"/api/items/{item_filtered['id']}/tree")
    assert tree_resp.status_code == 200
    tree = tree_resp.json()["tree"]
    # Dirs sorted alphabetically: db, src
    assert [n["name"] for n in tree] == ["db", "src"]
    src_children = [n["name"] for n in tree[1]["children"]]
    assert "build_helper.py" in src_children
    assert "Hướng_dẫn.py" in src_children
    assert "node_modules" not in [n["name"] for n in tree]

    # Preview language detection for .java, .py, .js, .sql
    for rel_path, expected_lang in [
        ("src/Main.java", "java"),
        ("src/app.py", "python"),
        ("src/index.js", "javascript"),
        ("db/schema.sql", "sql"),
        ("src/build_helper.py", "python"),
    ]:
        p = client.get(f"/api/items/{item_filtered['id']}/preview", params={"path": rel_path})
        assert p.status_code == 200, p.text
        pdata = p.json()
        assert pdata["language"] == expected_lang
        assert pdata["content"] == archive_entries[rel_path]

    # Download packed zip (UTF-8 Vietnamese filenames & RFC 5987 Content-Disposition)
    dl_zip = client.get(f"/api/items/{item_filtered['id']}/download")
    assert dl_zip.status_code == 200
    cd = dl_zip.headers.get("content-disposition", "")
    assert "filename*=" in cd
    assert "UTF-8''" in cd
    with zipfile.ZipFile(io.BytesIO(dl_zip.content), "r") as zf:
        names = set(zf.namelist())
        assert names == {
            "src/Main.java",
            "src/app.py",
            "src/index.js",
            "db/schema.sql",
            "src/build_helper.py",
            "src/Hướng_dẫn.py",
        }
        assert zf.read("src/Hướng_dẫn.py").decode("utf-8") == archive_entries["src/Hướng_dẫn.py"]

    # Smart filter OFF keeps all ignored directories
    resp_unfiltered = client.post(
        "/api/items/upload",
        data={"uploader_id": m1["member_id"], "upload_mode": "archive", "smart_filter": "false"},
        files=[("files", ("full_project.zip", zip_bytes, "application/zip"))],
    )
    assert resp_unfiltered.status_code == 201, resp_unfiltered.text
    item_unfiltered = resp_unfiltered.json()["items"][0]
    assert item_unfiltered["file_count"] == len(archive_entries)
    assert item_unfiltered["filtered_count"] == 0
    assert item_unfiltered["smart_filter_used"] is False


@pytest.mark.parametrize(
    "bad_arcname",
    [
        "../../evil.txt",
        r"\evil.txt",
        "C:evil.txt",
        "src/../../escape.txt",
        "CON.txt",
        "src/nul.py",
    ],
)
def test_zip_security_rejects_traversal_and_reserved_names(
    tmp_path: Path,
    bad_arcname: str,
) -> None:
    settings = make_settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        m1 = claim_member(client)
        bad_zip = build_zip_bytes({bad_arcname: "pwned", "ok.py": "x = 1\n"})
        resp = client.post(
            "/api/items/upload",
            data={"uploader_id": m1["member_id"], "upload_mode": "archive", "smart_filter": "true"},
            files=[("files", ("evil.zip", bad_zip, "application/zip"))],
        )
        assert resp.status_code == 400, resp.text
        assert not (tmp_path / "evil.txt").exists()
        assert not (settings.data_dir / "evil.txt").exists()
        assert list(settings.storage_dir.iterdir()) == []


def test_zip_and_folder_reject_case_collisions_and_all_ignored_and_preview_traversal(
    client: TestClient,
) -> None:
    m1 = claim_member(client)

    # Case-colliding zip
    colliding_zip = build_zip_bytes({"src/Main.py": "a = 1", "src/main.py": "a = 2"})
    resp_col_zip = client.post(
        "/api/items/upload",
        data={"uploader_id": m1["member_id"], "upload_mode": "archive"},
        files=[("files", ("collide.zip", colliding_zip, "application/zip"))],
    )
    assert resp_col_zip.status_code == 400

    # Case-colliding folder
    resp_col_folder = client.post(
        "/api/items/upload",
        data={
            "uploader_id": m1["member_id"],
            "upload_mode": "folder",
            "relative_paths": json.dumps(["proj/src/Main.py", "proj/src/main.py"]),
        },
        files=[
            ("files", ("Main.py", b"a = 1", "text/plain")),
            ("files", ("main.py", b"a = 2", "text/plain")),
        ],
    )
    assert resp_col_folder.status_code == 400

    # All-ignored zip -> 400
    all_ignored_zip = build_zip_bytes({"node_modules/a.js": "1", ".git/config": "2"})
    resp_ignored_zip = client.post(
        "/api/items/upload",
        data={"uploader_id": m1["member_id"], "upload_mode": "archive", "smart_filter": "true"},
        files=[("files", ("ignored.zip", all_ignored_zip, "application/zip"))],
    )
    assert resp_ignored_zip.status_code == 400

    # All-ignored folder -> 400
    resp_ignored_folder = client.post(
        "/api/items/upload",
        data={
            "uploader_id": m1["member_id"],
            "upload_mode": "folder",
            "smart_filter": "true",
            "relative_paths": json.dumps(["proj/node_modules/a.js", "proj/__pycache__/x.pyc"]),
        },
        files=[
            ("files", ("a.js", b"1", "text/plain")),
            ("files", ("x.pyc", b"2", "application/octet-stream")),
        ],
    )
    assert resp_ignored_folder.status_code == 400

    # Path traversal on preview and download
    good_resp = client.post(
        "/api/items/upload",
        data={"uploader_id": m1["member_id"], "upload_mode": "file"},
        files=[("files", ("safe.py", b"x = 1", "text/x-python"))],
    )
    assert good_resp.status_code == 201
    good_id = good_resp.json()["items"][0]["id"]

    for bad_path in ["../../codeshare.db", r"\evil", "C:evil", "CON.txt"]:
        p = client.get(f"/api/items/{good_id}/preview", params={"path": bad_path})
        assert p.status_code == 400
        d = client.get(f"/api/items/{good_id}/download", params={"path": bad_path})
        assert d.status_code == 400


@pytest.mark.parametrize("ext,magic", [(".rar", b"Rar!\x1a\x07\x01\x00rawdata"), (".7z", b"7z\xbc\xaf\x27\x1crawdata")])
def test_rar_and_7z_raw_archives_preserved_byte_for_byte(
    client: TestClient,
    ext: str,
    magic: bytes,
) -> None:
    m1 = claim_member(client)
    filename = f"backup{ext}"
    resp = client.post(
        "/api/items/upload",
        data={"uploader_id": m1["member_id"], "upload_mode": "archive"},
        files=[("files", (filename, magic, "application/octet-stream"))],
    )
    assert resp.status_code == 201, resp.text
    item = resp.json()["items"][0]
    assert item["item_type"] == "raw_archive"
    assert item["original_ext"] == ext
    assert item["size_bytes"] == len(magic)

    preview = client.get(f"/api/items/{item['id']}/preview")
    assert preview.status_code == 200
    assert preview.json()["is_binary"] is True

    dl = client.get(f"/api/items/{item['id']}/download")
    assert dl.status_code == 200
    assert dl.content == magic


def test_folder_upload_nested_and_over_1000_files_multipart(client: TestClient) -> None:
    m1 = claim_member(client)

    # 1050 tiny files to verify Starlette max_files limit is raised above default 1000
    total_files = 1050
    rel_paths: list[str] = []
    files_payload: list[tuple[str, tuple[str, bytes, str]]] = []
    expected_bytes = 0
    for i in range(total_files):
        rel = f"mega_proj/pkg_{i // 100}/mod_{i}.py"
        content = f"VAL = {i}\n".encode("utf-8")
        rel_paths.append(rel)
        files_payload.append(("files", (f"mod_{i}.py", content, "text/x-python")))
        expected_bytes += len(content)

    resp = client.post(
        "/api/items/upload",
        data={
            "uploader_id": m1["member_id"],
            "upload_mode": "folder",
            "project_name": "mega_proj",
            "smart_filter": "true",
            "relative_paths": json.dumps(rel_paths),
        },
        files=files_payload,
    )
    assert resp.status_code == 201, resp.text
    item = resp.json()["items"][0]
    assert item["item_type"] == "folder"
    assert item["name"] == "mega_proj"
    assert item["file_count"] == total_files
    assert item["size_bytes"] == expected_bytes
    assert item["size_display"] == format_size(expected_bytes)

    dl = client.get(f"/api/items/{item['id']}/download", params={"format": "zip"})
    assert dl.status_code == 200
    with zipfile.ZipFile(io.BytesIO(dl.content), "r") as zf:
        names = set(zf.namelist())
        assert len(names) == total_files
        assert "mega_proj/pkg_0/mod_0.py" in names
        assert "mega_proj/pkg_10/mod_1049.py" in names


def test_open_delete_by_other_member_removes_db_and_disk(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        m1 = claim_member(client)
        m2 = claim_member(client)
        assert m1["member_id"] == "001"
        assert m2["member_id"] == "002"

        up = client.post(
            "/api/items/upload",
            data={"uploader_id": "001", "upload_mode": "file"},
            files=[("files", ("owned_by_001.txt", b"hello", "text/plain"))],
        )
        assert up.status_code == 201
        item_id = up.json()["items"][0]["id"]
        item_disk_dir = settings.storage_dir / item_id
        assert item_disk_dir.is_dir()

        del_resp = client.delete(f"/api/items/{item_id}")
        assert del_resp.status_code == 200
        assert del_resp.json() == {"deleted": True, "item_id": item_id}
        assert not item_disk_dir.exists()
        assert client.get(f"/api/items/{item_id}/tree").status_code == 404
        assert client.get("/api/items").json()["items"] == []


def test_auto_cleanup_settings_validation_and_expiration(tmp_path: Path) -> None:
    settings: Settings = make_settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        m1 = claim_member(client)

        default_cfg = client.get("/api/settings/cleanup")
        assert default_cfg.status_code == 200
        assert default_cfg.json()["enabled"] is True
        assert default_cfg.json()["ttl_seconds"] == 86400

        # Negative force_ttl_seconds rejected (422 or 400)
        bad_cleanup = client.post("/api/cleanup/run", params={"force_ttl_seconds": -1})
        assert bad_cleanup.status_code in (400, 422)

        # Toggle & persist enabled=False
        put_off = client.put("/api/settings/cleanup", json={"enabled": False})
        assert put_off.status_code == 200
        assert put_off.json()["enabled"] is False

        # Upload two items: one will be backdated past expiry, one stays fresh
        r_old = client.post(
            "/api/items/upload",
            data={"uploader_id": m1["member_id"], "upload_mode": "file"},
            files=[("files", ("expired.py", b"old = 1", "text/x-python"))],
        )
        r_new = client.post(
            "/api/items/upload",
            data={"uploader_id": m1["member_id"], "upload_mode": "file"},
            files=[("files", ("fresh.py", b"new = 1", "text/x-python"))],
        )
        assert r_old.status_code == 201 and r_new.status_code == 201
        old_id = r_old.json()["items"][0]["id"]
        new_id = r_new.json()["items"][0]["id"]

        # Backdate expires_at in DB using uniform %Y-%m-%dT%H:%M:%SZ
        past_ts = utc_offset_str(-10)
        conn = sqlite3.connect(str(settings.db_path))
        try:
            conn.execute("UPDATE items SET expires_at = ? WHERE id = ?", (past_ts, old_id))
            conn.commit()
        finally:
            conn.close()

        cleanup_res = client.post("/api/cleanup/run")
        assert cleanup_res.status_code == 200
        cdata = cleanup_res.json()
        assert old_id in cdata["deleted_ids"]
        assert new_id not in cdata["deleted_ids"]
        assert not (settings.storage_dir / old_id).exists()
        assert (settings.storage_dir / new_id).is_dir()

        remaining = client.get("/api/items").json()["items"]
        assert [it["id"] for it in remaining] == [new_id]

    # Verify enabled=False persisted across restart
    with TestClient(create_app(settings)) as client_restarted:
        cfg_after = client_restarted.get("/api/settings/cleanup")
        assert cfg_after.status_code == 200
        assert cfg_after.json()["enabled"] is False

    # Also verify short cleanup_ttl_seconds deletes after expiry
    short_dir = tmp_path / "short_ttl"
    short_settings = make_settings(tmp_path, data_dir=short_dir, cleanup_ttl_seconds=1)
    with TestClient(create_app(short_settings)) as short_client:
        sm = claim_member(short_client)
        up = short_client.post(
            "/api/items/upload",
            data={"uploader_id": sm["member_id"], "upload_mode": "file"},
            files=[("files", ("ttl1.py", b"ttl", "text/x-python"))],
        )
        assert up.status_code == 201
        ttl_id = up.json()["items"][0]["id"]
        time.sleep(2.1)
        res = short_client.post("/api/cleanup/run")
        assert res.status_code == 200
        assert ttl_id in res.json()["deleted_ids"]
        assert not (short_settings.storage_dir / ttl_id).exists()


@pytest.mark.parametrize(
    "bad_name",
    ["what?.txt", "<img src=x>.txt", "a|b.txt", "a*b.txt", 'a"b.txt'],
)
def test_windows_forbidden_chars_rejected_in_zip_and_loose_file(
    tmp_path: Path,
    bad_name: str,
) -> None:
    with pytest.raises(StorageError) as exc_info:
        sanitize_rel_path(bad_name)
    assert exc_info.value.status_code == 400

    settings = make_settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        m1 = claim_member(client)

        bad_zip = build_zip_bytes({bad_name: "nope", "ok.py": "x = 1\n"})
        resp_zip = client.post(
            "/api/items/upload",
            data={"uploader_id": m1["member_id"], "upload_mode": "archive", "smart_filter": "true"},
            files=[("files", ("bad_chars.zip", bad_zip, "application/zip"))],
        )
        assert resp_zip.status_code == 400, resp_zip.text
        assert list(settings.storage_dir.iterdir()) == []

        # Multipart filename="a\"b.txt" may be escaped/stripped by multipart parser; check remaining chars via HTTP upload
        if '"' not in bad_name:
            resp_loose = client.post(
                "/api/items/upload",
                data={"uploader_id": m1["member_id"], "upload_mode": "file"},
                files=[("files", (bad_name, b"nope", "text/plain"))],
            )
            assert resp_loose.status_code == 400, resp_loose.text
            assert list(settings.storage_dir.iterdir()) == []


def test_zip_bomb_spoofed_filesize_and_symlink_entry_skipped(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, max_extract_bytes=1024)
    with TestClient(create_app(settings)) as client:
        m1 = claim_member(client)

        # Spoofed ZipInfo.file_size (header claims 10 bytes, stream decompresses to 8192 bytes)
        raw_buf = io.BytesIO()
        with zipfile.ZipFile(raw_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("bomb.txt", b"A" * 8192)
        spoofed_zip = raw_buf.getvalue().replace(struct.pack("<I", 8192), struct.pack("<I", 10))

        bomb_resp = client.post(
            "/api/items/upload",
            data={"uploader_id": m1["member_id"], "upload_mode": "archive"},
            files=[("files", ("spoofed_bomb.zip", spoofed_zip, "application/zip"))],
        )
        assert bomb_resp.status_code == 400, bomb_resp.text
        assert list(settings.storage_dir.iterdir()) == []

        # Symlink entry (0o120777 << 16) is skipped; normal file still extracted safely
        sym_buf = io.BytesIO()
        with zipfile.ZipFile(sym_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            sym_info = zipfile.ZipInfo("secret_link.txt")
            sym_info.create_system = 3
            sym_info.external_attr = 0o120777 << 16
            zf.writestr(sym_info, b"/etc/passwd")
            zf.writestr("real.py", b"OK = True\n")

        sym_resp = client.post(
            "/api/items/upload",
            data={"uploader_id": m1["member_id"], "upload_mode": "archive"},
            files=[("files", ("with_symlink.zip", sym_buf.getvalue(), "application/zip"))],
        )
        assert sym_resp.status_code == 201, sym_resp.text
        item = sym_resp.json()["items"][0]
        assert item["file_count"] == 1
        assert not (settings.storage_dir / item["id"] / "files" / "secret_link.txt").exists()

        preview_sym = client.get(
            f"/api/items/{item['id']}/preview",
            params={"path": "secret_link.txt"},
        )
        assert preview_sym.status_code == 404

        preview_real = client.get(
            f"/api/items/{item['id']}/preview",
            params={"path": "real.py"},
        )
        assert preview_real.status_code == 200
        assert preview_real.json()["content"] == "OK = True\n"
