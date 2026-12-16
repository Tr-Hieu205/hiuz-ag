from __future__ import annotations

import secrets
from typing import TypedDict

from app.database import Database, utc_now_str

MAX_DISPLAY_NAME_LEN = 32


class IdentityError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class ClaimResult(TypedDict):
    member_id: str
    session_token: str
    display_name: str | None
    reclaimed: bool


class RenameResult(TypedDict):
    member_id: str
    display_name: str | None


def format_member_id(seq: int) -> str:
    if seq < 0:
        raise ValueError("Sequence number must be non-negative")
    return f"{seq:03d}"


def normalize_display_name(raw_name: str | None) -> str | None:
    if raw_name is None:
        return None
    if not isinstance(raw_name, str):
        raise IdentityError(400, "Tên hiển thị không hợp lệ.")
    cleaned = " ".join(raw_name.strip().split())
    if not cleaned:
        return None
    if len(cleaned) > MAX_DISPLAY_NAME_LEN:
        raise IdentityError(
            400,
            f"Tên hiển thị tối đa {MAX_DISPLAY_NAME_LEN} ký tự.",
        )
    return cleaned


def claim_identity(
    db: Database,
    member_id: str | None = None,
    session_token: str | None = None,
) -> ClaimResult:
    cleaned_id = member_id.strip() if isinstance(member_id, str) else ""
    cleaned_token = session_token.strip() if isinstance(session_token, str) else ""

    with db.transaction(immediate=True) as conn:
        if cleaned_id and cleaned_token:
            existing = conn.execute(
                "SELECT member_id, session_token, display_name FROM members WHERE member_id = ?",
                (cleaned_id,),
            ).fetchone()
            if existing is not None and secrets.compare_digest(
                existing["session_token"], cleaned_token
            ):
                now = utc_now_str()
                conn.execute(
                    "UPDATE members SET last_seen_at = ? WHERE member_id = ?",
                    (now, cleaned_id),
                )
                return {
                    "member_id": existing["member_id"],
                    "session_token": existing["session_token"],
                    "display_name": existing["display_name"],
                    "reclaimed": True,
                }

        conn.execute(
            "INSERT OR IGNORE INTO counters (name, value) VALUES ('member_seq', 0)"
        )
        conn.execute(
            "UPDATE counters SET value = value + 1 WHERE name = 'member_seq'"
        )
        seq_row = conn.execute(
            "SELECT value FROM counters WHERE name = 'member_seq'"
        ).fetchone()
        seq = int(seq_row["value"])

        new_member_id = format_member_id(seq)
        new_token = secrets.token_hex(16)
        now = utc_now_str()
        conn.execute(
            """
            INSERT INTO members (member_id, session_token, display_name, created_at, last_seen_at)
            VALUES (?, ?, NULL, ?, ?)
            """,
            (new_member_id, new_token, now, now),
        )
        return {
            "member_id": new_member_id,
            "session_token": new_token,
            "display_name": None,
            "reclaimed": False,
        }


def update_member_display_name(
    db: Database,
    member_id: str,
    session_token: str,
    display_name: str | None,
) -> RenameResult:
    cleaned_id = member_id.strip() if isinstance(member_id, str) else ""
    cleaned_token = session_token.strip() if isinstance(session_token, str) else ""
    if not cleaned_id or not cleaned_token:
        raise IdentityError(401, "Thiếu thông tin xác thực thành viên.")

    normalized_name = normalize_display_name(display_name)
    now = utc_now_str()

    with db.transaction(immediate=True) as conn:
        existing = conn.execute(
            "SELECT member_id, session_token FROM members WHERE member_id = ?",
            (cleaned_id,),
        ).fetchone()
        if existing is None or not secrets.compare_digest(
            existing["session_token"], cleaned_token
        ):
            raise IdentityError(403, "Phiên thành viên không hợp lệ.")

        conn.execute(
            "UPDATE members SET display_name = ?, last_seen_at = ? WHERE member_id = ?",
            (normalized_name, now, cleaned_id),
        )

    return {
        "member_id": cleaned_id,
        "display_name": normalized_name,
    }


def get_member_display_name(db: Database, member_id: str) -> str | None:
    if not member_id:
        return None
    with db.read() as conn:
        row = conn.execute(
            "SELECT display_name FROM members WHERE member_id = ?",
            (member_id,),
        ).fetchone()
    if row is None:
        return None
    return row["display_name"]


def get_member_names_map(
    db: Database,
    member_ids: list[str] | set[str] | tuple[str, ...],
) -> dict[str, str]:
    clean_ids = sorted({m.strip() for m in member_ids if isinstance(m, str) and m.strip()})
    if not clean_ids:
        return {}
    placeholders = ",".join("?" for _ in clean_ids)
    with db.read() as conn:
        rows = conn.execute(
            f"""
            SELECT member_id, display_name
            FROM members
            WHERE member_id IN ({placeholders})
              AND display_name IS NOT NULL
              AND TRIM(display_name) != ''
            """,
            clean_ids,
        ).fetchall()
    return {str(r["member_id"]): str(r["display_name"]) for r in rows}


def verify_member_token(db: Database, member_id: str, session_token: str) -> bool:
    if not member_id or not session_token:
        return False
    with db.read() as conn:
        row = conn.execute(
            "SELECT session_token FROM members WHERE member_id = ?",
            (member_id,),
        ).fetchone()
    if row is None:
        return False
    return secrets.compare_digest(row["session_token"], session_token)


def member_exists(db: Database, member_id: str) -> bool:
    if not member_id:
        return False
    with db.read() as conn:
        row = conn.execute(
            "SELECT 1 FROM members WHERE member_id = ?",
            (member_id,),
        ).fetchone()
    return row is not None
