"""Free Cloud Database adapters: Turso (libSQL HTTP Hrana v2) & PostgreSQL (Neon/Supabase)."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import aiohttp

from src.config import Settings
from src.http_client import HttpClient
from src.models import AdminStats, Track

if TYPE_CHECKING:
    from aiogram import Bot

LOGGER = logging.getLogger(__name__)

TELEGRAM_CLOUD_FILENAME = "musicbot_cloud_db.json.gz"
TELEGRAM_CLOUD_TAG = "#musicbot_cloud_db"


class CloudDbError(Exception):
    """Raised when a cloud database operation fails."""


def _encode_turso_arg(value: Any) -> dict[str, Any]:
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        return {"type": "integer", "value": "1" if value else "0"}
    if isinstance(value, int):
        return {"type": "integer", "value": str(value)}
    if isinstance(value, float):
        return {"type": "float", "value": float(value)}
    return {"type": "text", "value": str(value)}


def _decode_turso_cell(cell: dict[str, Any]) -> Any:
    ctype = cell.get("type")
    if ctype == "null":
        return None
    val = cell.get("value")
    if ctype == "integer":
        return int(val) if val is not None else 0
    if ctype == "float":
        return float(val) if val is not None else 0.0
    if ctype == "text":
        return str(val) if val is not None else ""
    return val


def _parse_turso_result(res_entry: dict[str, Any]) -> list[dict[str, Any]]:
    if res_entry.get("type") == "error":
        err = res_entry.get("error") or {}
        raise CloudDbError(str(err.get("message") or err))
    resp = res_entry.get("response") or {}
    result = resp.get("result") or {}
    cols = [str(c.get("name") or f"c{i}") for i, c in enumerate(result.get("cols") or [])]
    rows: list[dict[str, Any]] = []
    for raw_row in result.get("rows") or []:
        row_dict: dict[str, Any] = {}
        for idx, cell in enumerate(raw_row):
            col_name = cols[idx] if idx < len(cols) else f"c{idx}"
            row_dict[col_name] = _decode_turso_cell(cell)
        rows.append(row_dict)
    return rows


def normalize_turso_http_url(url: str) -> str:
    cleaned = url.strip().rstrip("/")
    if cleaned.startswith("libsql://"):
        return "https://" + cleaned[len("libsql://") :]
    if cleaned.startswith("wss://"):
        return "https://" + cleaned[len("wss://") :]
    if cleaned.startswith("ws://"):
        return "http://" + cleaned[len("ws://") :]
    return cleaned


class CloudDatabase(ABC):
    """Unified async interface for persistent cloud storage backends."""

    backend_name: str = "Cloud DB"

    @abstractmethod
    async def init(self) -> None:
        """Connect and ensure cloud schema exists."""

    @abstractmethod
    async def close(self) -> None:
        """Close underlying network resources."""

    @abstractmethod
    async def ping(self) -> int:
        """Verify connectivity and return latency in milliseconds."""

    @abstractmethod
    async def upsert_user(
        self,
        user_id: int,
        username: str | None,
        first_name: str | None,
        now: int,
    ) -> None:
        """Insert or update a user record."""

    @abstractmethod
    async def upsert_tracks(self, tracks: list[Track], now: int) -> None:
        """Persist track metadata needed by cache/favorites/playlists."""

    @abstractmethod
    async def upsert_audio_cache(
        self,
        track_key: str,
        quality: int,
        file_id: str,
        file_size: int,
        now: int,
        fingerprint: str | None = None,
    ) -> None:
        """Persist cached Telegram file_id (and optional cross-source fingerprint)."""

    @abstractmethod
    async def delete_audio_cache(
        self,
        track_key: str,
        quality: int,
        fingerprint: str | None = None,
    ) -> None:
        """Delete stale cached Telegram file_id."""

    @abstractmethod
    async def lookup_audio_cache(
        self,
        track_key: str,
        quality: int,
        fingerprint: str | None = None,
    ) -> str | None:
        """Fast point lookup for cached audio file_id on local cache miss."""

    @abstractmethod
    async def upsert_user_settings(
        self,
        user_id: int,
        auto_clean: bool,
        show_track_actions: bool,
        now: int,
    ) -> None:
        """Persist user settings."""

    @abstractmethod
    async def set_favorite(
        self,
        user_id: int,
        track_key: str,
        added: bool,
        now: int,
    ) -> None:
        """Add or remove a track from user's favorites."""

    @abstractmethod
    async def upsert_playlist(
        self,
        share_code: str,
        user_id: int,
        name: str,
        created_at: int,
        updated_at: int,
    ) -> None:
        """Create or update a playlist identified by stable share_code."""

    @abstractmethod
    async def delete_playlist(self, share_code: str, user_id: int) -> None:
        """Delete a playlist and its tracks."""

    @abstractmethod
    async def set_playlist_track(
        self,
        share_code: str,
        track_key: str,
        added: bool,
        position: int,
        now: int,
    ) -> None:
        """Add or remove a track from a playlist."""

    @abstractmethod
    async def record_download(
        self,
        user_id: int,
        track_key: str,
        quality: int,
        now: int,
    ) -> None:
        """Record a download event for analytics."""

    @abstractmethod
    async def set_kv(self, key: str, value: str, now: int) -> None:
        """Persist key-value metadata (e.g. rotated client_id)."""

    @abstractmethod
    async def load_hydration_snapshot(
        self, max_cached_tracks: int = 8000
    ) -> dict[str, Any]:
        """Load persistent state on startup to warm local L1 SQLite."""

    @abstractmethod
    async def get_admin_stats(self, now: int) -> AdminStats:
        """Compute live admin metrics directly from the cloud database."""


