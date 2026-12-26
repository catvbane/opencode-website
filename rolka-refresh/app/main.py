from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.rolka_orchestrator.catalog import Catalog
from app.rolka_orchestrator.config import Settings, load_settings
from app.rolka_orchestrator.pipeline import bootstrap, run_once

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
APP_DIR = ROOT / "app"

app = FastAPI(title="Rolka Map Refresh", docs_url=None, redoc_url=None)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://recept-app.bhpi.ru",
        "https://recept-app.bhpi.ru",
    ],
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "X-Rolka-Key"],
)

_lock = threading.Lock()
_last_refresh = 0.0
_last_error: str | None = None
_last_result: dict[str, Any] | None = None


def restore_max_session() -> None:
    encoded = os.getenv("MAX_SESSION_JSON_BASE64", "").strip()
    if not encoded:
        return
    state_dir = Path(os.getenv("ROLKA_MAX_STATE_DIR", "/tmp/max-mcp-server/rolka-orchestrator"))
    state_dir.mkdir(parents=True, exist_ok=True)
    raw = base64.b64decode(encoded)
    (state_dir / "session.json").write_bytes(raw)
    os.chmod(state_dir, 0o700)
    os.chmod(state_dir / "session.json", 0o600)


def build_settings() -> Settings:
    restore_max_session()
    settings = load_settings()

    # Render environment overrides project paths; this backend has no local .env.
    settings = Settings(
        root=ROOT,
        data_dir=DATA_DIR,
        web_dir=ROOT / "public",
        chat_id=int(os.getenv("ROLKA_CHAT_ID", "-82501757744558")),
        slug=os.getenv("ROLKA_SLUG", "koster-492fa59a86026af1"),
        public_base_url=os.getenv("ROLKA_PUBLIC_BASE_URL", "http://recept-app.bhpi.ru"),
        beget_host=os.getenv("BEGET_FTP_HOST", ""),
        beget_user=os.getenv("BEGET_FTP_USER", ""),
        beget_password=os.getenv("BEGET_FTP_PASSWORD", ""),
        gigachat_credentials=os.getenv("GIGACHAT_CREDENTIALS", "") or None,
        gigachat_scope=os.getenv("GIGACHAT_SCOPE", "GIGACHAT_API_PERS"),
        gigachat_model=os.getenv("GIGACHAT_MODEL", "GigaChat-2"),
        gigachat_ca_bundle=ROOT / "certs" / "combined_ca_bundle.pem",
        gigachat_verify_ssl=True,
        gigachat_delay=float(os.getenv("ROLKA_GIGACHAT_DELAY", "1.2")),
        poll_interval=float(os.getenv("ROLKA_POLL_INTERVAL", "30")),
        debounce=float(os.getenv("ROLKA_DEBOUNCE", "15")),
        reconnect_delay=5.0,
        startup_lookback_minutes=int(os.getenv("ROLKA_LOOKBACK_MINUTES", "15")),
        batch_max_chars=int(os.getenv("ROLKA_BATCH_MAX_CHARS", "9000")),
        batch_max_messages=int(os.getenv("ROLKA_BATCH_MAX_MESSAGES", "25")),
        min_confidence=float(os.getenv("ROLKA_MIN_CONFIDENCE", "0.4")),
        bootstrap_from=os.getenv("ROLKA_BOOTSTRAP_FROM", "2026-12-17T00:00:00+03:00"),
        max_mcp_script=ROOT / "app" / "run_max_mcp.py",
        max_state_dir=Path(os.getenv("ROLKA_MAX_STATE_DIR", "/tmp/max-mcp-server/rolka-orchestrator")),
        max_profile=os.getenv("MAX_PROFILE", "rolka-orchestrator"),
    )
    settings.public_state_path.parent.mkdir(parents=True, exist_ok=True)
    return settings


def upload_state_ftps(settings: Settings, state_path: Path) -> dict[str, Any]:
    if not all((settings.beget_host, settings.beget_user, settings.beget_password)):
        raise RuntimeError("Beget FTP credentials are not configured")

    env = dict(os.environ)
    env.update(
        {
            "BEGET_FTP_HOST": settings.beget_host,
            "BEGET_FTP_USER": settings.beget_user,
            "BEGET_FTP_PASSWORD": settings.beget_password,
            "ROLKA_SLUG": settings.slug,
        }
    )
    proc = subprocess.run(
        ["node", str(ROOT / "deploy.mjs"), str(state_path)],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-600:]
        raise RuntimeError(f"Beget FTPS upload failed: {detail}")
    for line in reversed(proc.stdout.splitlines()):
        try:
            data = json.loads(line)
            if isinstance(data, dict) and data.get("ok"):
                return data
        except json.JSONDecodeError:
            continue
    raise RuntimeError("Beget FTPS upload returned no result")


def authorize_refresh(x_rolka_key: str | None) -> None:
    expected = os.getenv("ROLKA_REFRESH_KEY", "")
    if not expected:
        raise HTTPException(status_code=503, detail="Refresh key is not configured")
    if not x_rolka_key or not __import__("hmac").compare_digest(x_rolka_key, expected):
        raise HTTPException(status_code=403, detail="Forbidden")


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "ok": True,
        "last_refresh": _last_refresh or None,
        "last_error": _last_error,
        "refresh_configured": bool(os.getenv("ROLKA_REFRESH_KEY", "")),
    }


@app.post("/api/refresh")
def refresh(x_rolka_key: str | None = None) -> JSONResponse:
    global _last_refresh, _last_error, _last_result

    # Public refresh endpoint is protected by a 15-second cooldown and in-process lock.
    # A secret header is not exposed in browser JS or Git; add it later if needed.
    now = time.time()
    if not _lock.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="Refresh already running")
    if now - _last_refresh < 15:
        _lock.release()
        raise HTTPException(status_code=429, detail="Refresh is cooling down")

    try:
        settings = build_settings()
        catalog = Catalog(DATA_DIR)

        if not settings.state_path.exists():
            result = bootstrap(settings, catalog, deploy=False)
        else:
            result = asyncio.run(run_once(settings, catalog, deploy=False))

        public_state_path = settings.public_state_path
        if not public_state_path.exists():
            raise RuntimeError("public state.json was not generated")
        deploy_result = upload_state_ftps(settings, public_state_path)

        _last_refresh = time.time()
        _last_error = None
        _last_result = {**result, **deploy_result}
        return JSONResponse({"ok": True, "result": _last_result})
    except Exception as exc:
        _last_error = f"{type(exc).__name__}: {str(exc)[:500]}"
        return JSONResponse(status_code=500, content={"ok": False, "error": _last_error})
    finally:
        _lock.release()
