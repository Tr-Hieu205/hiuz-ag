from __future__ import annotations

import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
DEFAULT_WORKSPACE_ID = "public"
DEFAULT_WORKSPACE_NAME = "Thư mục chung"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS counters (
    name TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS members (
    member_id TEXT PRIMARY KEY,
    session_token TEXT NOT NULL,
    display_name TEXT,
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workspaces (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    is_private INTEGER NOT NULL DEFAULT 0,
    password_hash TEXT,
    owner_token_hash TEXT,
    access_version INTEGER NOT NULL DEFAULT 1,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    is_default INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id TEXT NOT NULL DEFAULT 'public',
    sender_id TEXT NOT NULL,
    msg_type TEXT NOT NULL CHECK(msg_type IN ('text', 'snippet', 'system', 'ai')),
    content TEXT NOT NULL,
    language TEXT,
    title TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL DEFAULT 'public',
    name TEXT NOT NULL,
    item_type TEXT NOT NULL CHECK(item_type IN ('file', 'zip_project', 'raw_archive', 'folder')),
    original_ext TEXT,
    uploader_id TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    file_count INTEGER NOT NULL,
    filtered_count INTEGER NOT NULL DEFAULT 0,
    smart_filter_used INTEGER NOT NULL DEFAULT 1,
    storage_relpath TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS item_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    rel_path TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    is_binary INTEGER NOT NULL DEFAULT 0,
    UNIQUE(item_id, rel_path)
);

CREATE INDEX IF NOT EXISTS idx_items_created_at ON items(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_items_expires_at ON items(expires_at);
"""


def utc_now_str() -> str:
    return datetime.now(timezone.utc).strftime(UTC_FORMAT)


def utc_offset_str(offset_seconds: int = 0, base: datetime | None = None) -> str:
    dt = base.astimezone(timezone.utc) if base is not None else datetime.now(timezone.utc)
    return (dt + timedelta(seconds=offset_seconds)).strftime(UTC_FORMAT)


class Database:
    """Thread-safe SQLite helper using WAL mode and explicit transactions."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.lock = threading.RLock()

    def _open_connection(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=5.0,
            check_same_thread=False,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        with self.lock:
            conn = self._open_connection()
            try:
                yield conn
            finally:
                conn.close()

    @contextmanager
    def transaction(self, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        with self.lock:
            conn = self._open_connection()
            try:
                conn.execute("BEGIN IMMEDIATE;" if immediate else "BEGIN;")
                yield conn
                conn.execute("COMMIT;")
            except BaseException:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def init_schema(self, auto_cleanup_enabled: bool = True) -> None:
        with self.lock:
            conn = self._open_connection()
            try:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.executescript(SCHEMA_SQL)
                self._migrate_columns(conn)
                conn.execute("BEGIN IMMEDIATE;")
                conn.execute(
                    "INSERT OR IGNORE INTO counters (name, value) VALUES ('member_seq', 0);"
                )
                conn.execute(
                    "INSERT OR IGNORE INTO app_settings (key, value) VALUES ('auto_cleanup_enabled', ?);",
                    ("1" if auto_cleanup_enabled else "0",),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO app_settings (key, value) VALUES ('workspace_hmac_secret', ?);",
                    (secrets.token_hex(32),),
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO workspaces (
                        id, name, is_private, password_hash, access_version,
                        created_by, created_at, is_default
                    ) VALUES (?, ?, 0, NULL, 1, 'SYSTEM', ?, 1);
                    """,
                    (DEFAULT_WORKSPACE_ID, DEFAULT_WORKSPACE_NAME, utc_now_str()),
                )
                conn.execute("COMMIT;")
            except BaseException:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    @staticmethod
    def _migrate_columns(conn: sqlite3.Connection) -> None:
        member_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(members);").fetchall()
        }
        if "display_name" not in member_cols:
            conn.execute("ALTER TABLE members ADD COLUMN display_name TEXT;")

        ws_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(workspaces);").fetchall()
        }
        if "owner_token_hash" not in ws_cols:
            conn.execute("ALTER TABLE workspaces ADD COLUMN owner_token_hash TEXT;")

        for table in ("items", "chat_messages"):
            cols = {
                row["name"]
                for row in conn.execute(f"PRAGMA table_info({table});").fetchall()
            }
            if "workspace_id" not in cols:
                conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN workspace_id TEXT NOT NULL DEFAULT '{DEFAULT_WORKSPACE_ID}';"
                )

        # Upgrade chat_messages CHECK constraint if created before 'ai' msg_type existed
        cm_sql_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'chat_messages';"
        ).fetchone()
        cm_sql = str(cm_sql_row["sql"]) if cm_sql_row and cm_sql_row["sql"] else ""
        if "'ai'" not in cm_sql:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                CREATE TABLE chat_messages_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    workspace_id TEXT NOT NULL DEFAULT 'public',
                    sender_id TEXT NOT NULL,
                    msg_type TEXT NOT NULL CHECK(msg_type IN ('text', 'snippet', 'system', 'ai')),
                    content TEXT NOT NULL,
                    language TEXT,
                    title TEXT,
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                INSERT INTO chat_messages_new (id, workspace_id, sender_id, msg_type, content, language, title, created_at)
                SELECT id, workspace_id, sender_id, msg_type, content, language, title, created_at
                FROM chat_messages;
                """
            )
            conn.execute("DROP TABLE chat_messages;")
            conn.execute("ALTER TABLE chat_messages_new RENAME TO chat_messages;")
            conn.execute("COMMIT;")

        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_items_workspace_created ON items(workspace_id, created_at DESC);"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_chat_workspace_id ON chat_messages(workspace_id, id DESC);"
        )


def get_cleanup_enabled(db: Database) -> bool:
    with db.read() as conn:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = 'auto_cleanup_enabled'"
        ).fetchone()
    if row is None:
        return True
    return row["value"] == "1"


def set_cleanup_enabled(db: Database, enabled: bool) -> bool:
    val = "1" if enabled else "0"
    with db.transaction(immediate=True) as conn:
        conn.execute(
            """
            INSERT INTO app_settings (key, value)
            VALUES ('auto_cleanup_enabled', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (val,),
        )
    return bool(enabled)
