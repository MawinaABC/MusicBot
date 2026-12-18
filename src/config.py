"""Application configuration loaded from environment variables."""

from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from src.models import TARGET_QUALITY

LOGGER = logging.getLogger(__name__)

DEFAULT_ADMIN_ID: int = 1369376658
DEFAULT_BOT_USERNAME: str = "MusicMawinaBot"
DEFAULT_AUTOPOST_CHANNEL: str = "@MawinaMusic"


def _parse_optional_channel(value: str | None, default: str | None) -> str | None:
    if value is None:
        return default
    cleaned = value.strip()
    if not cleaned:
        return default
    if cleaned.lower() in {"off", "none", "false", "0", "disabled"}:
        return None
    return cleaned


def _parse_admin_ids(value: str | None) -> frozenset[int]:
    if value is None or not value.strip():
        return frozenset({DEFAULT_ADMIN_ID})
    parsed: set[int] = set()
    for token in value.replace(";", ",").replace(" ", ",").split(","):
        tok = token.strip()
        if tok.isdigit():
            parsed.add(int(tok))
    if not parsed:
        parsed.add(DEFAULT_ADMIN_ID)
    return frozenset(parsed)


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None or not value.strip():
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: str | None, default: int, minimum: int = 1) -> int:
    if value is None or not value.strip():
        return default
    try:
        parsed = int(value.strip())
        return max(minimum, parsed)
    except ValueError:
        return default


def _parse_hours_tuple(value: str | None, default: tuple[int, ...]) -> tuple[int, ...]:
    if value is None or not value.strip():
        return default
    out: list[int] = []
    for tok in value.replace(";", ",").replace(" ", ",").split(","):
        t = tok.strip()
        if t.isdigit():
            h = int(t)
            if 0 <= h <= 23 and h not in out:
                out.append(h)
    return tuple(sorted(out)) if out else default


def _parse_optional_int(value: str | None) -> int | None:
    if value is None or not value.strip():
        return None
    try:
        return int(value.strip())
    except ValueError:
        return None


def _parse_str_tuple(value: str | None) -> tuple[str, ...]:
    if value is None or not value.strip():
        return ()
    out: list[str] = []
    for raw in value.replace(";", ",").replace("\n", ",").split(","):
        cleaned = raw.strip()
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return tuple(out)


def _materialize_cookies_from_b64(b64_value: str) -> str | None:
    cleaned = "".join(b64_value.split())
    if not cleaned:
        return None
    try:
        raw = base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError) as exc:
        LOGGER.error(
            "Invalid YTDLP_COOKIES_B64 value (expected valid base64): %s. Skipping cookies.",
            exc,
        )
        return None
    if not raw:
        return None

    fd, path = tempfile.mkstemp(prefix="musicbot_cookies_", suffix=".txt")
    fd_closed = False
    try:
        with os.fdopen(fd, "wb") as handle:
            fd_closed = True
            handle.write(raw)
    except Exception:
        if not fd_closed:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            Path(path).unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


@dataclass(frozen=True, slots=True)
class Settings:
    bot_token: str
    bot_mode: str
    effective_mode: str
    webhook_url: str | None
    webhook_secret: str
    webhook_path: str
    host: str
    port: int
    default_quality: int
    max_duration_sec: int
    max_file_size_mb: int
    search_limit: int
    page_size: int
    db_path: Path
    proxy_url: str | None
    cookies_file: str | None
    keep_alive_enabled: bool
    keep_alive_interval_sec: int
    keep_alive_url: str | None
    enable_health_server: bool
    cache_chat_id: int | None = None
    max_batch_tracks: int = 20
    download_timeout_sec: int = 90
    enable_shazam: bool = True
    cookies_is_temp: bool = False
    admin_ids: frozenset[int] = frozenset({DEFAULT_ADMIN_ID})
    turso_database_url: str | None = None
    turso_auth_token: str | None = None
    database_url: str | None = None
    audio_caption_branding: bool = True
    autopost_channel_id: str | None = DEFAULT_AUTOPOST_CHANNEL
    autopost_hours_utc: tuple[int, ...] = (9, 16)
    autopost_spotify_playlists: tuple[str, ...] = ()

    @property
    def max_file_size_bytes(self) -> int:
        return self.max_file_size_mb * 1024 * 1024

    def cleanup_temp_files(self) -> None:
        if self.cookies_is_temp and self.cookies_file:
            try:
                Path(self.cookies_file).unlink(missing_ok=True)
            except OSError:
                pass


