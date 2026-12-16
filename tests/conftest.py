from __future__ import annotations

import io
import socket
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Iterator

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

CODE_SHARE_ROOT = Path(__file__).resolve().parent.parent
if str(CODE_SHARE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_SHARE_ROOT))

from app.config import Settings
from app.main import create_app


def make_settings(tmp_path: Path, **overrides: object) -> Settings:
    data_dir = Path(overrides.pop("data_dir", tmp_path / "data"))  # type: ignore[arg-type]
    return Settings(
        base_dir=CODE_SHARE_ROOT,
        data_dir=data_dir,
        db_path=data_dir / "codeshare.db",
        storage_dir=data_dir / "storage",
        static_dir=CODE_SHARE_ROOT / "static",
        **overrides,  # type: ignore[arg-type]
    )


def build_zip_bytes(entries: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, content in entries.items():
            data = content.encode("utf-8") if isinstance(content, str) else content
            zf.writestr(arcname, data)
    return buf.getvalue()


def claim_member(
    client: TestClient,
    member_id: str | None = None,
    session_token: str | None = None,
) -> dict[str, object]:
    payload: dict[str, str] = {}
    if member_id is not None:
        payload["member_id"] = member_id
    if session_token is not None:
        payload["session_token"] = session_token
    resp = client.post("/api/identity/claim", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def settings_factory(tmp_path: Path):
    def _factory(**overrides: object) -> Settings:
        return make_settings(tmp_path, **overrides)

    return _factory


@pytest.fixture
def test_settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path)


@pytest.fixture
def client(test_settings: Settings) -> Iterator[TestClient]:
    app = create_app(test_settings)
    with TestClient(app) as tc:
        yield tc


@pytest.fixture
def live_server(tmp_path: Path) -> Iterator[str]:
    settings = make_settings(tmp_path, cleanup_interval_seconds=60)
    app = create_app(settings)
    port = _find_free_port()
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 10.0
    ready = False
    while time.monotonic() < deadline:
        try:
            resp = httpx.get(f"{base_url}/api/settings/cleanup", timeout=1.0)
            if resp.status_code == 200:
                ready = True
                break
        except httpx.HTTPError:
            pass
        time.sleep(0.05)

    if not ready:
        server.should_exit = True
        thread.join(timeout=5.0)
        raise RuntimeError("Live Uvicorn server failed to start within timeout")

    try:
        yield base_url
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