_TURSO_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS cloud_users (
        user_id INTEGER PRIMARY KEY,
        username TEXT,
        first_name TEXT,
        first_seen_at INTEGER NOT NULL,
        last_seen_at INTEGER NOT NULL,
        interactions_count INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cloud_tracks (
        key TEXT PRIMARY KEY,
        raw_id TEXT NOT NULL,
        provider TEXT NOT NULL,
        title TEXT NOT NULL,
        artist TEXT NOT NULL,
        duration INTEGER NOT NULL,
        url TEXT NOT NULL,
        thumbnail_url TEXT,
        album TEXT,
        extra_urls_json TEXT NOT NULL DEFAULT '[]',
        artist_id TEXT,
        genre TEXT,
        play_count INTEGER NOT NULL DEFAULT 0,
        like_count INTEGER NOT NULL DEFAULT 0,
        stream_url TEXT,
        hls_url TEXT,
        stream_codec TEXT,
        updated_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cloud_audio_cache (
        track_key TEXT NOT NULL,
        quality INTEGER NOT NULL,
        file_id TEXT NOT NULL,
        file_size INTEGER NOT NULL,
        created_at INTEGER NOT NULL,
        PRIMARY KEY (track_key, quality)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cloud_audio_fingerprint_cache (
        fingerprint TEXT NOT NULL,
        quality INTEGER NOT NULL,
        file_id TEXT NOT NULL,
        file_size INTEGER NOT NULL,
        created_at INTEGER NOT NULL,
        PRIMARY KEY (fingerprint, quality)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cloud_user_settings (
        user_id INTEGER PRIMARY KEY,
        auto_clean INTEGER NOT NULL DEFAULT 1,
        show_track_actions INTEGER NOT NULL DEFAULT 1,
        updated_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cloud_favorites (
        user_id INTEGER NOT NULL,
        track_key TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        PRIMARY KEY (user_id, track_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cloud_playlists (
        share_code TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cloud_playlist_tracks (
        share_code TEXT NOT NULL,
        track_key TEXT NOT NULL,
        position INTEGER NOT NULL,
        added_at INTEGER NOT NULL,
        PRIMARY KEY (share_code, track_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cloud_downloads (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        track_key TEXT NOT NULL,
        quality INTEGER NOT NULL,
        created_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cloud_kv (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_cu_last_seen ON cloud_users (last_seen_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_cu_first_seen ON cloud_users (first_seen_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_cd_created ON cloud_downloads (created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_cac_created ON cloud_audio_cache (created_at DESC)",
)


class TursoHttpClient(CloudDatabase):
    """Zero-extra-dependency Turso libSQL adapter using Hrana v2 HTTPS pipeline."""

    backend_name = "Turso Cloud"

    def __init__(
        self,
        database_url: str,
        auth_token: str | None,
        http_client: HttpClient,
        timeout_sec: float = 10.0,
    ) -> None:
        self.base_url = normalize_turso_http_url(database_url)
        self.pipeline_url = f"{self.base_url}/v2/pipeline"
        self.auth_token = (auth_token or "").strip() or None
        self.http_client = http_client
        self.timeout_sec = timeout_sec

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.auth_token:
            headers["Authorization"] = f"Bearer {self.auth_token}"
        return headers

    async def _pipeline(
        self,
        statements: list[tuple[str, tuple[Any, ...]]],
        timeout_sec: float | None = None,
    ) -> list[list[dict[str, Any]]]:
        if not statements:
            return []
        requests: list[dict[str, Any]] = []
        for sql, params in statements:
            stmt: dict[str, Any] = {"sql": sql}
            if params:
                stmt["args"] = [_encode_turso_arg(p) for p in params]
            requests.append({"type": "execute", "stmt": stmt})
        requests.append({"type": "close"})

        session = self.http_client.get_session()
        timeout = aiohttp.ClientTimeout(total=timeout_sec or self.timeout_sec)
        async with session.post(
            self.pipeline_url,
            json={"requests": requests},
            headers=self._headers(),
            timeout=timeout,
        ) as resp:
            if resp.status != 200:
                body = (await resp.text(errors="ignore"))[:300]
                raise CloudDbError(f"Turso HTTP {resp.status}: {body}")
            payload = await resp.json(content_type=None)

        results = payload.get("results") or []
        parsed: list[list[dict[str, Any]]] = []
        for entry in results[: len(statements)]:
            parsed.append(_parse_turso_result(entry))
        return parsed

    async def init(self) -> None:
        stmts = [(sql, ()) for sql in _TURSO_SCHEMA_STATEMENTS]
        await self._pipeline(stmts, timeout_sec=15.0)
        LOGGER.info("Turso Cloud DB initialized (%s)", self.base_url)

    async def close(self) -> None:
        # Shared HttpClient is closed by bot entrypoint
        return None

    async def ping(self) -> int:
        t0 = time.monotonic()
        await self._pipeline([("SELECT 1 AS ok", ())], timeout_sec=5.0)
        return max(1, int(round((time.monotonic() - t0) * 1000)))

    async def upsert_user(
        self,
        user_id: int,
        username: str | None,
        first_name: str | None,
        now: int,
    ) -> None:
        await self._pipeline(
            [
                (
                    """
                    INSERT INTO cloud_users
                        (user_id, username, first_name, first_seen_at, last_seen_at, interactions_count)
                    VALUES (?, ?, ?, ?, ?, 1)
                    ON CONFLICT(user_id) DO UPDATE SET
                        username = COALESCE(excluded.username, cloud_users.username),
                        first_name = COALESCE(excluded.first_name, cloud_users.first_name),
                        last_seen_at = MAX(cloud_users.last_seen_at, excluded.last_seen_at),
                        interactions_count = cloud_users.interactions_count + 1
                    """,
                    (user_id, username, first_name, now, now),
                )
            ]
        )

    async def upsert_tracks(self, tracks: list[Track], now: int) -> None:
        if not tracks:
            return
        stmts: list[tuple[str, tuple[Any, ...]]] = []
        for t in tracks[:50]:
            stmts.append(
                (
                    """
                    INSERT INTO cloud_tracks (
                        key, raw_id, provider, title, artist, duration, url,
                        thumbnail_url, album, extra_urls_json, artist_id, genre,
                        play_count, like_count, stream_url, hls_url, stream_codec, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        title = excluded.title,
                        artist = excluded.artist,
                        duration = excluded.duration,
                        url = excluded.url,
                        thumbnail_url = COALESCE(excluded.thumbnail_url, cloud_tracks.thumbnail_url),
                        album = COALESCE(excluded.album, cloud_tracks.album),
                        artist_id = COALESCE(excluded.artist_id, cloud_tracks.artist_id),
                        genre = COALESCE(excluded.genre, cloud_tracks.genre),
                        play_count = MAX(cloud_tracks.play_count, excluded.play_count),
                        like_count = MAX(cloud_tracks.like_count, excluded.like_count),
                        stream_url = COALESCE(excluded.stream_url, cloud_tracks.stream_url),
                        hls_url = COALESCE(excluded.hls_url, cloud_tracks.hls_url),
                        stream_codec = COALESCE(excluded.stream_codec, cloud_tracks.stream_codec),
                        updated_at = excluded.updated_at
                    """,
                    (
                        t.key,
                        t.raw_id,
                        t.provider,
                        t.title,
                        t.artist,
                        int(t.duration),
                        t.url,
                        t.thumbnail_url,
                        t.album,
                        json.dumps(list(t.extra_urls), ensure_ascii=False),
                        t.artist_id,
                        t.genre,
                        int(t.play_count),
                        int(t.like_count),
                        t.stream_url,
                        t.hls_url,
                        t.stream_codec,
                        now,
                    ),
                )
            )
        await self._pipeline(stmts)

    async def upsert_audio_cache(
        self,
        track_key: str,
        quality: int,
        file_id: str,
        file_size: int,
        now: int,
        fingerprint: str | None = None,
    ) -> None:
        stmts: list[tuple[str, tuple[Any, ...]]] = [
            (
                """
                INSERT INTO cloud_audio_cache (track_key, quality, file_id, file_size, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(track_key, quality) DO UPDATE SET
                    file_id = excluded.file_id,
                    file_size = excluded.file_size,
                    created_at = excluded.created_at
                """,
                (track_key, quality, file_id, file_size, now),
            )
        ]
        if fingerprint:
            stmts.append(
                (
                    """
                    INSERT INTO cloud_audio_fingerprint_cache
                        (fingerprint, quality, file_id, file_size, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(fingerprint, quality) DO UPDATE SET
                        file_id = excluded.file_id,
                        file_size = excluded.file_size,
                        created_at = excluded.created_at
                    """,
                    (fingerprint, quality, file_id, file_size, now),
                )
            )
        await self._pipeline(stmts)

    async def delete_audio_cache(
        self,
        track_key: str,
        quality: int,
        fingerprint: str | None = None,
    ) -> None:
        stmts: list[tuple[str, tuple[Any, ...]]] = [
            (
                "DELETE FROM cloud_audio_cache WHERE track_key = ? AND quality = ?",
                (track_key, quality),
            )
        ]
        if fingerprint:
            stmts.append(
                (
                    "DELETE FROM cloud_audio_fingerprint_cache WHERE fingerprint = ? AND quality = ?",
                    (fingerprint, quality),
                )
            )
        await self._pipeline(stmts)

    async def lookup_audio_cache(
        self,
        track_key: str,
        quality: int,
        fingerprint: str | None = None,
    ) -> str | None:
        stmts: list[tuple[str, tuple[Any, ...]]] = [
            (
                "SELECT file_id FROM cloud_audio_cache WHERE track_key = ? AND quality = ? LIMIT 1",
                (track_key, quality),
            )
        ]
        if fingerprint:
            stmts.append(
                (
                    "SELECT file_id FROM cloud_audio_fingerprint_cache WHERE fingerprint = ? AND quality = ? LIMIT 1",
                    (fingerprint, quality),
                )
            )
        res = await self._pipeline(stmts, timeout_sec=0.6)
        if res and res[0]:
            return str(res[0][0]["file_id"])
        if len(res) > 1 and res[1]:
            return str(res[1][0]["file_id"])
        return None

    async def upsert_user_settings(
        self,
        user_id: int,
        auto_clean: bool,
        show_track_actions: bool,
        now: int,
    ) -> None:
        await self._pipeline(
            [
                (
                    """
                    INSERT INTO cloud_user_settings (user_id, auto_clean, show_track_actions, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        auto_clean = excluded.auto_clean,
                        show_track_actions = excluded.show_track_actions,
                        updated_at = excluded.updated_at
                    """,
                    (user_id, 1 if auto_clean else 0, 1 if show_track_actions else 0, now),
                )
            ]
        )

    async def set_favorite(
        self,
        user_id: int,
        track_key: str,
        added: bool,
        now: int,
    ) -> None:
        if added:
            await self._pipeline(
                [
                    (
                        """
                        INSERT INTO cloud_favorites (user_id, track_key, created_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(user_id, track_key) DO NOTHING
                        """,
                        (user_id, track_key, now),
                    )
                ]
            )
        else:
            await self._pipeline(
                [
                    (
                        "DELETE FROM cloud_favorites WHERE user_id = ? AND track_key = ?",
                        (user_id, track_key),
                    )
                ]
            )

    async def upsert_playlist(
        self,
        share_code: str,
        user_id: int,
        name: str,
        created_at: int,
        updated_at: int,
    ) -> None:
        await self._pipeline(
            [
                (
                    """
                    INSERT INTO cloud_playlists (share_code, user_id, name, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(share_code) DO UPDATE SET
                        name = excluded.name,
                        updated_at = excluded.updated_at
                    """,
                    (share_code, user_id, name, created_at, updated_at),
                )
            ]
        )

    async def delete_playlist(self, share_code: str, user_id: int) -> None:
        await self._pipeline(
            [
                (
                    "DELETE FROM cloud_playlist_tracks WHERE share_code = ?",
                    (share_code,),
                ),
                (
                    "DELETE FROM cloud_playlists WHERE share_code = ? AND user_id = ?",
                    (share_code, user_id),
                ),
            ]
        )

    async def set_playlist_track(
        self,
        share_code: str,
        track_key: str,
        added: bool,
        position: int,
        now: int,
    ) -> None:
        if added:
            await self._pipeline(
                [
                    (
                        """
                        INSERT INTO cloud_playlist_tracks (share_code, track_key, position, added_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(share_code, track_key) DO UPDATE SET
                            position = excluded.position
                        """,
                        (share_code, track_key, position, now),
                    ),
                    (
                        "UPDATE cloud_playlists SET updated_at = ? WHERE share_code = ?",
                        (now, share_code),
                    ),
                ]
            )
        else:
            await self._pipeline(
                [
                    (
                        "DELETE FROM cloud_playlist_tracks WHERE share_code = ? AND track_key = ?",
                        (share_code, track_key),
                    ),
                    (
                        "UPDATE cloud_playlists SET updated_at = ? WHERE share_code = ?",
                        (now, share_code),
                    ),
                ]
            )

    async def record_download(
        self,
        user_id: int,
        track_key: str,
        quality: int,
        now: int,
    ) -> None:
        await self._pipeline(
            [
                (
                    """
                    INSERT INTO cloud_downloads (user_id, track_key, quality, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (user_id, track_key, quality, now),
                )
            ]
        )

    async def set_kv(self, key: str, value: str, now: int) -> None:
        await self._pipeline(
            [
                (
                    """
                    INSERT INTO cloud_kv (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    (key, value, now),
                )
            ]
        )

    async def load_hydration_snapshot(
        self, max_cached_tracks: int = 8000
    ) -> dict[str, Any]:
        stmts: list[tuple[str, tuple[Any, ...]]] = [
            (
                "SELECT user_id, username, first_name, first_seen_at, last_seen_at, interactions_count FROM cloud_users",
                (),
            ),
            ("SELECT key, value, updated_at FROM cloud_kv", ()),
            (
                "SELECT user_id, auto_clean, show_track_actions, updated_at FROM cloud_user_settings",
                (),
            ),
            (
                "SELECT track_key, quality, file_id, file_size, created_at FROM cloud_audio_cache ORDER BY created_at DESC LIMIT ?",
                (max_cached_tracks,),
            ),
            (
                "SELECT fingerprint, quality, file_id, file_size, created_at FROM cloud_audio_fingerprint_cache ORDER BY created_at DESC LIMIT ?",
                (max_cached_tracks,),
            ),
            ("SELECT user_id, track_key, created_at FROM cloud_favorites", ()),
            (
                "SELECT share_code, user_id, name, created_at, updated_at FROM cloud_playlists",
                (),
            ),
            (
                "SELECT share_code, track_key, position, added_at FROM cloud_playlist_tracks",
                (),
            ),
            (
                """
                SELECT key, raw_id, provider, title, artist, duration, url,
                       thumbnail_url, album, extra_urls_json, artist_id, genre,
                       play_count, like_count, stream_url, hls_url, stream_codec, updated_at
                FROM cloud_tracks
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (max_cached_tracks,),
            ),
        ]
        res = await self._pipeline(stmts, timeout_sec=15.0)
        return {
            "users": res[0],
            "kv": res[1],
            "user_settings": res[2],
            "audio_cache": res[3],
            "audio_fp_cache": res[4],
            "favorites": res[5],
            "playlists": res[6],
            "playlist_tracks": res[7],
            "tracks": res[8],
        }

    async def get_admin_stats(self, now: int) -> AdminStats:
        t0 = time.monotonic()
        day_ago = now - 86400
        week_ago = now - 7 * 86400
        month_ago = now - 30 * 86400
        res = await self._pipeline(
            [
                (
                    """
                    SELECT
                        COUNT(*) AS total_users,
                        SUM(CASE WHEN first_seen_at >= ? THEN 1 ELSE 0 END) AS new_24h,
                        SUM(CASE WHEN first_seen_at >= ? THEN 1 ELSE 0 END) AS new_7d,
                        SUM(CASE WHEN last_seen_at >= ? THEN 1 ELSE 0 END) AS act_24h,
                        SUM(CASE WHEN last_seen_at >= ? THEN 1 ELSE 0 END) AS act_7d,
                        SUM(CASE WHEN last_seen_at >= ? THEN 1 ELSE 0 END) AS act_30d
                    FROM cloud_users
                    """,
                    (day_ago, week_ago, day_ago, week_ago, month_ago),
                ),
                (
                    """
                    SELECT
                        COUNT(*) AS total_dl,
                        SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) AS dl_24h
                    FROM cloud_downloads
                    """,
                    (day_ago,),
                ),
                ("SELECT COUNT(DISTINCT track_key) AS c FROM cloud_audio_cache", ()),
                ("SELECT COUNT(*) AS c FROM cloud_favorites", ()),
                ("SELECT COUNT(*) AS c FROM cloud_playlists", ()),
            ],
            timeout_sec=8.0,
        )
        latency_ms = max(1, int(round((time.monotonic() - t0) * 1000)))
        u = res[0][0] if res[0] else {}
        d = res[1][0] if res[1] else {}
        return AdminStats(
            total_users=int(u.get("total_users") or 0),
            new_users_24h=int(u.get("new_24h") or 0),
            new_users_7d=int(u.get("new_7d") or 0),
            active_users_24h=int(u.get("act_24h") or 0),
            active_users_7d=int(u.get("act_7d") or 0),
            active_users_30d=int(u.get("act_30d") or 0),
            total_downloads=int(d.get("total_dl") or 0),
            downloads_24h=int(d.get("dl_24h") or 0),
            cached_tracks=int(res[2][0].get("c") or 0) if res[2] else 0,
            favorites_count=int(res[3][0].get("c") or 0) if res[3] else 0,
            playlists_count=int(res[4][0].get("c") or 0) if res[4] else 0,
            db_backend=self.backend_name,
            cloud_connected=True,
            cloud_latency_ms=latency_ms,
        )


_PG_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS cloud_users (
        user_id BIGINT PRIMARY KEY,
        username TEXT,
        first_name TEXT,
        first_seen_at BIGINT NOT NULL,
        last_seen_at BIGINT NOT NULL,
        interactions_count INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cloud_tracks (
        key TEXT PRIMARY KEY,
        raw_id TEXT NOT NULL,
        provider TEXT NOT NULL,
        title TEXT NOT NULL,
        artist TEXT NOT NULL,
        duration INTEGER NOT NULL,
        url TEXT NOT NULL,
        thumbnail_url TEXT,
        album TEXT,
        extra_urls_json TEXT NOT NULL DEFAULT '[]',
        artist_id TEXT,
        genre TEXT,
        play_count BIGINT NOT NULL DEFAULT 0,
        like_count BIGINT NOT NULL DEFAULT 0,
        stream_url TEXT,
        hls_url TEXT,
        stream_codec TEXT,
        updated_at BIGINT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cloud_audio_cache (
        track_key TEXT NOT NULL,
        quality INTEGER NOT NULL,
        file_id TEXT NOT NULL,
        file_size BIGINT NOT NULL,
        created_at BIGINT NOT NULL,
        PRIMARY KEY (track_key, quality)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cloud_audio_fingerprint_cache (
        fingerprint TEXT NOT NULL,
        quality INTEGER NOT NULL,
        file_id TEXT NOT NULL,
        file_size BIGINT NOT NULL,
        created_at BIGINT NOT NULL,
        PRIMARY KEY (fingerprint, quality)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cloud_user_settings (
        user_id BIGINT PRIMARY KEY,
        auto_clean INTEGER NOT NULL DEFAULT 1,
        show_track_actions INTEGER NOT NULL DEFAULT 1,
        updated_at BIGINT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cloud_favorites (
        user_id BIGINT NOT NULL,
        track_key TEXT NOT NULL,
        created_at BIGINT NOT NULL,
        PRIMARY KEY (user_id, track_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cloud_playlists (
        share_code TEXT PRIMARY KEY,
        user_id BIGINT NOT NULL,
        name TEXT NOT NULL,
        created_at BIGINT NOT NULL,
        updated_at BIGINT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cloud_playlist_tracks (
        share_code TEXT NOT NULL,
        track_key TEXT NOT NULL,
        position INTEGER NOT NULL,
        added_at BIGINT NOT NULL,
        PRIMARY KEY (share_code, track_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cloud_downloads (
        id BIGSERIAL PRIMARY KEY,
        user_id BIGINT NOT NULL,
        track_key TEXT NOT NULL,
        quality INTEGER NOT NULL,
        created_at BIGINT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cloud_kv (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at BIGINT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_cu_last_seen ON cloud_users (last_seen_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_cu_first_seen ON cloud_users (first_seen_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_cd_created ON cloud_downloads (created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_cac_created ON cloud_audio_cache (created_at DESC)",
)


class PostgresCloudClient(CloudDatabase):
    """Async PostgreSQL adapter for Neon, Supabase, Railway, or Render Postgres."""

    backend_name = "PostgreSQL Cloud"

    def __init__(self, database_url: str) -> None:
        raw = database_url.strip()
        if raw.startswith("postgres://"):
            raw = "postgresql://" + raw[len("postgres://") :]
        self.database_url = raw
        self._pool: Any = None

    def _needs_ssl(self) -> bool:
        parsed = urlparse(self.database_url)
        host = (parsed.hostname or "").lower()
        query = (parsed.query or "").lower()
        if "sslmode=disable" in query:
            return False
        if "sslmode=require" in query or "sslmode=verify" in query:
            return True
        return host not in {"localhost", "127.0.0.1", "::1"}

    async def init(self) -> None:
        try:
            import asyncpg
        except ImportError as exc:
            raise CloudDbError(
                "asyncpg is required for DATABASE_URL (PostgreSQL)."
            ) from exc

        kwargs: dict[str, Any] = {
            "dsn": self.database_url,
            "min_size": 1,
            "max_size": 5,
            "command_timeout": 12.0,
        }
        if self._needs_ssl():
            kwargs["ssl"] = "require"

        self._pool = await asyncpg.create_pool(**kwargs)
        async with self._pool.acquire() as conn:
            for ddl in _PG_SCHEMA_STATEMENTS:
                await conn.execute(ddl)
        LOGGER.info("PostgreSQL Cloud DB initialized")

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    def _require_pool(self) -> Any:
        if self._pool is None:
            raise CloudDbError("PostgresCloudClient.init() must be called first.")
        return self._pool

    async def ping(self) -> int:
        pool = self._require_pool()
        t0 = time.monotonic()
        async with pool.acquire() as conn:
            await conn.fetchval("SELECT 1")
        return max(1, int(round((time.monotonic() - t0) * 1000)))

    async def upsert_user(
        self,
        user_id: int,
        username: str | None,
        first_name: str | None,
        now: int,
    ) -> None:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO cloud_users
                    (user_id, username, first_name, first_seen_at, last_seen_at, interactions_count)
                VALUES ($1, $2, $3, $4, $5, 1)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = COALESCE(EXCLUDED.username, cloud_users.username),
                    first_name = COALESCE(EXCLUDED.first_name, cloud_users.first_name),
                    last_seen_at = GREATEST(cloud_users.last_seen_at, EXCLUDED.last_seen_at),
                    interactions_count = cloud_users.interactions_count + 1
                """,
                user_id,
                username,
                first_name,
                now,
                now,
            )

    async def upsert_tracks(self, tracks: list[Track], now: int) -> None:
        if not tracks:
            return
        pool = self._require_pool()
        rows = [
            (
                t.key,
                t.raw_id,
                t.provider,
                t.title,
                t.artist,
                int(t.duration),
                t.url,
                t.thumbnail_url,
                t.album,
                json.dumps(list(t.extra_urls), ensure_ascii=False),
                t.artist_id,
                t.genre,
                int(t.play_count),
                int(t.like_count),
                t.stream_url,
                t.hls_url,
                t.stream_codec,
                now,
            )
            for t in tracks[:50]
        ]
        async with pool.acquire() as conn:
            await conn.executemany(
                """
                INSERT INTO cloud_tracks (
                    key, raw_id, provider, title, artist, duration, url,
                    thumbnail_url, album, extra_urls_json, artist_id, genre,
                    play_count, like_count, stream_url, hls_url, stream_codec, updated_at
                )
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18)
                ON CONFLICT(key) DO UPDATE SET
                    title = EXCLUDED.title,
                    artist = EXCLUDED.artist,
                    duration = EXCLUDED.duration,
                    url = EXCLUDED.url,
                    thumbnail_url = COALESCE(EXCLUDED.thumbnail_url, cloud_tracks.thumbnail_url),
                    album = COALESCE(EXCLUDED.album, cloud_tracks.album),
                    artist_id = COALESCE(EXCLUDED.artist_id, cloud_tracks.artist_id),
                    genre = COALESCE(EXCLUDED.genre, cloud_tracks.genre),
                    play_count = GREATEST(cloud_tracks.play_count, EXCLUDED.play_count),
                    like_count = GREATEST(cloud_tracks.like_count, EXCLUDED.like_count),
                    stream_url = COALESCE(EXCLUDED.stream_url, cloud_tracks.stream_url),
                    hls_url = COALESCE(EXCLUDED.hls_url, cloud_tracks.hls_url),
                    stream_codec = COALESCE(EXCLUDED.stream_codec, cloud_tracks.stream_codec),
                    updated_at = EXCLUDED.updated_at
                """,
                rows,
            )

    async def upsert_audio_cache(
        self,
        track_key: str,
        quality: int,
        file_id: str,
        file_size: int,
        now: int,
        fingerprint: str | None = None,
    ) -> None:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO cloud_audio_cache (track_key, quality, file_id, file_size, created_at)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT(track_key, quality) DO UPDATE SET
                    file_id = EXCLUDED.file_id,
                    file_size = EXCLUDED.file_size,
                    created_at = EXCLUDED.created_at
                """,
                track_key,
                quality,
                file_id,
                file_size,
                now,
            )
            if fingerprint:
                await conn.execute(
                    """
                    INSERT INTO cloud_audio_fingerprint_cache
                        (fingerprint, quality, file_id, file_size, created_at)
                    VALUES ($1, $2, $3, $4, $5)
                    ON CONFLICT(fingerprint, quality) DO UPDATE SET
                        file_id = EXCLUDED.file_id,
                        file_size = EXCLUDED.file_size,
                        created_at = EXCLUDED.created_at
                    """,
                    fingerprint,
                    quality,
                    file_id,
                    file_size,
                    now,
                )

    async def delete_audio_cache(
        self,
        track_key: str,
        quality: int,
        fingerprint: str | None = None,
    ) -> None:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM cloud_audio_cache WHERE track_key = $1 AND quality = $2",
                track_key,
                quality,
            )
            if fingerprint:
                await conn.execute(
                    "DELETE FROM cloud_audio_fingerprint_cache WHERE fingerprint = $1 AND quality = $2",
                    fingerprint,
                    quality,
                )

    async def lookup_audio_cache(
        self,
        track_key: str,
        quality: int,
        fingerprint: str | None = None,
    ) -> str | None:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            fid = await conn.fetchval(
                "SELECT file_id FROM cloud_audio_cache WHERE track_key = $1 AND quality = $2 LIMIT 1",
                track_key,
                quality,
            )
            if fid:
                return str(fid)
            if fingerprint:
                fid_fp = await conn.fetchval(
                    "SELECT file_id FROM cloud_audio_fingerprint_cache WHERE fingerprint = $1 AND quality = $2 LIMIT 1",
                    fingerprint,
                    quality,
                )
                if fid_fp:
                    return str(fid_fp)
        return None

    async def upsert_user_settings(
        self,
        user_id: int,
        auto_clean: bool,
        show_track_actions: bool,
        now: int,
    ) -> None:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO cloud_user_settings (user_id, auto_clean, show_track_actions, updated_at)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT(user_id) DO UPDATE SET
                    auto_clean = EXCLUDED.auto_clean,
                    show_track_actions = EXCLUDED.show_track_actions,
                    updated_at = EXCLUDED.updated_at
                """,
                user_id,
                1 if auto_clean else 0,
                1 if show_track_actions else 0,
                now,
            )

    async def set_favorite(
        self,
        user_id: int,
        track_key: str,
        added: bool,
        now: int,
    ) -> None:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            if added:
                await conn.execute(
                    """
                    INSERT INTO cloud_favorites (user_id, track_key, created_at)
                    VALUES ($1, $2, $3)
                    ON CONFLICT(user_id, track_key) DO NOTHING
                    """,
                    user_id,
                    track_key,
                    now,
                )
            else:
                await conn.execute(
                    "DELETE FROM cloud_favorites WHERE user_id = $1 AND track_key = $2",
                    user_id,
                    track_key,
                )

    async def upsert_playlist(
        self,
        share_code: str,
        user_id: int,
        name: str,
        created_at: int,
        updated_at: int,
    ) -> None:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO cloud_playlists (share_code, user_id, name, created_at, updated_at)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT(share_code) DO UPDATE SET
                    name = EXCLUDED.name,
                    updated_at = EXCLUDED.updated_at
                """,
                share_code,
                user_id,
                name,
                created_at,
                updated_at,
            )

    async def delete_playlist(self, share_code: str, user_id: int) -> None:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM cloud_playlist_tracks WHERE share_code = $1",
                share_code,
            )
            await conn.execute(
                "DELETE FROM cloud_playlists WHERE share_code = $1 AND user_id = $2",
                share_code,
                user_id,
            )

    async def set_playlist_track(
        self,
        share_code: str,
        track_key: str,
        added: bool,
        position: int,
        now: int,
    ) -> None:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            if added:
                await conn.execute(
                    """
                    INSERT INTO cloud_playlist_tracks (share_code, track_key, position, added_at)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT(share_code, track_key) DO UPDATE SET
                        position = EXCLUDED.position
                    """,
                    share_code,
                    track_key,
                    position,
                    now,
                )
            else:
                await conn.execute(
                    "DELETE FROM cloud_playlist_tracks WHERE share_code = $1 AND track_key = $2",
                    share_code,
                    track_key,
                )
            await conn.execute(
                "UPDATE cloud_playlists SET updated_at = $1 WHERE share_code = $2",
                now,
                share_code,
            )

    async def record_download(
        self,
        user_id: int,
        track_key: str,
        quality: int,
        now: int,
    ) -> None:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO cloud_downloads (user_id, track_key, quality, created_at)
                VALUES ($1, $2, $3, $4)
                """,
                user_id,
                track_key,
                quality,
                now,
            )

    async def set_kv(self, key: str, value: str, now: int) -> None:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO cloud_kv (key, value, updated_at)
                VALUES ($1, $2, $3)
                ON CONFLICT(key) DO UPDATE SET
                    value = EXCLUDED.value,
                    updated_at = EXCLUDED.updated_at
                """,
                key,
                value,
                now,
            )

    async def load_hydration_snapshot(
        self, max_cached_tracks: int = 8000
    ) -> dict[str, Any]:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            users = await conn.fetch(
                "SELECT user_id, username, first_name, first_seen_at, last_seen_at, interactions_count FROM cloud_users"
            )
            kv = await conn.fetch("SELECT key, value, updated_at FROM cloud_kv")
            settings = await conn.fetch(
                "SELECT user_id, auto_clean, show_track_actions, updated_at FROM cloud_user_settings"
            )
            audio_cache = await conn.fetch(
                "SELECT track_key, quality, file_id, file_size, created_at FROM cloud_audio_cache ORDER BY created_at DESC LIMIT $1",
                max_cached_tracks,
            )
            audio_fp = await conn.fetch(
                "SELECT fingerprint, quality, file_id, file_size, created_at FROM cloud_audio_fingerprint_cache ORDER BY created_at DESC LIMIT $1",
                max_cached_tracks,
            )
            favs = await conn.fetch(
                "SELECT user_id, track_key, created_at FROM cloud_favorites"
            )
            playlists = await conn.fetch(
                "SELECT share_code, user_id, name, created_at, updated_at FROM cloud_playlists"
            )
            pl_tracks = await conn.fetch(
                "SELECT share_code, track_key, position, added_at FROM cloud_playlist_tracks"
            )
            tracks = await conn.fetch(
                """
                SELECT key, raw_id, provider, title, artist, duration, url,
                       thumbnail_url, album, extra_urls_json, artist_id, genre,
                       play_count, like_count, stream_url, hls_url, stream_codec, updated_at
                FROM cloud_tracks
                ORDER BY updated_at DESC
                LIMIT $1
                """,
                max_cached_tracks,
            )
        return {
            "users": [dict(r) for r in users],
            "kv": [dict(r) for r in kv],
            "user_settings": [dict(r) for r in settings],
            "audio_cache": [dict(r) for r in audio_cache],
            "audio_fp_cache": [dict(r) for r in audio_fp],
            "favorites": [dict(r) for r in favs],
            "playlists": [dict(r) for r in playlists],
            "playlist_tracks": [dict(r) for r in pl_tracks],
            "tracks": [dict(r) for r in tracks],
        }

    async def get_admin_stats(self, now: int) -> AdminStats:
        pool = self._require_pool()
        t0 = time.monotonic()
        day_ago = now - 86400
        week_ago = now - 7 * 86400
        month_ago = now - 30 * 86400
        async with pool.acquire() as conn:
            u = await conn.fetchrow(
                """
                SELECT
                    COUNT(*) AS total_users,
                    COUNT(*) FILTER (WHERE first_seen_at >= $1) AS new_24h,
                    COUNT(*) FILTER (WHERE first_seen_at >= $2) AS new_7d,
                    COUNT(*) FILTER (WHERE last_seen_at >= $1) AS act_24h,
                    COUNT(*) FILTER (WHERE last_seen_at >= $2) AS act_7d,
                    COUNT(*) FILTER (WHERE last_seen_at >= $3) AS act_30d
                FROM cloud_users
                """,
                day_ago,
                week_ago,
                month_ago,
            )
            d = await conn.fetchrow(
                """
                SELECT
                    COUNT(*) AS total_dl,
                    COUNT(*) FILTER (WHERE created_at >= $1) AS dl_24h
                FROM cloud_downloads
                """,
                day_ago,
            )
            cached = await conn.fetchval(
                "SELECT COUNT(DISTINCT track_key) FROM cloud_audio_cache"
            )
            favs = await conn.fetchval("SELECT COUNT(*) FROM cloud_favorites")
            pls = await conn.fetchval("SELECT COUNT(*) FROM cloud_playlists")

        latency_ms = max(1, int(round((time.monotonic() - t0) * 1000)))
        return AdminStats(
            total_users=int((u["total_users"] if u else 0) or 0),
            new_users_24h=int((u["new_24h"] if u else 0) or 0),
            new_users_7d=int((u["new_7d"] if u else 0) or 0),
            active_users_24h=int((u["act_24h"] if u else 0) or 0),
            active_users_7d=int((u["act_7d"] if u else 0) or 0),
            active_users_30d=int((u["act_30d"] if u else 0) or 0),
            total_downloads=int((d["total_dl"] if d else 0) or 0),
            downloads_24h=int((d["dl_24h"] if d else 0) or 0),
            cached_tracks=int(cached or 0),
            favorites_count=int(favs or 0),
            playlists_count=int(pls or 0),
            db_backend=self.backend_name,
            cloud_connected=True,
            cloud_latency_ms=latency_ms,
        )


class TelegramCloudClient(CloudDatabase):
    """Zero-config, 100% free cloud persistence backed by a single pinned Telegram document.

    Uses only the existing BOT_TOKEN + admin chat (or CACHE_CHAT_ID):
    - On startup: reads the pinned gzip-compressed snapshot via bot.get_chat() + download_file().
    - During runtime: debounces dirty writes (20s) and silently updates the SAME pinned message
      in-place via edit_message_media() (zero spam, zero notifications, survives Render wipes).
    """

    backend_name = "Telegram Cloud (авто)"

    def __init__(
        self,
        bot: Bot,
        chat_id: int,
        sync_interval_sec: float = 20.0,
    ) -> None:
        self.bot = bot
        self.chat_id = int(chat_id)
        self.sync_interval_sec = max(1.0, float(sync_interval_sec))
        self._snapshot_provider: Callable[[], Awaitable[dict[str, Any]]] | None = None
        self._local_stats_provider: Callable[[], Awaitable[AdminStats]] | None = None
        self._message_id: int | None = None
        self._initial_snapshot: dict[str, Any] = {}
        self._last_hash: str = ""
        self._last_latency_ms: int | None = None
        self._dirty = False
        self._dirty_event = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._flush_lock = asyncio.Lock()
        self._flusher_task: asyncio.Task[None] | None = None
        self._chat_accessible = False

    def bind_local_providers(
        self,
        snapshot_provider: Callable[[], Awaitable[dict[str, Any]]],
        local_stats_provider: Callable[[], Awaitable[AdminStats]],
    ) -> None:
        """Bind callbacks to export full local SQLite snapshots and read local stats."""
        self._snapshot_provider = snapshot_provider
        self._local_stats_provider = local_stats_provider

    @staticmethod
    def _is_cloud_db_message(msg: Any) -> bool:
        if msg is None:
            return False
        doc = getattr(msg, "document", None)
        if doc is None:
            return False
        caption = str(getattr(msg, "caption", None) or "")
        fname = str(getattr(doc, "file_name", None) or "")
        return TELEGRAM_CLOUD_TAG in caption or fname == TELEGRAM_CLOUD_FILENAME

    async def _discover_and_download_pinned(self) -> dict[str, Any]:
        t0 = time.monotonic()
        chat = await self.bot.get_chat(self.chat_id)
        self._last_latency_ms = max(1, int(round((time.monotonic() - t0) * 1000)))
        self._chat_accessible = True

        pinned = getattr(chat, "pinned_message", None)
        if not self._is_cloud_db_message(pinned):
            return {}

        self._message_id = int(pinned.message_id)
        file_id = str(pinned.document.file_id)
        file_obj = await self.bot.get_file(file_id)
        if not getattr(file_obj, "file_path", None):
            return {}
        buf = await self.bot.download_file(file_obj.file_path)  # type: ignore[arg-type]
        raw_bytes = buf.read() if buf is not None else b""
        if not raw_bytes:
            return {}

        try:
            json_bytes = gzip.decompress(raw_bytes)
        except OSError:
            json_bytes = raw_bytes
        self._last_hash = hashlib.sha256(json_bytes).hexdigest()
        data = json.loads(json_bytes.decode("utf-8"))
        return data if isinstance(data, dict) else {}

    async def init(self) -> None:
        try:
            self._initial_snapshot = await self._discover_and_download_pinned()
            LOGGER.info(
                "Telegram Cloud DB ready (chat=%s, pinned_msg=%s, users=%d)",
                self.chat_id,
                self._message_id,
                len(self._initial_snapshot.get("users") or []),
            )
        except Exception as exc:  # noqa: BLE001
            self._initial_snapshot = {}
            self._chat_accessible = False
            LOGGER.warning(
                "Telegram Cloud initial read deferred (chat=%s): %s. "
                "Will auto-activate as soon as admin opens the bot.",
                self.chat_id,
                exc,
            )

        self._stop_event.clear()
        if self._flusher_task is None or self._flusher_task.done():
            self._flusher_task = asyncio.create_task(
                self._background_flusher(), name="telegram_cloud_flusher"
            )

    def _mark_dirty(self) -> None:
        self._dirty = True
        self._dirty_event.set()

    async def _background_flusher(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._dirty_event.wait(), timeout=30.0)
            except asyncio.TimeoutError:
                continue
            if self._stop_event.is_set():
                break
            # Coalesce bursts of writes (wait briefly on very first write, else sync_interval_sec)
            delay = 3.0 if self._message_id is None else self.sync_interval_sec
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                break
            except asyncio.TimeoutError:
                pass
            if self._dirty:
                await self.flush_snapshot()

    async def flush_snapshot(self, force: bool = False) -> bool:
        """Compress current local state and silently update the single pinned Telegram message."""
        if self._snapshot_provider is None:
            return False
        async with self._flush_lock:
            if not force and not self._dirty:
                return True
            self._dirty = False
            self._dirty_event.clear()

            try:
                snapshot = await self._snapshot_provider()
                json_bytes = json.dumps(
                    snapshot, ensure_ascii=False, separators=(",", ":")
                ).encode("utf-8")
                digest = hashlib.sha256(json_bytes).hexdigest()
                if not force and digest == self._last_hash and self._message_id is not None:
                    return True

                gz_bytes = gzip.compress(json_bytes, compresslevel=6)
                users_cnt = len(snapshot.get("users") or [])
                tracks_cnt = len(snapshot.get("audio_cache") or [])
                caption = (
                    f"☁️ Облачная база бота (не удаляйте это закреплённое сообщение)\n"
                    f"👥 Пользователей: {users_cnt} · 🎵 В кэше: {tracks_cnt}\n"
                    f"{TELEGRAM_CLOUD_TAG}"
                )

                from aiogram.exceptions import TelegramBadRequest
                from aiogram.types import BufferedInputFile, InputMediaDocument

                t0 = time.monotonic()

                # Try re-discovering existing pinned message if we don't have its ID yet
                if self._message_id is None:
                    try:
                        chat = await self.bot.get_chat(self.chat_id)
                        pinned = getattr(chat, "pinned_message", None)
                        if self._is_cloud_db_message(pinned):
                            self._message_id = int(pinned.message_id)
                    except Exception:  # noqa: BLE001
                        pass

                if self._message_id is not None:
                    try:
                        await self.bot.edit_message_media(
                            chat_id=self.chat_id,
                            message_id=self._message_id,
                            media=InputMediaDocument(
                                media=BufferedInputFile(
                                    gz_bytes, filename=TELEGRAM_CLOUD_FILENAME
                                ),
                                caption=caption,
                            ),
                        )
                        self._last_hash = digest
                        self._last_latency_ms = max(
                            1, int(round((time.monotonic() - t0) * 1000))
                        )
                        self._chat_accessible = True
                        return True
                    except TelegramBadRequest as exc:
                        if "message is not modified" in str(exc).lower():
                            self._last_hash = digest
                            self._chat_accessible = True
                            return True
                        LOGGER.info(
                            "Pinned cloud DB message %s unavailable (%s); creating fresh one.",
                            self._message_id,
                            exc,
                        )
                        self._message_id = None

                sent = await self.bot.send_document(
                    chat_id=self.chat_id,
                    document=BufferedInputFile(
                        gz_bytes, filename=TELEGRAM_CLOUD_FILENAME
                    ),
                    caption=caption,
                    disable_notification=True,
                )
                self._message_id = int(sent.message_id)
                try:
                    await self.bot.pin_chat_message(
                        chat_id=self.chat_id,
                        message_id=self._message_id,
                        disable_notification=True,
                    )
                except Exception as pin_exc:  # noqa: BLE001
                    LOGGER.debug("Could not pin cloud DB message: %s", pin_exc)

                self._last_hash = digest
                self._last_latency_ms = max(
                    1, int(round((time.monotonic() - t0) * 1000))
                )
                self._chat_accessible = True
                return True
            except Exception as exc:  # noqa: BLE001
                self._dirty = True
                LOGGER.warning("Telegram Cloud snapshot sync failed: %s", exc)
                return False

    async def close(self) -> None:
        self._stop_event.set()
        self._dirty_event.set()
        if self._flusher_task is not None:
            self._flusher_task.cancel()
            try:
                await self._flusher_task
            except asyncio.CancelledError:
                pass
            self._flusher_task = None
        if self._dirty:
            await self.flush_snapshot(force=True)

    async def ping(self) -> int:
        t0 = time.monotonic()
        await self.bot.get_chat(self.chat_id)
        lat = max(1, int(round((time.monotonic() - t0) * 1000)))
        self._last_latency_ms = lat
        self._chat_accessible = True
        return lat

    async def upsert_user(
        self, user_id: int, username: str | None, first_name: str | None, now: int
    ) -> None:
        _ = (user_id, username, first_name, now)
        self._mark_dirty()

    async def upsert_tracks(self, tracks: list[Track], now: int) -> None:
        _ = (tracks, now)
        self._mark_dirty()

    async def upsert_audio_cache(
        self,
        track_key: str,
        quality: int,
        file_id: str,
        file_size: int,
        now: int,
        fingerprint: str | None = None,
    ) -> None:
        _ = (track_key, quality, file_id, file_size, now, fingerprint)
        self._mark_dirty()

    async def delete_audio_cache(
        self, track_key: str, quality: int, fingerprint: str | None = None
    ) -> None:
        _ = (track_key, quality, fingerprint)
        self._mark_dirty()

    async def lookup_audio_cache(
        self, track_key: str, quality: int, fingerprint: str | None = None
    ) -> str | None:
        # Full snapshot is already hydrated in local L1 SQLite on startup
        _ = (track_key, quality, fingerprint)
        return None

    async def upsert_user_settings(
        self, user_id: int, auto_clean: bool, show_track_actions: bool, now: int
    ) -> None:
        _ = (user_id, auto_clean, show_track_actions, now)
        self._mark_dirty()

    async def set_favorite(
        self, user_id: int, track_key: str, added: bool, now: int
    ) -> None:
        _ = (user_id, track_key, added, now)
        self._mark_dirty()

    async def upsert_playlist(
        self, share_code: str, user_id: int, name: str, created_at: int, updated_at: int
    ) -> None:
        _ = (share_code, user_id, name, created_at, updated_at)
        self._mark_dirty()

    async def delete_playlist(self, share_code: str, user_id: int) -> None:
        _ = (share_code, user_id)
        self._mark_dirty()

    async def set_playlist_track(
        self, share_code: str, track_key: str, added: bool, position: int, now: int
    ) -> None:
        _ = (share_code, track_key, added, position, now)
        self._mark_dirty()

    async def record_download(
        self, user_id: int, track_key: str, quality: int, now: int
    ) -> None:
        _ = (user_id, track_key, quality, now)
        self._mark_dirty()

    async def set_kv(self, key: str, value: str, now: int) -> None:
        _ = (key, value, now)
        self._mark_dirty()

    async def load_hydration_snapshot(
        self, max_cached_tracks: int = 8000
    ) -> dict[str, Any]:
        _ = max_cached_tracks
        return self._initial_snapshot

    async def get_admin_stats(self, now: int) -> AdminStats:
        _ = now
        if not self._chat_accessible:
            try:
                await self.ping()
            except Exception:  # noqa: BLE001
                pass
        if self._message_id is None and self._chat_accessible:
            # First time admin opens /admin -> ensure pinned cloud snapshot is created right away
            await self.flush_snapshot(force=True)

        base = (
            await self._local_stats_provider()
            if self._local_stats_provider is not None
            else AdminStats()
        )
        return AdminStats(
            total_users=base.total_users,
            new_users_24h=base.new_users_24h,
            new_users_7d=base.new_users_7d,
            active_users_24h=base.active_users_24h,
            active_users_7d=base.active_users_7d,
            active_users_30d=base.active_users_30d,
            total_downloads=base.total_downloads,
            downloads_24h=base.downloads_24h,
            cached_tracks=base.cached_tracks,
            favorites_count=base.favorites_count,
            playlists_count=base.playlists_count,
            db_backend=self.backend_name,
            cloud_connected=self._chat_accessible,
            cloud_latency_ms=self._last_latency_ms,
            pending_sync_jobs=1 if self._dirty else 0,
        )


def create_cloud_db(
    settings: Settings,
    http_client: HttpClient,
    bot: Bot | None = None,
) -> CloudDatabase | None:
    """Instantiate CloudDatabase (Turso -> PostgreSQL -> zero-config automatic Telegram Cloud)."""
    if settings.turso_database_url:
        return TursoHttpClient(
            database_url=settings.turso_database_url,
            auth_token=settings.turso_auth_token,
            http_client=http_client,
        )
    if settings.database_url:
        return PostgresCloudClient(database_url=settings.database_url)
    if bot is not None:
        target_chat_id = settings.cache_chat_id or next(iter(settings.admin_ids), 0)
        if target_chat_id:
            return TelegramCloudClient(bot=bot, chat_id=target_chat_id)
    return None