def load_settings(require_token: bool = True) -> Settings:
    """Load and validate application settings from .env and environment."""
    load_dotenv()

    bot_token = os.getenv("BOT_TOKEN", "").strip()
    if require_token and not bot_token:
        raise RuntimeError(
            "BOT_TOKEN is missing. Set BOT_TOKEN in .env or environment variables."
        )

    raw_mode = os.getenv("BOT_MODE", "auto").strip().lower()
    if raw_mode not in {"auto", "polling", "webhook"}:
        raw_mode = "auto"

    webhook_url_raw = (
        os.getenv("WEBHOOK_URL", "").strip()
        or os.getenv("RENDER_EXTERNAL_URL", "").strip()
    )
    webhook_url = webhook_url_raw.rstrip("/") if webhook_url_raw else None

    if raw_mode == "auto":
        effective_mode = "webhook" if webhook_url else "polling"
    else:
        effective_mode = raw_mode

    if effective_mode == "webhook" and not webhook_url:
        raise RuntimeError(
            "BOT_MODE=webhook requires WEBHOOK_URL or RENDER_EXTERNAL_URL to be set."
        )

    token_seed = bot_token or "dev-placeholder-token"
    webhook_secret = os.getenv("WEBHOOK_SECRET", "").strip()
    if not webhook_secret:
        webhook_secret = hashlib.sha256(
            f"musicbot-webhook:{token_seed}".encode("utf-8")
        ).hexdigest()[:32]

    webhook_path = (
        "/webhook/"
        + hashlib.sha256(f"path:{token_seed}".encode("utf-8")).hexdigest()[:16]
    )

    # Always deliver maximum available quality (up to 320 kbps)
    default_quality = TARGET_QUALITY

    cookies_file = os.getenv("COOKIES_FILE", "").strip() or None
    cookies_is_temp = False
    if not cookies_file:
        cookies_b64 = os.getenv("YTDLP_COOKIES_B64", "").strip()
        if cookies_b64:
            cookies_file = _materialize_cookies_from_b64(cookies_b64)
            cookies_is_temp = bool(cookies_file)

    keep_alive_url_raw = (
        os.getenv("KEEP_ALIVE_URL", "").strip()
        or webhook_url
        or os.getenv("RENDER_APP_URL", "").strip()
    )
    keep_alive_url = keep_alive_url_raw.rstrip("/") if keep_alive_url_raw else None

    port_env_present = bool(os.getenv("PORT", "").strip())
    enable_health_server = _parse_bool(
        os.getenv("ENABLE_HEALTH_SERVER"), default=port_env_present
    )

    return Settings(
        bot_token=bot_token,
        bot_mode=raw_mode,
        effective_mode=effective_mode,
        webhook_url=webhook_url,
        webhook_secret=webhook_secret,
        webhook_path=webhook_path,
        host=os.getenv("HOST", "0.0.0.0").strip() or "0.0.0.0",
        port=_parse_int(os.getenv("PORT"), 10000),
        default_quality=default_quality,
        max_duration_sec=_parse_int(os.getenv("MAX_DURATION_SEC"), 900, minimum=60),
        max_file_size_mb=_parse_int(os.getenv("MAX_FILE_SIZE_MB"), 48, minimum=5),
        search_limit=_parse_int(os.getenv("SEARCH_LIMIT"), 24, minimum=5),
        page_size=_parse_int(os.getenv("PAGE_SIZE"), 6, minimum=3),
        db_path=Path(
            os.getenv("DB_PATH", "data/musicbot.db").strip() or "data/musicbot.db"
        ),
        proxy_url=os.getenv("PROXY_URL", "").strip() or None,
        cookies_file=cookies_file,
        keep_alive_enabled=_parse_bool(os.getenv("KEEP_ALIVE_ENABLED"), default=True),
        keep_alive_interval_sec=_parse_int(
            os.getenv("KEEP_ALIVE_INTERVAL_SEC"), 600, minimum=30
        ),
        keep_alive_url=keep_alive_url,
        enable_health_server=enable_health_server,
        cache_chat_id=_parse_optional_int(os.getenv("CACHE_CHAT_ID")),
        max_batch_tracks=_parse_int(os.getenv("MAX_BATCH_TRACKS"), 20, minimum=1),
        download_timeout_sec=_parse_int(
            os.getenv("DOWNLOAD_TIMEOUT_SEC"), 90, minimum=15
        ),
        enable_shazam=_parse_bool(os.getenv("ENABLE_SHAZAM"), default=True),
        cookies_is_temp=cookies_is_temp,
        admin_ids=_parse_admin_ids(os.getenv("ADMIN_IDS")),
        turso_database_url=os.getenv("TURSO_DATABASE_URL", "").strip() or None,
        turso_auth_token=os.getenv("TURSO_AUTH_TOKEN", "").strip() or None,
        database_url=os.getenv("DATABASE_URL", "").strip() or None,
        audio_caption_branding=_parse_bool(
            os.getenv("AUDIO_CAPTION_BRANDING"), default=True
        ),
        autopost_channel_id=_parse_optional_channel(
            os.getenv("AUTOPOST_CHANNEL_ID"), default=DEFAULT_AUTOPOST_CHANNEL
        ),
        autopost_hours_utc=_parse_hours_tuple(
            os.getenv("AUTOPOST_HOURS_UTC"), default=(9, 16)
        ),
        autopost_spotify_playlists=_parse_str_tuple(
            os.getenv("AUTOPOST_SPOTIFY_PLAYLISTS")
        ),
    )
