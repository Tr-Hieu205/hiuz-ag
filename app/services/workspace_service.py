from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import shutil
import time
import uuid
from typing import Any

from app.config import Settings
from app.database import DEFAULT_WORKSPACE_ID, Database, utc_now_str

SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
MAX_WORKSPACE_NAME_LEN = 80
MIN_PASSWORD_LEN = 1
MAX_PASSWORD_LEN = 128
DUPLICATE_NAME_DETAIL = "Tên thư mục này đã tồn tại, vui lòng chọn tên khác."


class WorkspaceError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def hash_password(password: str) -> str:
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LEN or len(password) > MAX_PASSWORD_LEN:
        raise WorkspaceError(400, "Mật khẩu phải từ 1 đến 128 ký tự")
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )
    return f"scrypt${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str | None) -> bool:
    if not password or not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 3 or parts[0] != "scrypt":
        return False
    try:
        salt = bytes.fromhex(parts[1])
        expected = bytes.fromhex(parts[2])
    except ValueError:
        return False
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=len(expected),
    )
    return hmac.compare_digest(derived, expected)


def _get_hmac_secret(db: Database) -> bytes:
    with db.read() as conn:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = 'workspace_hmac_secret'"
        ).fetchone()
    if row is not None and row["value"]:
        return str(row["value"]).encode("utf-8")
    new_secret = secrets.token_hex(32)
    with db.transaction(immediate=True) as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO app_settings (key, value)
            VALUES ('workspace_hmac_secret', ?)
            """,
            (new_secret,),
        )
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = 'workspace_hmac_secret'"
        ).fetchone()
    return str(row["value"]).encode("utf-8")


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    pad = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(encoded + pad)


def issue_access_token(db: Database, workspace_id: str, access_version: int) -> str:
    secret = _get_hmac_secret(db)
    payload = json.dumps(
        {
            "wid": workspace_id,
            "v": int(access_version),
            "iat": int(time.time()),
            "jti": secrets.token_hex(8),
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    payload_b64 = _b64url_encode(payload)
    sig = hmac.new(secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{_b64url_encode(sig)}"


def verify_access_token(
    db: Database,
    workspace_id: str,
    access_version: int,
    token: str | None,
) -> bool:
    if not token or "." not in token:
        return False
    parts = token.split(".", 1)
    if len(parts) != 2:
        return False
    payload_b64, sig_b64 = parts
    secret = _get_hmac_secret(db)
    expected_sig = hmac.new(secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
    try:
        given_sig = _b64url_decode(sig_b64)
    except Exception:
        return False
    if not hmac.compare_digest(expected_sig, given_sig):
        return False
    try:
        data = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except Exception:
        return False
    return (
        isinstance(data, dict)
        and data.get("wid") == workspace_id
        and int(data.get("v", -1)) == int(access_version)
    )


def _normalize_workspace_name(name: str) -> str:
    cleaned = " ".join((name or "").strip().split())
    if not cleaned:
        raise WorkspaceError(400, "Tên thư mục không được để trống")
    if len(cleaned) > MAX_WORKSPACE_NAME_LEN:
        raise WorkspaceError(400, f"Tên thư mục tối đa {MAX_WORKSPACE_NAME_LEN} ký tự")
    return cleaned


def _name_key(name: str) -> str:
    return " ".join((name or "").strip().split()).casefold()


def _assert_unique_workspace_name(
    conn: Any,
    candidate_name: str,
    *,
    exclude_id: str | None = None,
) -> None:
    target_key = _name_key(candidate_name)
    rows = conn.execute("SELECT id, name FROM workspaces").fetchall()
    for r in rows:
        if exclude_id is not None and r["id"] == exclude_id:
            continue
        if _name_key(r["name"]) == target_key:
            raise WorkspaceError(409, DUPLICATE_NAME_DETAIL)


def _row_to_public_dict(row: Any, item_count: int = 0) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "is_private": bool(row["is_private"]),
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "is_default": bool(row["is_default"]),
        "item_count": int(item_count),
    }


def list_workspaces(db: Database) -> list[dict[str, Any]]:
    with db.read() as conn:
        rows = conn.execute(
            """
            SELECT
                w.id,
                w.name,
                w.is_private,
                w.created_by,
                w.created_at,
                w.is_default,
                COUNT(i.id) AS item_count
            FROM workspaces w
            LEFT JOIN items i ON i.workspace_id = w.id
            GROUP BY w.id
            ORDER BY w.is_default DESC, w.created_at ASC, w.id ASC
            """
        ).fetchall()
    return [_row_to_public_dict(r, r["item_count"]) for r in rows]


def get_workspace_row(db: Database, workspace_id: str) -> dict[str, Any] | None:
    wid = (workspace_id or DEFAULT_WORKSPACE_ID).strip() or DEFAULT_WORKSPACE_ID
    with db.read() as conn:
        row = conn.execute(
            """
            SELECT id, name, is_private, password_hash, access_version,
                   created_by, created_at, is_default
            FROM workspaces
            WHERE id = ?
            """,
            (wid,),
        ).fetchone()
    return dict(row) if row is not None else None


def get_workspace_public(db: Database, workspace_id: str) -> dict[str, Any]:
    wid = (workspace_id or DEFAULT_WORKSPACE_ID).strip() or DEFAULT_WORKSPACE_ID
    with db.read() as conn:
        row = conn.execute(
            """
            SELECT
                w.id,
                w.name,
                w.is_private,
                w.created_by,
                w.created_at,
                w.is_default,
                COUNT(i.id) AS item_count
            FROM workspaces w
            LEFT JOIN items i ON i.workspace_id = w.id
            WHERE w.id = ?
            GROUP BY w.id
            """,
            (wid,),
        ).fetchone()
    if row is None:
        raise WorkspaceError(404, "Không tìm thấy thư mục")
    return _row_to_public_dict(row, row["item_count"])


def require_workspace_access(
    db: Database,
    workspace_id: str | None,
    access_token: str | None,
) -> dict[str, Any]:
    wid = (workspace_id or DEFAULT_WORKSPACE_ID).strip() or DEFAULT_WORKSPACE_ID
    row = get_workspace_row(db, wid)
    if row is None:
        raise WorkspaceError(404, "Không tìm thấy thư mục")
    if row["is_private"]:
        if not verify_access_token(db, row["id"], row["access_version"], access_token):
            raise WorkspaceError(403, "Thư mục đang khóa — cần nhập đúng mật khẩu để truy cập")
    return row


def create_workspace(
    db: Database,
    name: str,
    is_private: bool,
    password: str | None,
    created_by: str,
) -> dict[str, Any]:
    clean_name = _normalize_workspace_name(name)
    pw_hash: str | None = None
    if is_private:
        if not password or not password.strip():
            raise WorkspaceError(400, "Vui lòng nhập mật khẩu cho thư mục khóa")
        pw_hash = hash_password(password)

    wid = f"ws_{uuid.uuid4().hex[:12]}"
    now_str = utc_now_str()

    with db.transaction(immediate=True) as conn:
        _assert_unique_workspace_name(conn, clean_name)
        conn.execute(
            """
            INSERT INTO workspaces (
                id, name, is_private, password_hash, access_version,
                created_by, created_at, is_default
            ) VALUES (?, ?, ?, ?, 1, ?, ?, 0)
            """,
            (wid, clean_name, 1 if is_private else 0, pw_hash, created_by, now_str),
        )

    workspace = get_workspace_public(db, wid)
    result: dict[str, Any] = {"workspace": workspace}
    if is_private:
        result["unlock_token"] = issue_access_token(db, wid, 1)
    return result


def unlock_workspace(db: Database, workspace_id: str, password: str) -> dict[str, Any]:
    row = get_workspace_row(db, workspace_id)
    if row is None:
        raise WorkspaceError(404, "Không tìm thấy thư mục")
    if not row["is_private"]:
        return {
            "workspace": get_workspace_public(db, row["id"]),
            "unlock_token": None,
        }
    if not verify_password(password, row["password_hash"]):
        raise WorkspaceError(403, "Mật khẩu không đúng")
    return {
        "workspace": get_workspace_public(db, row["id"]),
        "unlock_token": issue_access_token(db, row["id"], row["access_version"]),
    }


def update_workspace(
    db: Database,
    workspace_id: str,
    access_token: str | None,
    *,
    name: str | None = None,
    is_private: bool | None = None,
    new_password: str | None = None,
) -> dict[str, Any]:
    row = require_workspace_access(db, workspace_id, access_token)
    if row["is_default"] or row["id"] == DEFAULT_WORKSPACE_ID:
        raise WorkspaceError(400, "Không thể chỉnh sửa hoặc khóa Thư mục chung mặc định")

    next_name = _normalize_workspace_name(name) if name is not None else row["name"]
    next_private = bool(row["is_private"]) if is_private is None else bool(is_private)
    next_pw_hash = row["password_hash"]
    next_version = int(row["access_version"])
    credentials_changed = False

    if next_private:
        if new_password is not None and new_password != "":
            next_pw_hash = hash_password(new_password)
            next_version += 1
            credentials_changed = True
        elif not row["is_private"] or not next_pw_hash:
            raise WorkspaceError(400, "Vui lòng nhập mật khẩu khi bật chế độ khóa")
    else:
        if row["is_private"]:
            next_pw_hash = None
            next_version += 1

    with db.transaction(immediate=True) as conn:
        _assert_unique_workspace_name(conn, next_name, exclude_id=row["id"])
        conn.execute(
            """
            UPDATE workspaces
            SET name = ?, is_private = ?, password_hash = ?, access_version = ?
            WHERE id = ?
            """,
            (next_name, 1 if next_private else 0, next_pw_hash, next_version, row["id"]),
        )

    workspace = get_workspace_public(db, row["id"])
    new_token = issue_access_token(db, row["id"], next_version) if next_private else None
    return {
        "workspace": workspace,
        "unlock_token": new_token,
        "credentials_changed": credentials_changed or (not row["is_private"] and next_private),
    }


def delete_workspace(
    db: Database,
    settings: Settings,
    workspace_id: str,
    access_token: str | None,
) -> dict[str, Any]:
    row = require_workspace_access(db, workspace_id, access_token)
    if row["is_default"] or row["id"] == DEFAULT_WORKSPACE_ID:
        raise WorkspaceError(400, "Không thể xóa Thư mục chung mặc định")

    with db.transaction(immediate=True) as conn:
        item_rows = conn.execute(
            "SELECT id, storage_relpath FROM items WHERE workspace_id = ?",
            (row["id"],),
        ).fetchall()
        deleted_items = [(r["id"], r["storage_relpath"]) for r in item_rows]
        conn.execute("DELETE FROM items WHERE workspace_id = ?", (row["id"],))
        conn.execute("DELETE FROM chat_messages WHERE workspace_id = ?", (row["id"],))
        conn.execute("DELETE FROM workspaces WHERE id = ?", (row["id"],))

    for _, storage_relpath in deleted_items:
        try:
            shutil.rmtree(settings.storage_dir / storage_relpath, ignore_errors=True)
        except Exception:
            pass

    return {
        "deleted": True,
        "workspace_id": row["id"],
        "deleted_item_ids": [item_id for item_id, _ in deleted_items],
    }
