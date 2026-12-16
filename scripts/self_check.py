from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT_DIR = Path(__file__).resolve().parent.parent


def _run_step(label: str, cmd: list[str]) -> bool:
    print(f"\n==> [{label}] {' '.join(cmd)}", flush=True)
    started = time.perf_counter()
    proc = subprocess.run(cmd, cwd=str(ROOT_DIR))
    elapsed = time.perf_counter() - started
    status = "PASS" if proc.returncode == 0 else f"FAIL (exit {proc.returncode})"
    print(f"<== [{label}] {status} ({elapsed:.2f}s)", flush=True)
    return proc.returncode == 0


def _probe_live_health(live_url: str) -> bool:
    url = f"{live_url.rstrip('/')}/api/health"
    print(f"\n==> [LIVE HEALTH] GET {url}", flush=True)
    try:
        resp = httpx.get(url, timeout=5.0)
        body = resp.json()
        print(json.dumps(body, ensure_ascii=False, indent=2), flush=True)
        ok = resp.status_code == 200 and bool(body.get("ok"))
        print(f"<== [LIVE HEALTH] {'PASS' if ok else 'FAIL'} (HTTP {resp.status_code})", flush=True)
        return ok
    except Exception as exc:
        print(f"<== [LIVE HEALTH] FAIL ({exc})", flush=True)
        return False


def main() -> int:
    parser = argparse.ArgumentParser(
        description="CodeShare automated self-check runner (compile + API/WS/Playwright E2E + optional live /api/health)."
    )
    parser.add_argument(
        "--live-url",
        default="",
        help="Optional running server URL to probe /api/health (e.g. http://localhost:8000).",
    )
    args = parser.parse_args()

    ok = True
    ok &= _run_step(
        "SYNTAX CHECK",
        [sys.executable, "-m", "compileall", "-q", "app", "run.py", "scripts"],
    )
    if ok:
        ok &= _run_step(
            "PYTEST (API + WS + PLAYWRIGHT E2E)",
            [sys.executable, "-m", "pytest", "-v", "tests"],
        )
    if ok and args.live_url:
        ok &= _probe_live_health(args.live_url)

    print("\n" + ("SELF-CHECK RESULT: ALL PASSED" if ok else "SELF-CHECK RESULT: FAILED"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
