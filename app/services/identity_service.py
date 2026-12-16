from __future__ import annotations

import secrets
from typing import TypedDict

from app.database import Database, utc_now_str


class ClaimResult(TypedDict):
    member_id: str
    session_token: str
    reclaimed: bool


def format_member_id(seq: int) -> str:
    if seq < 0:
        raise ValueError("Sequence number must be non-negative")
    return f"{seq:03d}"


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
                "SELECT member_id, session_token FROM members WHERE member_id = ?",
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
            INSERT INTO members (member_id, session_token, created_at, last_seen_at)
            VALUES (?, ?, ?, ?)
            """,
            (new_member_id, new_token, now, now),
        )
        return {
            "member_id": new_member_id,
            "session_token": new_token,
            "reclaimed": False,
        }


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
