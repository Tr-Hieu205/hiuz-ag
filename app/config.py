from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

DEFAULT_IGNORE_DIRS: frozenset[str] = frozenset({
    "node_modules",
    ".git",
    "target",
    "build",
    "dist",
    "__pycache__",
    ".venv",
})

DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
DEFAULT_GEMINI_FALLBACK_MODELS: tuple[str, ...] = (
    "gemini-3.1-flash-lite",
    "gemini-3-flash-preview",
    "gemini-flash-lite-latest",
    "gemini-3.5-flash",
)


@dataclass(frozen=True)
class Settings:
    base_dir: Path
    data_dir: Path
    db_path: Path
    storage_dir: Path
    static_dir: Path
    auto_cleanup_enabled: bool = True
    cleanup_ttl_seconds: int = 86400
    cleanup_interval_seconds: int = 300
    max_upload_bytes: int = 512 * 1024 * 1024
    max_extract_bytes: int = 512 * 1024 * 1024
    max_extract_files: int = 5000
    max_preview_bytes: int = 512 * 1024
    ignore_dirs: frozenset[str] = DEFAULT_IGNORE_DIRS
    gemini_api_key: str = ""
    gemini_model: str = DEFAULT_GEMINI_MODEL
    gemini_fallback_models: tuple[str, ...] = DEFAULT_GEMINI_FALLBACK_MODELS
    ai_max_context_bytes: int = 180 * 1024
    ai_max_file_bytes: int = 60 * 1024
    ai_max_files: int = 40
    ai_request_timeout_ms: int = 25000
    supabase_url: str = ""
    supabase_service_role_key: str = ""
    supabase_bucket: str = "codeshare-backup"
    cloud_sync_interval_seconds: int = 30


def _parse_bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _parse_int_env(name: str, default: int, minimum: int = 1) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        val = int(raw.strip())
        return max(minimum, val)
    except ValueError:
        return default


def get_settings(base_dir: Path | None = None) -> Settings:
    resolved_base = base_dir if base_dir is not None else Path(__file__).resolve().parent.parent
    env_file = resolved_base / ".env"
    if env_file.is_file():
        load_dotenv(env_file, override=False)

    data_dir_env = os.getenv("CODESHARE_DATA_DIR")
    data_dir = Path(data_dir_env) if data_dir_env else resolved_base / "data"
    gemini_model = (os.getenv("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL
    return Settings(
        base_dir=resolved_base,
        data_dir=data_dir,
        db_path=data_dir / "codeshare.db",
        storage_dir=data_dir / "storage",
        static_dir=resolved_base / "static",
        auto_cleanup_enabled=_parse_bool_env("CODESHARE_AUTO_CLEANUP", True),
        cleanup_ttl_seconds=_parse_int_env("CODESHARE_CLEANUP_TTL_SECONDS", 86400, minimum=0),
        cleanup_interval_seconds=_parse_int_env("CODESHARE_CLEANUP_INTERVAL_SECONDS", 300, minimum=1),
        gemini_api_key=(os.getenv("GEMINI_API_KEY") or "").strip(),
        gemini_model=gemini_model,
        supabase_url=(os.getenv("SUPABASE_URL") or "").strip(),
        supabase_service_role_key=(os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip(),
        supabase_bucket=(os.getenv("SUPABASE_BUCKET") or "codeshare-backup").strip() or "codeshare-backup",
        cloud_sync_interval_seconds=_parse_int_env("CODESHARE_CLOUD_SYNC_INTERVAL_SECONDS", 30, minimum=15),
    )
