"""Настройки оркестратора. Секреты читаются из окружения и корневого .env."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


def _project_root() -> Path:
    # .../rolka-map/orchestrator/src/rolka_orchestrator/config.py -> .../rolka-map
    return Path(__file__).resolve().parents[3]


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off", "нет"}


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    root: Path
    data_dir: Path
    web_dir: Path
    chat_id: int
    slug: str
    public_base_url: str

    beget_host: str
    beget_user: str
    beget_password: str

    gigachat_credentials: str | None
    gigachat_scope: str
    gigachat_model: str
    gigachat_ca_bundle: Path
    gigachat_verify_ssl: bool
    gigachat_delay: float

    poll_interval: float
    debounce: float
    reconnect_delay: float
    startup_lookback_minutes: int
    batch_max_chars: int
    batch_max_messages: int
    min_confidence: float
    bootstrap_from: str

    max_mcp_script: Path
    max_state_dir: Path
    max_profile: str

    @property
    def slug_dir(self) -> str:
        return self.slug

    @property
    def public_url(self) -> str:
        base = self.public_base_url.rstrip("/")
        return f"{base}/{self.slug}/" if base else ""

    @property
    def state_path(self) -> Path:
        return self.data_dir / "runtime.json"

    @property
    def public_state_path(self) -> Path:
        return self.web_dir / "state.json"

    @property
    def has_gigachat_credentials(self) -> bool:
        return bool(self.gigachat_credentials and self.gigachat_credentials.strip())


def load_settings() -> Settings:
    root = _project_root()
    load_dotenv(root / ".env", override=False)
    load_dotenv(root / "orchestrator" / ".env", override=False)

    data_dir = root / "data"
    web_dir = root / "web"

    slug = os.getenv("ROLKA_SLUG", "").strip()
    if not slug:
        slug_file = data_dir / "slug.txt"
        if slug_file.exists():
            slug = slug_file.read_text(encoding="ascii").strip()

    default_ca = root / "orchestrator" / "certs" / "combined_ca_bundle.pem"
    ca_raw = os.getenv("GIGACHAT_CA_BUNDLE_FILE", "").strip()
    ca_path = Path(ca_raw).expanduser() if ca_raw else default_ca

    home = Path.home()
    max_state_raw = os.getenv("ROLKA_MAX_STATE_DIR", "").strip()
    max_state_dir = (
        Path(max_state_raw).expanduser()
        if max_state_raw
        else home / ".local" / "state" / "max-mcp-server" / "rolka-orchestrator"
    )

    max_script_raw = os.getenv("ROLKA_MAX_MCP_SCRIPT", "").strip()
    max_script = (
        Path(max_script_raw).expanduser()
        if max_script_raw
        else home / ".config" / "opencode" / "tools" / "max-mcp" / "max-mcp.ps1"
    )

    credentials = os.getenv("GIGACHAT_CREDENTIALS", "").strip() or None

    return Settings(
        root=root,
        data_dir=data_dir,
        web_dir=web_dir,
        chat_id=_env_int("ROLKA_CHAT_ID", -82501757744558),
        slug=slug,
        public_base_url=os.getenv("ROLKA_PUBLIC_BASE_URL", "").strip(),
        beget_host=os.getenv("BEGET_FTP_HOST", "").strip(),
        beget_user=os.getenv("BEGET_FTP_USER", "").strip(),
        beget_password=os.getenv("BEGET_FTP_PASSWORD", "").strip(),
        gigachat_credentials=credentials,
        gigachat_scope=os.getenv("GIGACHAT_SCOPE", "GIGACHAT_API_PERS").strip() or "GIGACHAT_API_PERS",
        gigachat_model=os.getenv("GIGACHAT_MODEL", "GigaChat-2").strip() or "GigaChat-2",
        gigachat_ca_bundle=ca_path,
        gigachat_verify_ssl=_env_bool("GIGACHAT_VERIFY_SSL_CERTS", True),
        gigachat_delay=_env_float("ROLKA_GIGACHAT_DELAY", 1.2),
        poll_interval=_env_float("ROLKA_POLL_INTERVAL", 30.0),
        debounce=_env_float("ROLKA_DEBOUNCE", 15.0),
        reconnect_delay=_env_float("ROLKA_RECONNECT_DELAY", 5.0),
        startup_lookback_minutes=_env_int("ROLKA_LOOKBACK_MINUTES", 15),
        batch_max_chars=_env_int("ROLKA_BATCH_MAX_CHARS", 9000),
        batch_max_messages=_env_int("ROLKA_BATCH_MAX_MESSAGES", 25),
        min_confidence=_env_float("ROLKA_MIN_CONFIDENCE", 0.4),
        bootstrap_from=os.getenv("ROLKA_BOOTSTRAP_FROM", "2026-12-17T00:00:00+03:00").strip()
        or "2026-12-17T00:00:00+03:00",
        max_mcp_script=max_script,
        max_state_dir=max_state_dir,
        max_profile=os.getenv("MAX_PROFILE", "rolka-orchestrator").strip() or "rolka-orchestrator",
    )
