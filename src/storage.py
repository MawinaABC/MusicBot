"""SQLite L1 persistence + RAM cache + async write-behind Cloud DB sync (Turso / PostgreSQL)."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import sqlite3
import time
from collections import Counter, deque
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.cache import TTLCache
from src.models import (
    ALLOWED_QUALITIES,
    TARGET_QUALITY,
    AdminStats,
    Playlist,
    Track,
    UserSettings,
    UserStats,
    make_track_fingerprint,
)

if TYPE_CHECKING:
    from src.cloud_db import CloudDatabase

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SearchSessionData:
    sid: str
    user_id: int
    query: str
    provider: str
    track_keys: list[str]
    filter_mode: str = "originals"
    allow_batch: bool = False
    source_label: str | None = None


def _serialize_cloud_arg(value: Any) -> Any:
    if isinstance(value, Track):
        return {
            "__track__": True,
            "key": value.key,
            "raw_id": value.raw_id,
            "provider": value.provider,
            "title": value.title,
            "artist": value.artist,
            "duration": value.duration,
            "url": value.url,
            "thumbnail_url": value.thumbnail_url,
            "album": value.album,
            "extra_urls": list(value.extra_urls),
            "artist_id": value.artist_id,
            "genre": value.genre,
            "play_count": value.play_count,
            "like_count": value.like_count,
            "stream_url": value.stream_url,
            "hls_url": value.hls_url,
            "stream_codec": value.stream_codec,
            "is_drm": value.is_drm,
        }
    if isinstance(value, (list, tuple)):
        return [_serialize_cloud_arg(v) for v in value]
    return value


def _deserialize_cloud_arg(value: Any) -> Any:
    if isinstance(value, dict) and value.get("__track__"):
        return Track(
            key=str(value["key"]),
            raw_id=str(value["raw_id"]),
            provider=str(value["provider"]),
            title=str(value["title"]),
            artist=str(value["artist"]),
            duration=int(value.get("duration") or 0),
            url=str(value["url"]),
            thumbnail_url=value.get("thumbnail_url"),
            album=value.get("album"),
            extra_urls=tuple(str(u) for u in (value.get("extra_urls") or []) if u),
            artist_id=value.get("artist_id"),
            genre=value.get("genre"),
            play_count=int(value.get("play_count") or 0),
            like_count=int(value.get("like_count") or 0),
            stream_url=value.get("stream_url"),
            hls_url=value.get("hls_url"),
            stream_codec=value.get("stream_codec"),
            is_drm=bool(value.get("is_drm", False)),
        )
    if isinstance(value, list):
        return [_deserialize_cloud_arg(v) for v in value]
    return value


class Storage:
    """Thread-safe async SQLite L1 + RAM cache with optional persistent Cloud DB sync."""

    def __init__(
        self,
        db_path: Path,
        cloud_db: CloudDatabase | None = None,
        *,
        cloud_reconnect_base_sec: float = 5.0,
        cloud_retry_base_sec: float = 0.5,
        shutdown_flush_timeout_sec: float = 15.0,
    ) -> None:
        self.db_path = db_path
        self.cloud_db = cloud_db
        self._cloud_ready = False
        self._lock = asyncio.Lock()
        self._cloud_connect_lock = asyncio.Lock()
        self._conn: sqlite3.Connection | None = None
        self._cloud_reconnect_base_sec = max(0.01, float(cloud_reconnect_base_sec))
        self._cloud_retry_base_sec = max(0.01, float(cloud_retry_base_sec))
        self._shutdown_flush_timeout_sec = max(1.0, float(shutdown_flush_timeout_sec))

        # Ultra-fast L1 RAM caches (<0.05ms lookups)
        self._track_cache: TTLCache[str, Track] = TTLCache(
            max_entries=1024, ttl_sec=1800.0
        )
        self._audio_cache: TTLCache[tuple[str, int], str] = TTLCache(
            max_entries=2048, ttl_sec=3600.0
        )
        self._fp_cache: TTLCache[tuple[str, int], str] = TTLCache(
            max_entries=2048, ttl_sec=3600.0
        )
        self._settings_cache: TTLCache[int, UserSettings] = TTLCache(
            max_entries=1024, ttl_sec=1800.0
        )

        # Durable write-behind async cloud sync queue (never drops mutations)
        self._sync_deque: deque[tuple[str, tuple[Any, ...]]] = deque()
        self._sync_wakeup = asyncio.Event()
        self._sync_interrupt = asyncio.Event()
        self._sync_idle_event = asyncio.Event()
        self._sync_idle_event.set()
        self._sync_stop_event = asyncio.Event()
        self._sync_in_flight = False
        self._has_offline_writes = False
        self._sync_worker_task: asyncio.Task[None] | None = None
        self._connect_task: asyncio.Task[bool] | None = None

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        conn.execute("PRAGMA cache_size=-16000;")
        return conn

    @staticmethod
    def _ensure_column(
        conn: sqlite3.Connection, table: str, column: str, definition: str
    ) -> None:
        cols = {
            row["name"]
            for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def _init_sync(self) -> None:
        self._conn = self._connect()
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tracks (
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
            );

            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                first_seen_at INTEGER NOT NULL,
                last_seen_at INTEGER NOT NULL,
                interactions_count INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS audio_cache (
                track_key TEXT NOT NULL,
                quality INTEGER NOT NULL,
                file_id TEXT NOT NULL,
                file_size INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                PRIMARY KEY (track_key, quality)
            );

            CREATE TABLE IF NOT EXISTS audio_fingerprint_cache (
                fingerprint TEXT NOT NULL,
                quality INTEGER NOT NULL,
                file_id TEXT NOT NULL,
                file_size INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                PRIMARY KEY (fingerprint, quality)
            );

            CREATE TABLE IF NOT EXISTS audio_fx_cache (
                track_key TEXT NOT NULL,
                fx_name TEXT NOT NULL,
                file_id TEXT NOT NULL,
                file_size INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                PRIMARY KEY (track_key, fx_name)
            );

            CREATE TABLE IF NOT EXISTS user_settings (
                user_id INTEGER PRIMARY KEY,
                quality INTEGER NOT NULL,
                auto_clean INTEGER NOT NULL DEFAULT 1,
                quick_download INTEGER NOT NULL DEFAULT 1,
                show_track_actions INTEGER NOT NULL DEFAULT 1,
                hide_branding INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS cleanup_messages (
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                PRIMARY KEY (chat_id, message_id)
            );

            CREATE TABLE IF NOT EXISTS search_sessions (
                sid TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                query TEXT NOT NULL,
                provider TEXT NOT NULL,
                track_keys_json TEXT NOT NULL,
                filter_mode TEXT NOT NULL DEFAULT 'originals',
                allow_batch INTEGER NOT NULL DEFAULT 0,
                source_label TEXT,
                created_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS favorites (
                user_id INTEGER NOT NULL,
                track_key TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                PRIMARY KEY (user_id, track_key)
            );

            CREATE TABLE IF NOT EXISTS playlists (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                share_code TEXT NOT NULL UNIQUE,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS playlist_tracks (
                playlist_id INTEGER NOT NULL,
                track_key TEXT NOT NULL,
                position INTEGER NOT NULL,
                added_at INTEGER NOT NULL,
                PRIMARY KEY (playlist_id, track_key),
                FOREIGN KEY (playlist_id) REFERENCES playlists(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS download_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                track_key TEXT NOT NULL,
                quality INTEGER NOT NULL,
                created_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS search_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                query TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS kv_store (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS group_settings (
                chat_id INTEGER PRIMARY KEY,
                auto_links INTEGER NOT NULL DEFAULT 1,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS cloud_sync_outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                op TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_audio_cache_created_at
                ON audio_cache (created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_favorites_user_created
                ON favorites (user_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_playlists_user
                ON playlists (user_id, updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_download_history_user_created
                ON download_history (user_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_download_history_track
                ON download_history (track_key);
            CREATE INDEX IF NOT EXISTS idx_search_history_user_created
                ON search_history (user_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_users_last_seen
                ON users (last_seen_at DESC);
            CREATE INDEX IF NOT EXISTS idx_users_first_seen
                ON users (first_seen_at DESC);
            """
        )

        # Safe forward migrations for databases upgraded from v1/v2
        self._ensure_column(self._conn, "tracks", "extra_urls_json", "TEXT NOT NULL DEFAULT '[]'")
        self._ensure_column(self._conn, "tracks", "artist_id", "TEXT")
        self._ensure_column(self._conn, "tracks", "genre", "TEXT")
        self._ensure_column(self._conn, "tracks", "play_count", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column(self._conn, "tracks", "like_count", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column(self._conn, "tracks", "stream_url", "TEXT")
        self._ensure_column(self._conn, "tracks", "hls_url", "TEXT")
        self._ensure_column(self._conn, "tracks", "stream_codec", "TEXT")

        self._ensure_column(self._conn, "user_settings", "auto_clean", "INTEGER NOT NULL DEFAULT 1")
        self._ensure_column(self._conn, "user_settings", "quick_download", "INTEGER NOT NULL DEFAULT 1")
        self._ensure_column(
            self._conn, "user_settings", "show_track_actions", "INTEGER NOT NULL DEFAULT 1"
        )
        self._ensure_column(
            self._conn, "user_settings", "hide_branding", "INTEGER NOT NULL DEFAULT 0"
        )
        self._ensure_column(self._conn, "users", "referred_by", "INTEGER")
        self._ensure_column(self._conn, "users", "source", "TEXT")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_users_referred_by ON users (referred_by)"
        )

        self._ensure_column(self._conn, "cleanup_messages", "user_id", "INTEGER NOT NULL DEFAULT 0")

        self._ensure_column(
            self._conn, "search_sessions", "filter_mode", "TEXT NOT NULL DEFAULT 'originals'"
        )
        self._ensure_column(
            self._conn, "search_sessions", "allow_batch", "INTEGER NOT NULL DEFAULT 0"
        )
        self._ensure_column(self._conn, "search_sessions", "source_label", "TEXT")

        self._conn.commit()

    def _apply_hydration_snapshot_sync(
        self, snapshot: dict[str, Any], *, reconcile_deletions: bool = True
    ) -> dict[str, int]:
        """Hydrate local SQLite L1 from Cloud DB snapshot atomically (idempotent)."""
        conn = self._require_conn()
        counts: dict[str, int] = {}

        with conn:
            users = snapshot.get("users") or []
            if users:
                conn.executemany(
                    """
                    INSERT INTO users
                        (user_id, username, first_name, first_seen_at, last_seen_at,
                         interactions_count, referred_by, source)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        username = COALESCE(excluded.username, users.username),
                        first_name = COALESCE(excluded.first_name, users.first_name),
                        first_seen_at = MIN(users.first_seen_at, excluded.first_seen_at),
                        last_seen_at = MAX(users.last_seen_at, excluded.last_seen_at),
                        interactions_count = MAX(users.interactions_count, excluded.interactions_count),
                        referred_by = COALESCE(users.referred_by, excluded.referred_by),
                        source = COALESCE(users.source, excluded.source)
                    """,
                    [
                        (
                            int(u["user_id"]),
                            u.get("username"),
                            u.get("first_name"),
                            int(u.get("first_seen_at") or 0),
                            int(u.get("last_seen_at") or 0),
                            int(u.get("interactions_count") or 1),
                            int(u["referred_by"]) if u.get("referred_by") is not None else None,
                            u.get("source"),
                        )
                        for u in users
                    ],
                )
            counts["users"] = len(users)

            kv_rows = snapshot.get("kv") or []
            if kv_rows:
                conn.executemany(
                    """
                    INSERT INTO kv_store (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = CASE WHEN excluded.updated_at >= kv_store.updated_at THEN excluded.value ELSE kv_store.value END,
                        updated_at = MAX(kv_store.updated_at, excluded.updated_at)
                    """,
                    [(str(r["key"]), str(r["value"]), int(r.get("updated_at") or 0)) for r in kv_rows],
                )
            counts["kv"] = len(kv_rows)

            settings_rows = snapshot.get("user_settings") or []
            if settings_rows:
                setting_tuples: list[tuple[int, int, int, int, int, int, int]] = []
                for r in settings_rows:
                    q_raw = r.get("quality")
                    q_val = (
                        int(q_raw)
                        if q_raw is not None and int(q_raw) in ALLOWED_QUALITIES
                        else TARGET_QUALITY
                    )
                    setting_tuples.append(
                        (
                            int(r["user_id"]),
                            q_val,
                            int(r.get("auto_clean") if r.get("auto_clean") is not None else 1),
                            int(r.get("quick_download") if r.get("quick_download") is not None else 1),
                            int(r.get("show_track_actions") if r.get("show_track_actions") is not None else 1),
                            int(r.get("hide_branding") if r.get("hide_branding") is not None else 0),
                            int(r.get("updated_at") or 0),
                        )
                    )
                conn.executemany(
                    """
                    INSERT INTO user_settings
                        (user_id, quality, auto_clean, quick_download, show_track_actions, hide_branding, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        quality = CASE WHEN excluded.updated_at >= user_settings.updated_at THEN excluded.quality ELSE user_settings.quality END,
                        auto_clean = CASE WHEN excluded.updated_at >= user_settings.updated_at THEN excluded.auto_clean ELSE user_settings.auto_clean END,
                        quick_download = CASE WHEN excluded.updated_at >= user_settings.updated_at THEN excluded.quick_download ELSE user_settings.quick_download END,
                        show_track_actions = CASE WHEN excluded.updated_at >= user_settings.updated_at THEN excluded.show_track_actions ELSE user_settings.show_track_actions END,
                        hide_branding = CASE WHEN excluded.updated_at >= user_settings.updated_at THEN excluded.hide_branding ELSE user_settings.hide_branding END,
                        updated_at = MAX(user_settings.updated_at, excluded.updated_at)
                    """,
                    setting_tuples,
                )
            counts["settings"] = len(settings_rows)

            tracks_rows = snapshot.get("tracks") or []
            if tracks_rows:
                conn.executemany(
                    """
                    INSERT INTO tracks (
                        key, raw_id, provider, title, artist, duration, url,
                        thumbnail_url, album, extra_urls_json, artist_id, genre,
                        play_count, like_count, stream_url, hls_url, stream_codec, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        title = excluded.title,
                        artist = excluded.artist,
                        duration = CASE WHEN excluded.duration > 0 THEN excluded.duration ELSE tracks.duration END,
                        url = excluded.url,
                        thumbnail_url = COALESCE(excluded.thumbnail_url, tracks.thumbnail_url),
                        album = COALESCE(excluded.album, tracks.album),
                        artist_id = COALESCE(excluded.artist_id, tracks.artist_id),
                        genre = COALESCE(excluded.genre, tracks.genre),
                        play_count = MAX(tracks.play_count, excluded.play_count),
                        like_count = MAX(tracks.like_count, excluded.like_count),
                        stream_url = COALESCE(excluded.stream_url, tracks.stream_url),
                        hls_url = COALESCE(excluded.hls_url, tracks.hls_url),
                        stream_codec = COALESCE(excluded.stream_codec, tracks.stream_codec),
                        updated_at = MAX(tracks.updated_at, excluded.updated_at)
                    """,
                    [
                        (
                            str(t["key"]),
                            str(t["raw_id"]),
                            str(t["provider"]),
                            str(t["title"]),
                            str(t["artist"]),
                            int(t.get("duration") or 0),
                            str(t["url"]),
                            t.get("thumbnail_url"),
                            t.get("album"),
                            str(t.get("extra_urls_json") or "[]"),
                            t.get("artist_id"),
                            t.get("genre"),
                            int(t.get("play_count") or 0),
                            int(t.get("like_count") or 0),
                            t.get("stream_url"),
                            t.get("hls_url"),
                            t.get("stream_codec"),
                            int(t.get("updated_at") or 0),
                        )
                        for t in tracks_rows
                    ],
                )
            counts["tracks"] = len(tracks_rows)

            ac_rows = snapshot.get("audio_cache") or []
            if ac_rows:
                conn.executemany(
                    """
                    INSERT INTO audio_cache (track_key, quality, file_id, file_size, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(track_key, quality) DO UPDATE SET
                        file_id = CASE WHEN excluded.created_at >= audio_cache.created_at THEN excluded.file_id ELSE audio_cache.file_id END,
                        file_size = CASE WHEN excluded.created_at >= audio_cache.created_at THEN excluded.file_size ELSE audio_cache.file_size END,
                        created_at = MAX(audio_cache.created_at, excluded.created_at)
                    """,
                    [
                        (
                            str(r["track_key"]),
                            int(r["quality"]),
                            str(r["file_id"]),
                            int(r.get("file_size") or 0),
                            int(r.get("created_at") or 0),
                        )
                        for r in ac_rows
                    ],
                )
            counts["audio_cache"] = len(ac_rows)

            fp_rows = snapshot.get("audio_fp_cache") or []
            if fp_rows:
                conn.executemany(
                    """
                    INSERT INTO audio_fingerprint_cache (fingerprint, quality, file_id, file_size, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(fingerprint, quality) DO UPDATE SET
                        file_id = CASE WHEN excluded.created_at >= audio_fingerprint_cache.created_at THEN excluded.file_id ELSE audio_fingerprint_cache.file_id END,
                        file_size = CASE WHEN excluded.created_at >= audio_fingerprint_cache.created_at THEN excluded.file_size ELSE audio_fingerprint_cache.file_size END,
                        created_at = MAX(audio_fingerprint_cache.created_at, excluded.created_at)
                    """,
                    [
                        (
                            str(r["fingerprint"]),
                            int(r["quality"]),
                            str(r["file_id"]),
                            int(r.get("file_size") or 0),
                            int(r.get("created_at") or 0),
                        )
                        for r in fp_rows
                    ],
                )
            counts["audio_fp_cache"] = len(fp_rows)

            fx_rows = snapshot.get("audio_fx_cache") or []
            if fx_rows:
                conn.executemany(
                    """
                    INSERT INTO audio_fx_cache (track_key, fx_name, file_id, file_size, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(track_key, fx_name) DO UPDATE SET
                        file_id = CASE WHEN excluded.created_at >= audio_fx_cache.created_at THEN excluded.file_id ELSE audio_fx_cache.file_id END,
                        file_size = CASE WHEN excluded.created_at >= audio_fx_cache.created_at THEN excluded.file_size ELSE audio_fx_cache.file_size END,
                        created_at = MAX(audio_fx_cache.created_at, excluded.created_at)
                    """,
                    [
                        (
                            str(r["track_key"]),
                            str(r["fx_name"]),
                            str(r["file_id"]),
                            int(r.get("file_size") or 0),
                            int(r.get("created_at") or 0),
                        )
                        for r in fx_rows
                    ],
                )
            counts["audio_fx_cache"] = len(fx_rows)

            gs_rows = snapshot.get("group_settings") or []
            if gs_rows:
                conn.executemany(
                    """
                    INSERT INTO group_settings (chat_id, auto_links, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(chat_id) DO UPDATE SET
                        auto_links = CASE WHEN excluded.updated_at >= group_settings.updated_at THEN excluded.auto_links ELSE group_settings.auto_links END,
                        updated_at = MAX(group_settings.updated_at, excluded.updated_at)
                    """,
                    [
                        (
                            int(r["chat_id"]),
                            int(r.get("auto_links") if r.get("auto_links") is not None else 1),
                            int(r.get("updated_at") or 0),
                        )
                        for r in gs_rows
                    ],
                )
            counts["group_settings"] = len(gs_rows)

            if "favorites" in snapshot:
                fav_rows = snapshot.get("favorites") or []
                if reconcile_deletions:
                    conn.execute("DELETE FROM favorites")
                if fav_rows:
                    conn.executemany(
                        """
                        INSERT INTO favorites (user_id, track_key, created_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(user_id, track_key) DO UPDATE SET
                            created_at = MAX(favorites.created_at, excluded.created_at)
                        """,
                        [
                            (int(r["user_id"]), str(r["track_key"]), int(r.get("created_at") or 0))
                            for r in fav_rows
                        ],
                    )
                counts["favorites"] = len(fav_rows)
            else:
                counts["favorites"] = 0

            share_to_id: dict[str, int] = {}
            if "playlists" in snapshot:
                pl_rows = snapshot.get("playlists") or []
                cloud_codes = {str(pl["share_code"]).strip().lower() for pl in pl_rows}
                if reconcile_deletions:
                    stale_ids = [
                        (int(r["id"]),)
                        for r in conn.execute("SELECT id, share_code FROM playlists").fetchall()
                        if str(r["share_code"]).strip().lower() not in cloud_codes
                    ]
                    if stale_ids:
                        conn.executemany("DELETE FROM playlists WHERE id = ?", stale_ids)
                for pl in pl_rows:
                    sc = str(pl["share_code"]).strip().lower()
                    conn.execute(
                        """
                        INSERT INTO playlists (share_code, user_id, name, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(share_code) DO UPDATE SET
                            name = CASE WHEN excluded.updated_at >= playlists.updated_at THEN excluded.name ELSE playlists.name END,
                            updated_at = MAX(playlists.updated_at, excluded.updated_at)
                        """,
                        (
                            sc,
                            int(pl["user_id"]),
                            str(pl["name"]),
                            int(pl.get("created_at") or 0),
                            int(pl.get("updated_at") or 0),
                        ),
                    )
                    row = conn.execute(
                        "SELECT id FROM playlists WHERE share_code = ?", (sc,)
                    ).fetchone()
                    if row:
                        share_to_id[sc] = int(row["id"])
                counts["playlists"] = len(pl_rows)
            else:
                for row in conn.execute("SELECT id, share_code FROM playlists").fetchall():
                    share_to_id[str(row["share_code"]).strip().lower()] = int(row["id"])
                counts["playlists"] = 0

            if "playlist_tracks" in snapshot:
                plt_rows = snapshot.get("playlist_tracks") or []
                if reconcile_deletions:
                    conn.execute("DELETE FROM playlist_tracks")
                plt_inserts: list[tuple[int, str, int, int]] = []
                for item in plt_rows:
                    sc = str(item["share_code"]).strip().lower()
                    pid = share_to_id.get(sc)
                    if pid is not None:
                        plt_inserts.append(
                            (
                                pid,
                                str(item["track_key"]),
                                int(item.get("position") or 0),
                                int(item.get("added_at") or 0),
                            )
                        )
                if plt_inserts:
                    conn.executemany(
                        """
                        INSERT INTO playlist_tracks (playlist_id, track_key, position, added_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(playlist_id, track_key) DO UPDATE SET
                            position = excluded.position,
                            added_at = MAX(playlist_tracks.added_at, excluded.added_at)
                        """,
                        plt_inserts,
                    )
                counts["playlist_tracks"] = len(plt_inserts)
            else:
                counts["playlist_tracks"] = 0

            dl_rows = snapshot.get("downloads") or []
            if dl_rows:
                local_counts: Counter[tuple[int, str, int, int]] = Counter(
                    (
                        int(r["user_id"]),
                        str(r["track_key"]),
                        int(r["quality"]),
                        int(r["created_at"]),
                    )
                    for r in conn.execute(
                        "SELECT user_id, track_key, quality, created_at FROM download_history"
                    ).fetchall()
                )
                cloud_counts: Counter[tuple[int, str, int, int]] = Counter(
                    (
                        int(r["user_id"]),
                        str(r["track_key"]),
                        int(r.get("quality") or TARGET_QUALITY),
                        int(r.get("created_at") or 0),
                    )
                    for r in dl_rows
                )
                to_insert: list[tuple[int, str, int, int]] = []
                for dl_key, c_cnt in cloud_counts.items():
                    diff = c_cnt - local_counts.get(dl_key, 0)
                    if diff > 0:
                        to_insert.extend([dl_key] * diff)
                if to_insert:
                    conn.executemany(
                        """
                        INSERT INTO download_history (user_id, track_key, quality, created_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        to_insert,
                    )
            counts["downloads"] = len(dl_rows)

            sh_rows = snapshot.get("search_history") or []
            if sh_rows:
                existing_sh: dict[tuple[int, str], tuple[int, int]] = {}
                for row in conn.execute(
                    "SELECT id, user_id, query, created_at FROM search_history"
                ).fetchall():
                    existing_sh[(int(row["user_id"]), str(row["query"]).lower())] = (
                        int(row["id"]),
                        int(row["created_at"]),
                    )
                touched_users: set[int] = set()
                for r in sh_rows:
                    uid = int(r["user_id"])
                    q = " ".join(str(r.get("query") or "").strip().split())[:120]
                    ts = int(r.get("created_at") or 0)
                    if not uid or len(q) < 2:
                        continue
                    sh_key = (uid, q.lower())
                    prev = existing_sh.get(sh_key)
                    if prev is None:
                        cur = conn.execute(
                            "INSERT INTO search_history (user_id, query, created_at) VALUES (?, ?, ?)",
                            (uid, q, ts),
                        )
                        existing_sh[sh_key] = (int(cur.lastrowid or 0), ts)
                        touched_users.add(uid)
                    elif ts > prev[1]:
                        conn.execute(
                            "UPDATE search_history SET query = ?, created_at = ? WHERE id = ?",
                            (q, ts, prev[0]),
                        )
                        existing_sh[sh_key] = (prev[0], ts)
                        touched_users.add(uid)
                for uid in touched_users:
                    conn.execute(
                        """
                        DELETE FROM search_history
                        WHERE user_id = ? AND id NOT IN (
                            SELECT id FROM search_history
                            WHERE user_id = ?
                            ORDER BY created_at DESC
                            LIMIT 12
                        )
                        """,
                        (uid, uid),
                    )
            counts["search_history"] = len(sh_rows)

        return counts

    def _export_cloud_snapshot_sync(self, max_cached_tracks: int = 8000) -> dict[str, Any]:
        """Export full persistent state from local SQLite for Telegram Cloud snapshot sync."""
        conn = self._require_conn()
        users = [
            dict(r)
            for r in conn.execute(
                "SELECT user_id, username, first_name, first_seen_at, last_seen_at, interactions_count, referred_by, source FROM users"
            ).fetchall()
        ]
        kv = [
            dict(r)
            for r in conn.execute("SELECT key, value, updated_at FROM kv_store").fetchall()
        ]
        user_settings = [
            dict(r)
            for r in conn.execute(
                "SELECT user_id, quality, auto_clean, quick_download, show_track_actions, hide_branding, updated_at FROM user_settings"
            ).fetchall()
        ]
        audio_cache = [
            dict(r)
            for r in conn.execute(
                "SELECT track_key, quality, file_id, file_size, created_at FROM audio_cache ORDER BY created_at DESC LIMIT ?",
                (max_cached_tracks,),
            ).fetchall()
        ]
        audio_fp_cache = [
            dict(r)
            for r in conn.execute(
                "SELECT fingerprint, quality, file_id, file_size, created_at FROM audio_fingerprint_cache ORDER BY created_at DESC LIMIT ?",
                (max_cached_tracks,),
            ).fetchall()
        ]
        audio_fx_cache = [
            dict(r)
            for r in conn.execute(
                "SELECT track_key, fx_name, file_id, file_size, created_at FROM audio_fx_cache ORDER BY created_at DESC LIMIT ?",
                (max_cached_tracks,),
            ).fetchall()
        ]
        favorites = [
            dict(r)
            for r in conn.execute(
                "SELECT user_id, track_key, created_at FROM favorites"
            ).fetchall()
        ]
        playlists = [
            dict(r)
            for r in conn.execute(
                "SELECT share_code, user_id, name, created_at, updated_at FROM playlists"
            ).fetchall()
        ]
        playlist_tracks = [
            dict(r)
            for r in conn.execute(
                """
                SELECT p.share_code, pt.track_key, pt.position, pt.added_at
                FROM playlist_tracks pt
                JOIN playlists p ON p.id = pt.playlist_id
                """
            ).fetchall()
        ]
        downloads = [
            dict(r)
            for r in conn.execute(
                """
                SELECT user_id, track_key, quality, created_at
                FROM download_history
                ORDER BY created_at DESC
                LIMIT 50000
                """
            ).fetchall()
        ]
        search_history = [
            dict(r)
            for r in conn.execute(
                """
                SELECT user_id, query, created_at
                FROM search_history
                ORDER BY created_at DESC
                LIMIT 20000
                """
            ).fetchall()
        ]
        group_settings = [
            dict(r)
            for r in conn.execute(
                "SELECT chat_id, auto_links, updated_at FROM group_settings"
            ).fetchall()
        ]
        # Unconditionally include all tracks referenced by favorites and playlists,
        # plus up to max_cached_tracks recent cached/downloaded tracks.
        tracks = [
            dict(r)
            for r in conn.execute(
                """
                SELECT key, raw_id, provider, title, artist, duration, url,
                       thumbnail_url, album, extra_urls_json, artist_id, genre,
                       play_count, like_count, stream_url, hls_url, stream_codec, updated_at
                FROM tracks
                WHERE key IN (SELECT track_key FROM favorites)
                   OR key IN (SELECT track_key FROM playlist_tracks)
                UNION ALL
                SELECT key, raw_id, provider, title, artist, duration, url,
                       thumbnail_url, album, extra_urls_json, artist_id, genre,
                       play_count, like_count, stream_url, hls_url, stream_codec, updated_at
                FROM (
                    SELECT key, raw_id, provider, title, artist, duration, url,
                           thumbnail_url, album, extra_urls_json, artist_id, genre,
                           play_count, like_count, stream_url, hls_url, stream_codec, updated_at
                    FROM tracks
                    WHERE (key IN (SELECT track_key FROM audio_cache)
                        OR key IN (SELECT track_key FROM audio_fx_cache)
                        OR key IN (SELECT track_key FROM download_history))
                      AND key NOT IN (SELECT track_key FROM favorites)
                      AND key NOT IN (SELECT track_key FROM playlist_tracks)
                    ORDER BY updated_at DESC
                    LIMIT ?
                ) AS recent_tracks
                """,
                (max_cached_tracks,),
            ).fetchall()
        ]
        return {
            "version": 2,
            "users": users,
            "kv": kv,
            "user_settings": user_settings,
            "audio_cache": audio_cache,
            "audio_fp_cache": audio_fp_cache,
            "audio_fx_cache": audio_fx_cache,
            "favorites": favorites,
            "playlists": playlists,
            "playlist_tracks": playlist_tracks,
            "downloads": downloads,
            "search_history": search_history,
            "group_settings": group_settings,
            "tracks": tracks,
        }

    async def export_cloud_snapshot(self, max_cached_tracks: int = 8000) -> dict[str, Any]:
        async with self._lock:
            return await asyncio.to_thread(
                self._export_cloud_snapshot_sync, max_cached_tracks
            )

    def _save_outbox_sync(self, items: list[tuple[str, tuple[Any, ...]]]) -> None:
        conn = self._require_conn()
        now = int(time.time())
        with conn:
            conn.execute("DELETE FROM cloud_sync_outbox")
            if items:
                conn.executemany(
                    "INSERT INTO cloud_sync_outbox (op, payload_json, created_at) VALUES (?, ?, ?)",
                    [
                        (op, json.dumps(_serialize_cloud_arg(list(args)), ensure_ascii=False), now)
                        for op, args in items
                    ],
                )

    def _pop_outbox_sync(self) -> list[tuple[str, tuple[Any, ...]]]:
        conn = self._require_conn()
        rows = conn.execute(
            "SELECT id, op, payload_json FROM cloud_sync_outbox ORDER BY id ASC"
        ).fetchall()
        if not rows:
            return []
        loaded: list[tuple[str, tuple[Any, ...]]] = []
        for row in rows:
            try:
                raw_args = json.loads(str(row["payload_json"]))
                args = tuple(_deserialize_cloud_arg(raw_args))
                loaded.append((str(row["op"]), args))
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Skipping corrupt outbox row %s: %s", row["id"], exc)
        with conn:
            conn.execute("DELETE FROM cloud_sync_outbox")
        return loaded

    def _clear_ram_caches(self) -> None:
        self._track_cache.clear()
        self._audio_cache.clear()
        self._fp_cache.clear()
        self._settings_cache.clear()

    def _enqueue_cloud(self, op: str, *args: Any) -> None:
        if self.cloud_db is None:
            return
        if not self._cloud_ready:
            self._has_offline_writes = True
        self._sync_deque.append((op, args))
        self._sync_idle_event.clear()
        self._sync_wakeup.set()

    async def _execute_cloud_job(self, op: str, args: tuple[Any, ...]) -> None:
        assert self.cloud_db is not None
        if op == "upsert_user":
            user_id, username, first_name, now = args
            await self.cloud_db.upsert_user(user_id, username, first_name, now)
        elif op == "user_attribution":
            user_id, referred_by, source, username, first_name, now = args
            await self.cloud_db.upsert_user_attribution(
                user_id, referred_by, source, username, first_name, now
            )
        elif op == "save_audio_cache":
            track_key, quality, file_id, file_size, now, track = args
            if track is not None:
                await self.cloud_db.upsert_tracks([track], now)
            fp = (
                make_track_fingerprint(track.artist, track.title, track.duration)
                if track is not None
                else None
            )
            await self.cloud_db.upsert_audio_cache(
                track_key, quality, file_id, file_size, now, fingerprint=fp
            )
        elif op == "delete_audio_cache":
            track_key, quality, fp = args
            await self.cloud_db.delete_audio_cache(track_key, quality, fingerprint=fp)
        elif op == "save_audio_fx_cache":
            track_key, fx_name, file_id, file_size, now, track = args
            if track is not None:
                await self.cloud_db.upsert_tracks([track], now)
            await self.cloud_db.upsert_audio_fx_cache(
                track_key, fx_name, file_id, file_size, now
            )
        elif op == "delete_audio_fx_cache":
            track_key, fx_name = args
            await self.cloud_db.delete_audio_fx_cache(track_key, fx_name)
        elif op == "user_settings":
            if len(args) >= 7:
                user_id, auto_clean, show_track_actions, now, quality, quick_download, hide_branding = args[:7]
                try:
                    await self.cloud_db.upsert_user_settings(
                        user_id,
                        auto_clean,
                        show_track_actions,
                        now,
                        quality=quality,
                        quick_download=quick_download,
                        hide_branding=hide_branding,
                    )
                except TypeError:
                    await self.cloud_db.upsert_user_settings(
                        user_id, auto_clean, show_track_actions, now
                    )
            else:
                user_id, auto_clean, show_track_actions, now = args[:4]
                await self.cloud_db.upsert_user_settings(
                    user_id, auto_clean, show_track_actions, now
                )
        elif op == "favorite":
            user_id, track_key, added, now, track = args
            if added and track is not None:
                await self.cloud_db.upsert_tracks([track], now)
            await self.cloud_db.set_favorite(user_id, track_key, added, now)
        elif op == "upsert_playlist":
            share_code, user_id, name, created_at, updated_at = args
            await self.cloud_db.upsert_playlist(
                share_code, user_id, name, created_at, updated_at
            )
        elif op == "delete_playlist":
            share_code, user_id = args
            await self.cloud_db.delete_playlist(share_code, user_id)
        elif op == "playlist_track":
            share_code, track_key, added, position, now, track = args
            if added and track is not None:
                await self.cloud_db.upsert_tracks([track], now)
            await self.cloud_db.set_playlist_track(
                share_code, track_key, added, position, now
            )
        elif op == "record_download":
            user_id, track_key, quality, now = args
            await self.cloud_db.record_download(user_id, track_key, quality, now)
        elif op == "record_search_query":
            user_id, query, now = args
            await self.cloud_db.record_search_query(user_id, query, now)
        elif op == "group_settings":
            chat_id, auto_links, now = args
            await self.cloud_db.upsert_group_settings(chat_id, auto_links, now)
        elif op == "set_kv":
            key, value, now = args
            await self.cloud_db.set_kv(key, value, now)
        elif op == "sync_tracks":
            tracks, now = args
            await self.cloud_db.upsert_tracks(tracks, now)

    async def _try_connect_cloud(self) -> bool:
        if self.cloud_db is None:
            return False
        async with self._cloud_connect_lock:
            if self._cloud_ready:
                return True
            try:
                await self.cloud_db.init()
                snapshot = await self.cloud_db.load_hydration_snapshot()
                if snapshot:
                    reconcile = not self._has_offline_writes and len(self._sync_deque) == 0
                    async with self._lock:
                        counts = await asyncio.to_thread(
                            self._apply_hydration_snapshot_sync,
                            snapshot,
                            reconcile_deletions=reconcile,
                        )
                    self._clear_ram_caches()
                else:
                    counts = {}
                self._cloud_ready = True
                if self._sync_deque:
                    self._sync_wakeup.set()
                LOGGER.info(
                    "Hydrated local L1 SQLite from %s: %s",
                    self.cloud_db.backend_name,
                    counts,
                )
                return True
            except Exception as exc:  # noqa: BLE001
                self._cloud_ready = False
                LOGGER.warning(
                    "Cloud DB (%s) init/connect failed; continuing on local SQLite: %s",
                    self.cloud_db.backend_name,
                    exc,
                )
                return False

    async def _cloud_sync_loop(self) -> None:
        reconnect_failures = 0
        op_failures = 0

        while not self._sync_stop_event.is_set():
            if not self._cloud_ready:
                delay = min(
                    self._cloud_reconnect_base_sec * (2 ** min(reconnect_failures, 4)),
                    60.0,
                )
                self._sync_interrupt.clear()
                try:
                    await asyncio.wait_for(self._sync_interrupt.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
                if self._sync_stop_event.is_set():
                    break
                ok = await self._try_connect_cloud()
                if ok:
                    reconnect_failures = 0
                    op_failures = 0
                else:
                    reconnect_failures += 1
                continue

            if not self._sync_deque:
                self._sync_idle_event.set()
                if self._sync_stop_event.is_set():
                    break
                self._sync_wakeup.clear()
                if not self._sync_deque and not self._sync_stop_event.is_set():
                    await self._sync_wakeup.wait()
                continue

            op, args = self._sync_deque[0]
            self._sync_in_flight = True
            failed = False
            try:
                await self._execute_cloud_job(op, args)
                self._sync_deque.popleft()
                op_failures = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                failed = True
                op_failures += 1
                if op_failures == 1 or op_failures % 5 == 0:
                    LOGGER.warning(
                        "Cloud sync op %s failed (attempt %d; keeping in queue): %s",
                        op,
                        op_failures,
                        exc,
                    )
            finally:
                self._sync_in_flight = False
                if not self._sync_deque:
                    self._sync_idle_event.set()

            if failed and not self._sync_stop_event.is_set():
                backoff = min(
                    self._cloud_retry_base_sec * (2 ** min(op_failures - 1, 6)),
                    30.0,
                )
                self._sync_interrupt.clear()
                try:
                    await asyncio.wait_for(self._sync_interrupt.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass

    async def flush_cloud_sync(
        self, timeout_sec: float = 5.0, *, force_snapshot: bool = True
    ) -> bool:
        """Wait for all queued background cloud sync jobs (and snapshot upload) to finish."""
        if self.cloud_db is None:
            return False
        deadline = time.monotonic() + max(0.1, float(timeout_sec))

        if not self._cloud_ready:
            rem = max(0.1, deadline - time.monotonic())
            try:
                ok = await asyncio.wait_for(self._try_connect_cloud(), timeout=rem)
            except asyncio.TimeoutError:
                return False
            if not ok:
                return False

        self._sync_wakeup.set()
        self._sync_interrupt.set()

        if self._sync_deque or self._sync_in_flight:
            rem = max(0.05, deadline - time.monotonic())
            try:
                await asyncio.wait_for(self._sync_idle_event.wait(), timeout=rem)
            except asyncio.TimeoutError:
                return False
            if self._sync_deque or self._sync_in_flight:
                return False

        flush_fn = getattr(self.cloud_db, "flush_snapshot", None)
        if callable(flush_fn):
            rem = max(0.1, deadline - time.monotonic())
            try:
                return bool(
                    await asyncio.wait_for(
                        flush_fn(force=force_snapshot), timeout=rem
                    )
                )
            except asyncio.TimeoutError:
                return False
        return True

    @property
    def is_cloud_connected(self) -> bool:
        return bool(self.cloud_db is not None and self._cloud_ready)

    @property
    def pending_sync_jobs(self) -> int:
        return len(self._sync_deque) + (1 if self._sync_in_flight else 0)

    async def init(self, *, cloud_init_wait_sec: float | None = None) -> None:
        async with self._lock:
            await asyncio.to_thread(self._init_sync)
            persisted_outbox = (
                await asyncio.to_thread(self._pop_outbox_sync)
                if self.cloud_db is not None
                else []
            )

        if persisted_outbox:
            self._sync_deque.extend(persisted_outbox)
            self._has_offline_writes = True
            self._sync_idle_event.clear()

        if self.cloud_db is not None:
            bind_fn = getattr(self.cloud_db, "bind_local_providers", None)
            if callable(bind_fn):
                async def _local_stats() -> AdminStats:
                    async with self._lock:
                        return await asyncio.to_thread(
                            self._get_local_admin_stats_sync, int(time.time())
                        )

                bind_fn(self.export_cloud_snapshot, _local_stats)

            self._sync_stop_event.clear()
            if cloud_init_wait_sec is None:
                await self._try_connect_cloud()
            else:
                self._connect_task = asyncio.create_task(
                    self._try_connect_cloud(), name="cloud_initial_connect"
                )
                done, _pending = await asyncio.wait(
                    {self._connect_task}, timeout=max(0.0, float(cloud_init_wait_sec))
                )
                if not done:
                    LOGGER.info(
                        "Cloud DB (%s) initial hydration continuing in background so HTTP server binds immediately.",
                        self.cloud_db.backend_name,
                    )
            if self._sync_worker_task is None or self._sync_worker_task.done():
                self._sync_worker_task = asyncio.create_task(
                    self._cloud_sync_loop(), name="cloud_sync_worker"
                )

    async def close(self) -> None:
        if self._connect_task is not None and not self._connect_task.done():
            self._connect_task.cancel()
            try:
                await self._connect_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._connect_task = None

        if self._sync_worker_task is not None:
            has_snapshot = callable(getattr(self.cloud_db, "flush_snapshot", None))
            if self._cloud_ready and (
                self._sync_deque or self._sync_in_flight or has_snapshot
            ):
                await self.flush_cloud_sync(
                    timeout_sec=self._shutdown_flush_timeout_sec,
                    force_snapshot=False,
                )

            self._sync_stop_event.set()
            self._sync_wakeup.set()
            self._sync_interrupt.set()
            try:
                await asyncio.wait_for(self._sync_worker_task, timeout=3.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._sync_worker_task.cancel()
                try:
                    await self._sync_worker_task
                except asyncio.CancelledError:
                    pass
            self._sync_worker_task = None

        if self.cloud_db is not None:
            try:
                await self.cloud_db.close()
            except Exception as exc:  # noqa: BLE001
                LOGGER.debug("Cloud DB close error: %s", exc)
            self._cloud_ready = False

        async with self._lock:
            if self._conn is not None:
                if self._sync_deque and self.cloud_db is not None and not callable(
                    getattr(self.cloud_db, "flush_snapshot", None)
                ):
                    try:
                        await asyncio.to_thread(
                            self._save_outbox_sync, list(self._sync_deque)
                        )
                    except Exception as exc:  # noqa: BLE001
                        LOGGER.warning("Failed to persist cloud sync outbox on close: %s", exc)
                await asyncio.to_thread(self._conn.close)
                self._conn = None

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("Storage.init() must be called before using Storage.")
        return self._conn

    @staticmethod
    def _row_to_track(row: sqlite3.Row) -> Track:
        keys = set(row.keys())
        raw_extra = row["extra_urls_json"] if "extra_urls_json" in keys else "[]"
        try:
            extra_urls = tuple(str(u) for u in json.loads(raw_extra or "[]") if u)
        except Exception:  # noqa: BLE001
            extra_urls = ()
        return Track(
            key=row["key"],
            raw_id=row["raw_id"],
            provider=row["provider"],
            title=row["title"],
            artist=row["artist"],
            duration=int(row["duration"]),
            url=row["url"],
            thumbnail_url=row["thumbnail_url"],
            album=row["album"],
            extra_urls=extra_urls,
            artist_id=row["artist_id"] if "artist_id" in keys else None,
            genre=row["genre"] if "genre" in keys else None,
            play_count=int(row["play_count"] or 0) if "play_count" in keys else 0,
            like_count=int(row["like_count"] or 0) if "like_count" in keys else 0,
            stream_url=row["stream_url"] if "stream_url" in keys else None,
            hls_url=row["hls_url"] if "hls_url" in keys else None,
            stream_codec=row["stream_codec"] if "stream_codec" in keys else None,
        )

    # ------------------------------------------------------------------ Users

    def _touch_user_sync(
        self,
        user_id: int,
        username: str | None,
        first_name: str | None,
        now: int,
    ) -> None:
        if not user_id:
            return
        conn = self._require_conn()
        conn.execute(
            """
            INSERT INTO users
                (user_id, username, first_name, first_seen_at, last_seen_at, interactions_count)
            VALUES (?, ?, ?, ?, ?, 1)
            ON CONFLICT(user_id) DO UPDATE SET
                username = COALESCE(excluded.username, users.username),
                first_name = COALESCE(excluded.first_name, users.first_name),
                last_seen_at = MAX(users.last_seen_at, excluded.last_seen_at),
                interactions_count = users.interactions_count + 1
            """,
            (user_id, username, first_name, now, now),
        )
        conn.commit()

    async def touch_user(
        self,
        user_id: int,
        username: str | None = None,
        first_name: str | None = None,
    ) -> None:
        if not user_id:
            return
        now = int(time.time())
        async with self._lock:
            await asyncio.to_thread(
                self._touch_user_sync, user_id, username, first_name, now
            )
        self._enqueue_cloud("upsert_user", user_id, username, first_name, now)

    def _register_user_attribution_sync(
        self,
        user_id: int,
        referred_by: int | None,
        source: str | None,
        username: str | None,
        first_name: str | None,
        now: int,
    ) -> tuple[bool, int, int | None, str | None, bool]:
        if not user_id:
            return False, 0, None, None, False
        conn = self._require_conn()
        clean_ref = referred_by if (referred_by and referred_by != user_id) else None
        clean_src = (source or "").strip()[:32] or None

        row = conn.execute(
            "SELECT first_seen_at, referred_by, source FROM users WHERE user_id = ?",
            (user_id,),
        ).fetchone()

        credited_referral = False
        changed = False
        final_ref: int | None = None
        final_src: str | None = None
        if row is None:
            conn.execute(
                """
                INSERT INTO users
                    (user_id, username, first_name, first_seen_at, last_seen_at,
                     interactions_count, referred_by, source)
                VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (user_id, username, first_name, now, now, clean_ref, clean_src),
            )
            credited_referral = clean_ref is not None
            final_ref = clean_ref
            final_src = clean_src
            changed = True
        else:
            existing_ref = row["referred_by"]
            existing_src = row["source"]
            first_seen = int(row["first_seen_at"] or 0)
            is_fresh = (now - first_seen) <= 120

            new_ref = existing_ref
            if existing_ref is None and clean_ref is not None and is_fresh:
                new_ref = clean_ref
                credited_referral = True

            new_src = existing_src or (clean_src if is_fresh else None)
            final_ref = int(new_ref) if new_ref is not None else None
            final_src = str(new_src) if new_src is not None else None
            if new_ref != existing_ref or new_src != existing_src:
                conn.execute(
                    "UPDATE users SET referred_by = ?, source = ? WHERE user_id = ?",
                    (new_ref, new_src, user_id),
                )
                changed = True
        conn.commit()

        ref_total = 0
        if credited_referral and clean_ref is not None:
            r_cnt = conn.execute(
                "SELECT COUNT(*) FROM users WHERE referred_by = ?", (clean_ref,)
            ).fetchone()
            ref_total = int(r_cnt[0]) if r_cnt else 0
        return credited_referral, ref_total, final_ref, final_src, changed

    async def register_user_attribution(
        self,
        user_id: int,
        referred_by: int | None = None,
        source: str | None = None,
        username: str | None = None,
        first_name: str | None = None,
    ) -> tuple[bool, int]:
        """Atomically attribute a new user's referral & traffic source (self-referral safe)."""
        if not user_id:
            return False, 0
        now = int(time.time())
        async with self._lock:
            credited, ref_total, final_ref, final_src, changed = await asyncio.to_thread(
                self._register_user_attribution_sync,
                user_id,
                referred_by,
                source,
                username,
                first_name,
                now,
            )
        if changed:
            self._enqueue_cloud(
                "user_attribution", user_id, final_ref, final_src, username, first_name, now
            )
        return credited, ref_total

    def _get_user_referrals_count_sync(self, user_id: int) -> int:
        if not user_id:
            return 0
        conn = self._require_conn()
        row = conn.execute(
            "SELECT COUNT(*) FROM users WHERE referred_by = ?", (user_id,)
        ).fetchone()
        return int(row[0]) if row else 0

    async def get_user_referrals_count(self, user_id: int) -> int:
        async with self._lock:
            return await asyncio.to_thread(self._get_user_referrals_count_sync, user_id)

    def _get_user_display_name_sync(self, user_id: int) -> str:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT first_name, username FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
        if not row:
            return "Друг"
        if row["first_name"]:
            return str(row["first_name"]).strip()
        if row["username"]:
            return f"@{row['username']}"
        return "Друг"

    async def get_user_display_name(self, user_id: int) -> str:
        async with self._lock:
            return await asyncio.to_thread(self._get_user_display_name_sync, user_id)

    def _get_user_taste_profile_sync(
        self, user_id: int, limit: int = 30
    ) -> tuple[dict[str, int], dict[str, int], list[Track]]:
        """Return (artist_weights, genre_weights, top_tracks) for Taste Match & Blend."""
        conn = self._require_conn()
        favs = self._get_favorites_sync(user_id, limit=limit)
        hist_rows = conn.execute(
            """
            SELECT t.*
            FROM download_history dh
            JOIN tracks t ON t.key = dh.track_key
            WHERE dh.user_id = ?
            ORDER BY dh.created_at DESC
            LIMIT ?
            """,
            (user_id, limit),
        ).fetchall()
        hist = [self._row_to_track(r) for r in hist_rows]

        artists: dict[str, int] = {}
        genres: dict[str, int] = {}
        tracks: list[Track] = []
        seen_keys: set[str] = set()

        for weight, pool in ((3, favs), (1, hist)):
            for tr in pool:
                if tr.artist:
                    art_k = tr.artist.strip()
                    artists[art_k] = artists.get(art_k, 0) + weight
                if tr.genre:
                    gen_k = tr.genre.strip()
                    genres[gen_k] = genres.get(gen_k, 0) + weight
                if tr.key not in seen_keys:
                    seen_keys.add(tr.key)
                    tracks.append(tr)
        return artists, genres, tracks[:limit]

    async def get_user_taste_profile(
        self, user_id: int, limit: int = 30
    ) -> tuple[dict[str, int], dict[str, int], list[Track]]:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_user_taste_profile_sync, user_id, limit
            )

    def _get_group_auto_links_sync(self, chat_id: int) -> bool:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT auto_links FROM group_settings WHERE chat_id = ?", (chat_id,)
        ).fetchone()
        if row is None:
            return True
        return bool(int(row["auto_links"]))

    async def get_group_auto_links(self, chat_id: int) -> bool:
        async with self._lock:
            return await asyncio.to_thread(self._get_group_auto_links_sync, chat_id)

    def _toggle_group_auto_links_sync(self, chat_id: int, now: int) -> bool:
        conn = self._require_conn()
        cur = self._get_group_auto_links_sync(chat_id)
        new_val = not cur
        conn.execute(
            """
            INSERT INTO group_settings (chat_id, auto_links, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                auto_links = excluded.auto_links,
                updated_at = excluded.updated_at
            """,
            (chat_id, 1 if new_val else 0, now),
        )
        conn.commit()
        return new_val

    async def toggle_group_auto_links(self, chat_id: int) -> bool:
        now = int(time.time())
        async with self._lock:
            new_val = await asyncio.to_thread(
                self._toggle_group_auto_links_sync, chat_id, now
            )
        self._enqueue_cloud("group_settings", chat_id, new_val, now)
        return new_val

    # ------------------------------------------------------------------ Tracks

    def _save_tracks_sync(self, tracks: list[Track]) -> None:
        conn = self._require_conn()
        now = int(time.time())
        conn.executemany(
            """
            INSERT INTO tracks (
                key, raw_id, provider, title, artist, duration, url,
                thumbnail_url, album, extra_urls_json,
                artist_id, genre, play_count, like_count,
                stream_url, hls_url, stream_codec, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                title = excluded.title,
                artist = excluded.artist,
                duration = CASE WHEN excluded.duration > 0 THEN excluded.duration ELSE tracks.duration END,
                url = excluded.url,
                thumbnail_url = COALESCE(excluded.thumbnail_url, tracks.thumbnail_url),
                album = COALESCE(excluded.album, tracks.album),
                extra_urls_json = excluded.extra_urls_json,
                artist_id = COALESCE(excluded.artist_id, tracks.artist_id),
                genre = COALESCE(excluded.genre, tracks.genre),
                play_count = MAX(tracks.play_count, excluded.play_count),
                like_count = MAX(tracks.like_count, excluded.like_count),
                stream_url = COALESCE(excluded.stream_url, tracks.stream_url),
                hls_url = COALESCE(excluded.hls_url, tracks.hls_url),
                stream_codec = COALESCE(excluded.stream_codec, tracks.stream_codec),
                updated_at = excluded.updated_at
            """,
            [
                (
                    t.key,
                    t.raw_id,
                    t.provider,
                    t.title,
                    t.artist,
                    t.duration,
                    t.url,
                    t.thumbnail_url,
                    t.album,
                    json.dumps(list(t.extra_urls)),
                    t.artist_id,
                    t.genre,
                    t.play_count,
                    t.like_count,
                    t.stream_url,
                    t.hls_url,
                    t.stream_codec,
                    now,
                )
                for t in tracks
            ],
        )
        conn.commit()

    async def save_tracks(self, tracks: list[Track]) -> None:
        if not tracks:
            return
        for t in tracks:
            self._track_cache.set(t.key, t)
        async with self._lock:
            await asyncio.to_thread(self._save_tracks_sync, tracks)

    def _get_track_sync(self, key: str) -> Track | None:
        conn = self._require_conn()
        row = conn.execute("SELECT * FROM tracks WHERE key = ?", (key,)).fetchone()
        return self._row_to_track(row) if row else None

    async def get_track(self, key: str) -> Track | None:
        hit, cached = self._track_cache.get(key)
        if hit:
            return cached
        async with self._lock:
            track = await asyncio.to_thread(self._get_track_sync, key)
        if track is not None:
            self._track_cache.set(key, track)
        return track

    def _get_tracks_by_keys_sync(self, keys: list[str]) -> list[Track]:
        if not keys:
            return []
        conn = self._require_conn()
        placeholders = ",".join("?" for _ in keys)
        rows = conn.execute(
            f"SELECT * FROM tracks WHERE key IN ({placeholders})", keys
        ).fetchall()
        by_key = {row["key"]: self._row_to_track(row) for row in rows}
        return [by_key[k] for k in keys if k in by_key]

    async def get_tracks_by_keys(self, keys: list[str]) -> list[Track]:
        if not keys:
            return []
        # Fast-path: if every requested key is hot in L1 RAM cache, avoid SQLite completely
        cached_map: dict[str, Track] = {}
        missing: list[str] = []
        for k in keys:
            hit, tr = self._track_cache.get(k)
            if hit and tr is not None:
                cached_map[k] = tr
            else:
                missing.append(k)
        if not missing:
            return [cached_map[k] for k in keys if k in cached_map]
        async with self._lock:
            fetched = await asyncio.to_thread(self._get_tracks_by_keys_sync, missing)
        for tr in fetched:
            self._track_cache.set(tr.key, tr)
            cached_map[tr.key] = tr
        return [cached_map[k] for k in keys if k in cached_map]

    # ------------------------------------------------------------ Audio cache

    def _get_cached_audio_sync(self, track_key: str, quality: int) -> str | None:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT file_id FROM audio_cache WHERE track_key = ? AND quality = ?",
            (track_key, quality),
        ).fetchone()
        return str(row["file_id"]) if row else None

    async def get_cached_audio(self, track_key: str, quality: int) -> str | None:
        hit, fid = self._audio_cache.get((track_key, quality))
        if hit:
            return fid
        async with self._lock:
            fid = await asyncio.to_thread(self._get_cached_audio_sync, track_key, quality)
        if fid:
            self._audio_cache.set((track_key, quality), fid)
        return fid

    def _get_any_cached_audio_sync(
        self, track_key: str, preferred_quality: int
    ) -> tuple[str, int] | None:
        conn = self._require_conn()
        rows = conn.execute(
            "SELECT quality, file_id FROM audio_cache WHERE track_key = ?",
            (track_key,),
        ).fetchall()
        if not rows:
            return None
        by_q = {int(row["quality"]): str(row["file_id"]) for row in rows}
        if preferred_quality in by_q:
            return by_q[preferred_quality], preferred_quality
        best_q = max(by_q.keys())
        return by_q[best_q], best_q

    async def get_any_cached_audio(
        self, track_key: str, preferred_quality: int
    ) -> tuple[str, int] | None:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_any_cached_audio_sync, track_key, preferred_quality
            )

    def _get_cached_qualities_sync(self, track_key: str) -> set[int]:
        conn = self._require_conn()
        rows = conn.execute(
            "SELECT quality FROM audio_cache WHERE track_key = ?",
            (track_key,),
        ).fetchall()
        return {int(row["quality"]) for row in rows}

    async def get_cached_qualities(self, track_key: str) -> set[int]:
        async with self._lock:
            return await asyncio.to_thread(self._get_cached_qualities_sync, track_key)

    def _get_cached_audio_for_track_sync(self, track: Track, quality: int) -> str | None:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT file_id FROM audio_cache WHERE track_key = ? AND quality = ?",
            (track.key, quality),
        ).fetchone()
        if row:
            return str(row["file_id"])
        fp = make_track_fingerprint(track.artist, track.title, track.duration)
        row_fp = conn.execute(
            "SELECT file_id FROM audio_fingerprint_cache WHERE fingerprint = ? AND quality = ?",
            (fp, quality),
        ).fetchone()
        return str(row_fp["file_id"]) if row_fp else None

    async def get_cached_audio_for_track(self, track: Track, quality: int) -> str | None:
        hit, fid = self._audio_cache.get((track.key, quality))
        if hit and fid:
            return fid
        fp = make_track_fingerprint(track.artist, track.title, track.duration)
        fp_hit, fp_fid = self._fp_cache.get((fp, quality))
        if fp_hit and fp_fid:
            return fp_fid

        async with self._lock:
            fid = await asyncio.to_thread(
                self._get_cached_audio_for_track_sync, track, quality
            )
        if fid:
            self._audio_cache.set((track.key, quality), fid)
            self._fp_cache.set((fp, quality), fid)
            return fid

        # Optional fast cloud fallback for tracks older than startup hydration window
        if self.cloud_db is not None and self._cloud_ready:
            try:
                cloud_fid = await asyncio.wait_for(
                    self.cloud_db.lookup_audio_cache(track.key, quality, fingerprint=fp),
                    timeout=0.6,
                )
                if cloud_fid:
                    self._audio_cache.set((track.key, quality), cloud_fid)
                    self._fp_cache.set((fp, quality), cloud_fid)
                    async with self._lock:
                        await asyncio.to_thread(
                            self._save_cached_audio_sync,
                            track.key,
                            quality,
                            cloud_fid,
                            0,
                            track,
                        )
                    return cloud_fid
            except Exception:  # noqa: BLE001
                pass
        return None

    def _get_cached_qualities_for_track_sync(self, track: Track) -> set[int]:
        conn = self._require_conn()
        rows = conn.execute(
            "SELECT quality FROM audio_cache WHERE track_key = ?",
            (track.key,),
        ).fetchall()
        qualities = {int(row["quality"]) for row in rows}
        fp = make_track_fingerprint(track.artist, track.title, track.duration)
        rows_fp = conn.execute(
            "SELECT quality FROM audio_fingerprint_cache WHERE fingerprint = ?",
            (fp,),
        ).fetchall()
        qualities.update(int(row["quality"]) for row in rows_fp)
        return qualities

    async def get_cached_qualities_for_track(self, track: Track) -> set[int]:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_cached_qualities_for_track_sync, track
            )

    def _get_any_cached_audio_batch_sync(
        self, tracks: list[Track], preferred_quality: int
    ) -> dict[str, tuple[str, int]]:
        if not tracks:
            return {}
        conn = self._require_conn()
        keys = [t.key for t in tracks]
        placeholders = ",".join("?" for _ in keys)
        rows = conn.execute(
            f"SELECT track_key, quality, file_id FROM audio_cache WHERE track_key IN ({placeholders})",
            keys,
        ).fetchall()

        by_key_q: dict[str, dict[int, str]] = {}
        for row in rows:
            by_key_q.setdefault(str(row["track_key"]), {})[int(row["quality"])] = str(
                row["file_id"]
            )

        missing = [t for t in tracks if t.key not in by_key_q]
        by_fp_q: dict[str, dict[int, str]] = {}
        if missing:
            fps = list(
                {make_track_fingerprint(t.artist, t.title, t.duration) for t in missing}
            )
            fp_ph = ",".join("?" for _ in fps)
            fp_rows = conn.execute(
                f"SELECT fingerprint, quality, file_id FROM audio_fingerprint_cache WHERE fingerprint IN ({fp_ph})",
                fps,
            ).fetchall()
            for row in fp_rows:
                by_fp_q.setdefault(str(row["fingerprint"]), {})[
                    int(row["quality"])
                ] = str(row["file_id"])

        result: dict[str, tuple[str, int]] = {}
        for track in tracks:
            q_map = by_key_q.get(track.key)
            if not q_map:
                fp = make_track_fingerprint(track.artist, track.title, track.duration)
                q_map = by_fp_q.get(fp)
            if not q_map:
                continue
            if preferred_quality in q_map:
                result[track.key] = (q_map[preferred_quality], preferred_quality)
            else:
                best_q = max(q_map.keys())
                result[track.key] = (q_map[best_q], best_q)
        return result

    async def get_any_cached_audio_batch(
        self, tracks: list[Track], preferred_quality: int
    ) -> dict[str, tuple[str, int]]:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_any_cached_audio_batch_sync, tracks, preferred_quality
            )

    def _save_cached_audio_sync(
        self,
        track_key: str,
        quality: int,
        file_id: str,
        file_size: int,
        track: Track | None = None,
    ) -> None:
        conn = self._require_conn()
        now = int(time.time())
        conn.execute(
            """
            INSERT INTO audio_cache (track_key, quality, file_id, file_size, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(track_key, quality) DO UPDATE SET
                file_id = excluded.file_id,
                file_size = excluded.file_size,
                created_at = excluded.created_at
            """,
            (track_key, quality, file_id, file_size, now),
        )
        if track is not None:
            fp = make_track_fingerprint(track.artist, track.title, track.duration)
            conn.execute(
                """
                INSERT INTO audio_fingerprint_cache (fingerprint, quality, file_id, file_size, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(fingerprint, quality) DO UPDATE SET
                    file_id = excluded.file_id,
                    file_size = excluded.file_size,
                    created_at = excluded.created_at
                """,
                (fp, quality, file_id, file_size, now),
            )
        conn.commit()

    async def save_cached_audio(
        self,
        track_key: str,
        quality: int,
        file_id: str,
        file_size: int,
        track: Track | None = None,
    ) -> None:
        now = int(time.time())
        self._audio_cache.set((track_key, quality), file_id)
        if track is not None:
            fp = make_track_fingerprint(track.artist, track.title, track.duration)
            self._fp_cache.set((fp, quality), file_id)
            self._track_cache.set(track.key, track)
        async with self._lock:
            await asyncio.to_thread(
                self._save_cached_audio_sync, track_key, quality, file_id, file_size, track
            )
        self._enqueue_cloud(
            "save_audio_cache", track_key, quality, file_id, file_size, now, track
        )

    def _delete_cached_audio_sync(
        self, track_key: str, quality: int, track: Track | None = None
    ) -> None:
        conn = self._require_conn()
        conn.execute(
            "DELETE FROM audio_cache WHERE track_key = ? AND quality = ?",
            (track_key, quality),
        )
        if track is not None:
            fp = make_track_fingerprint(track.artist, track.title, track.duration)
            conn.execute(
                "DELETE FROM audio_fingerprint_cache WHERE fingerprint = ? AND quality = ?",
                (fp, quality),
            )
        conn.commit()

    async def delete_cached_audio(
        self, track_key: str, quality: int, track: Track | None = None
    ) -> None:
        """Purge a stale Telegram file_id entry so the next attempt re-downloads cleanly."""
        self._audio_cache.invalidate((track_key, quality))
        fp = (
            make_track_fingerprint(track.artist, track.title, track.duration)
            if track is not None
            else None
        )
        if fp is not None:
            self._fp_cache.invalidate((fp, quality))
        async with self._lock:
            await asyncio.to_thread(
                self._delete_cached_audio_sync, track_key, quality, track
            )
        self._enqueue_cloud("delete_audio_cache", track_key, quality, fp)

    def _get_recent_cached_tracks_sync(self, limit: int = 10) -> list[tuple[Track, str, int]]:
        conn = self._require_conn()
        rows = conn.execute(
            """
            SELECT t.*, ac.file_id, ac.quality
            FROM audio_cache ac
            JOIN tracks t ON t.key = ac.track_key
            ORDER BY ac.created_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [
            (self._row_to_track(row), str(row["file_id"]), int(row["quality"]))
            for row in rows
        ]

    async def get_recent_cached_tracks(
        self, limit: int = 10
    ) -> list[tuple[Track, str, int]]:
        async with self._lock:
            return await asyncio.to_thread(self._get_recent_cached_tracks_sync, limit)

    # ------------------------------------------------------------ FX cache

    def _get_cached_fx_sync(self, track_key: str, fx_name: str) -> str | None:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT file_id FROM audio_fx_cache WHERE track_key = ? AND fx_name = ?",
            (track_key, fx_name),
        ).fetchone()
        return str(row["file_id"]) if row else None

    async def get_cached_fx(self, track_key: str, fx_name: str) -> str | None:
        async with self._lock:
            return await asyncio.to_thread(self._get_cached_fx_sync, track_key, fx_name)

    def _get_cached_fx_names_sync(self, track_key: str) -> set[str]:
        conn = self._require_conn()
        rows = conn.execute(
            "SELECT fx_name FROM audio_fx_cache WHERE track_key = ?",
            (track_key,),
        ).fetchall()
        return {str(r["fx_name"]) for r in rows}

    async def get_cached_fx_names(self, track_key: str) -> set[str]:
        async with self._lock:
            return await asyncio.to_thread(self._get_cached_fx_names_sync, track_key)

    def _save_cached_fx_sync(
        self, track_key: str, fx_name: str, file_id: str, file_size: int, now: int
    ) -> None:
        conn = self._require_conn()
        conn.execute(
            """
            INSERT INTO audio_fx_cache (track_key, fx_name, file_id, file_size, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(track_key, fx_name) DO UPDATE SET
                file_id = excluded.file_id,
                file_size = excluded.file_size,
                created_at = excluded.created_at
            """,
            (track_key, fx_name, file_id, file_size, now),
        )
        conn.commit()

    async def save_cached_fx(
        self, track_key: str, fx_name: str, file_id: str, file_size: int
    ) -> None:
        now = int(time.time())
        async with self._lock:
            await asyncio.to_thread(
                self._save_cached_fx_sync, track_key, fx_name, file_id, file_size, now
            )
        track = await self.get_track(track_key)
        self._enqueue_cloud(
            "save_audio_fx_cache", track_key, fx_name, file_id, file_size, now, track
        )

    def _delete_cached_fx_sync(self, track_key: str, fx_name: str) -> None:
        conn = self._require_conn()
        conn.execute(
            "DELETE FROM audio_fx_cache WHERE track_key = ? AND fx_name = ?",
            (track_key, fx_name),
        )
        conn.commit()

    async def delete_cached_fx(self, track_key: str, fx_name: str) -> None:
        async with self._lock:
            await asyncio.to_thread(self._delete_cached_fx_sync, track_key, fx_name)
        self._enqueue_cloud("delete_audio_fx_cache", track_key, fx_name)

    # ------------------------------------------------------------ User settings

    def _enqueue_user_settings_cloud(self, cfg: UserSettings, now: int | None = None) -> None:
        ts = int(time.time()) if now is None else now
        self._enqueue_cloud(
            "user_settings",
            cfg.user_id,
            cfg.auto_clean,
            cfg.show_track_actions,
            ts,
            cfg.quality,
            cfg.quick_download,
            cfg.hide_branding,
        )

    def _get_user_settings_sync(
        self, user_id: int, default_quality: int = TARGET_QUALITY
    ) -> UserSettings:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT quality, auto_clean, quick_download, show_track_actions, hide_branding FROM user_settings WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if not row:
            return UserSettings(user_id=user_id, quality=default_quality)
        q = int(row["quality"]) if int(row["quality"]) in ALLOWED_QUALITIES else default_quality
        return UserSettings(
            user_id=user_id,
            quality=q,
            auto_clean=bool(int(row["auto_clean"])) if row["auto_clean"] is not None else True,
            quick_download=bool(int(row["quick_download"])) if row["quick_download"] is not None else True,
            show_track_actions=bool(int(row["show_track_actions"])) if row["show_track_actions"] is not None else True,
            hide_branding=bool(int(row["hide_branding"])) if row["hide_branding"] is not None else False,
        )

    async def get_user_settings(
        self, user_id: int, default_quality: int = TARGET_QUALITY
    ) -> UserSettings:
        hit, cached = self._settings_cache.get(user_id)
        if hit and cached is not None:
            return cached
        async with self._lock:
            cfg = await asyncio.to_thread(
                self._get_user_settings_sync, user_id, default_quality
            )
        self._settings_cache.set(user_id, cfg)
        return cfg

    def _get_user_quality_sync(self, user_id: int, default_quality: int) -> int:
        return self._get_user_settings_sync(user_id, default_quality).quality

    async def get_user_quality(
        self, user_id: int, default_quality: int = TARGET_QUALITY
    ) -> int:
        cfg = await self.get_user_settings(user_id, default_quality)
        return cfg.quality

    def _set_user_quality_sync(self, user_id: int, quality: int, now: int) -> UserSettings:
        if quality not in ALLOWED_QUALITIES:
            raise ValueError(f"Unsupported quality: {quality}")
        conn = self._require_conn()
        conn.execute(
            """
            INSERT INTO user_settings (user_id, quality, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                quality = excluded.quality,
                updated_at = excluded.updated_at
            """,
            (user_id, quality, now),
        )
        conn.commit()
        return self._get_user_settings_sync(user_id, quality)

    async def set_user_quality(self, user_id: int, quality: int) -> None:
        now = int(time.time())
        async with self._lock:
            cfg = await asyncio.to_thread(self._set_user_quality_sync, user_id, quality, now)
        self._settings_cache.set(user_id, cfg)
        self._enqueue_user_settings_cloud(cfg, now)

    def _get_user_auto_clean_sync(self, user_id: int, default: bool = True) -> bool:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT auto_clean FROM user_settings WHERE user_id = ?", (user_id,)
        ).fetchone()
        if row is None or row["auto_clean"] is None:
            return default
        return bool(int(row["auto_clean"]))

    async def get_user_auto_clean(self, user_id: int, default: bool = True) -> bool:
        hit, cached = self._settings_cache.get(user_id)
        if hit and cached is not None:
            return cached.auto_clean
        async with self._lock:
            return await asyncio.to_thread(
                self._get_user_auto_clean_sync, user_id, default
            )

    def _set_user_auto_clean_sync(
        self, user_id: int, enabled: bool, default_quality: int = TARGET_QUALITY
    ) -> UserSettings:
        conn = self._require_conn()
        now = int(time.time())
        conn.execute(
            """
            INSERT INTO user_settings (user_id, quality, auto_clean, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                auto_clean = excluded.auto_clean,
                updated_at = excluded.updated_at
            """,
            (user_id, default_quality, 1 if enabled else 0, now),
        )
        conn.commit()
        return self._get_user_settings_sync(user_id, default_quality)

    async def set_user_auto_clean(
        self, user_id: int, enabled: bool, default_quality: int = TARGET_QUALITY
    ) -> None:
        async with self._lock:
            cfg = await asyncio.to_thread(
                self._set_user_auto_clean_sync, user_id, enabled, default_quality
            )
        self._settings_cache.set(user_id, cfg)
        self._enqueue_user_settings_cloud(cfg)

    def _toggle_user_auto_clean_sync(
        self, user_id: int, default_quality: int = TARGET_QUALITY
    ) -> UserSettings:
        current = self._get_user_auto_clean_sync(user_id, default=True)
        return self._set_user_auto_clean_sync(
            user_id, not current, default_quality=default_quality
        )

    async def toggle_user_auto_clean(
        self, user_id: int, default_quality: int = TARGET_QUALITY
    ) -> bool:
        async with self._lock:
            cfg = await asyncio.to_thread(
                self._toggle_user_auto_clean_sync, user_id, default_quality
            )
        self._settings_cache.set(user_id, cfg)
        self._enqueue_user_settings_cloud(cfg)
        return cfg.auto_clean

    def _toggle_quick_download_sync(
        self, user_id: int, default_quality: int = TARGET_QUALITY
    ) -> UserSettings:
        conn = self._require_conn()
        current = self._get_user_settings_sync(user_id, default_quality).quick_download
        new_val = not current
        now = int(time.time())
        conn.execute(
            """
            INSERT INTO user_settings (user_id, quality, quick_download, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                quick_download = excluded.quick_download,
                updated_at = excluded.updated_at
            """,
            (user_id, default_quality, 1 if new_val else 0, now),
        )
        conn.commit()
        return self._get_user_settings_sync(user_id, default_quality)

    async def toggle_quick_download(
        self, user_id: int, default_quality: int = TARGET_QUALITY
    ) -> bool:
        async with self._lock:
            cfg = await asyncio.to_thread(
                self._toggle_quick_download_sync, user_id, default_quality
            )
        self._settings_cache.set(user_id, cfg)
        self._enqueue_user_settings_cloud(cfg)
        return cfg.quick_download

    def _toggle_track_actions_sync(
        self, user_id: int, default_quality: int = TARGET_QUALITY
    ) -> UserSettings:
        conn = self._require_conn()
        current = self._get_user_settings_sync(user_id, default_quality).show_track_actions
        new_val = not current
        now = int(time.time())
        conn.execute(
            """
            INSERT INTO user_settings (user_id, quality, show_track_actions, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                show_track_actions = excluded.show_track_actions,
                updated_at = excluded.updated_at
            """,
            (user_id, default_quality, 1 if new_val else 0, now),
        )
        conn.commit()
        return self._get_user_settings_sync(user_id, default_quality)

    async def toggle_track_actions(
        self, user_id: int, default_quality: int = TARGET_QUALITY
    ) -> bool:
        async with self._lock:
            cfg = await asyncio.to_thread(
                self._toggle_track_actions_sync, user_id, default_quality
            )
        self._settings_cache.set(user_id, cfg)
        self._enqueue_user_settings_cloud(cfg)
        return cfg.show_track_actions

    def _toggle_hide_branding_sync(
        self, user_id: int, default_quality: int = TARGET_QUALITY
    ) -> UserSettings:
        conn = self._require_conn()
        current = self._get_user_settings_sync(user_id, default_quality).hide_branding
        new_val = not current
        now = int(time.time())
        conn.execute(
            """
            INSERT INTO user_settings (user_id, quality, hide_branding, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                hide_branding = excluded.hide_branding,
                updated_at = excluded.updated_at
            """,
            (user_id, default_quality, 1 if new_val else 0, now),
        )
        conn.commit()
        return self._get_user_settings_sync(user_id, default_quality)

    async def toggle_hide_branding(
        self, user_id: int, default_quality: int = TARGET_QUALITY
    ) -> bool:
        async with self._lock:
            cfg = await asyncio.to_thread(
                self._toggle_hide_branding_sync, user_id, default_quality
            )
        self._settings_cache.set(user_id, cfg)
        self._enqueue_user_settings_cloud(cfg)
        return cfg.hide_branding

    # ------------------------------------------------------------ Cleanup messages

    def _track_cleanup_messages_sync(
        self, chat_id: int, message_ids: list[int], user_id: int = 0
    ) -> None:
        clean_ids = [int(mid) for mid in message_ids if mid]
        if not clean_ids:
            return
        conn = self._require_conn()
        now = int(time.time())
        cutoff = now - 172800
        conn.execute("DELETE FROM cleanup_messages WHERE created_at < ?", (cutoff,))
        conn.executemany(
            """
            INSERT OR REPLACE INTO cleanup_messages (chat_id, message_id, user_id, created_at)
            VALUES (?, ?, ?, ?)
            """,
            [(chat_id, mid, int(user_id), now) for mid in clean_ids],
        )
        conn.execute(
            """
            DELETE FROM cleanup_messages
            WHERE chat_id = ? AND user_id = ? AND message_id NOT IN (
                SELECT message_id FROM cleanup_messages
                WHERE chat_id = ? AND user_id = ?
                ORDER BY created_at DESC, message_id DESC
                LIMIT 50
            )
            """,
            (chat_id, int(user_id), chat_id, int(user_id)),
        )
        conn.commit()

    async def track_cleanup_messages(
        self, chat_id: int, message_ids: list[int], user_id: int = 0
    ) -> None:
        async with self._lock:
            await asyncio.to_thread(
                self._track_cleanup_messages_sync, chat_id, message_ids, user_id
            )

    def _pop_cleanup_messages_sync(self, chat_id: int, user_id: int = 0) -> list[int]:
        conn = self._require_conn()
        cutoff = int(time.time()) - 172800
        if user_id:
            rows = conn.execute(
                """
                SELECT message_id FROM cleanup_messages
                WHERE chat_id = ? AND user_id IN (?, 0) AND created_at >= ?
                ORDER BY message_id ASC
                """,
                (chat_id, int(user_id), cutoff),
            ).fetchall()
            conn.execute(
                "DELETE FROM cleanup_messages WHERE chat_id = ? AND user_id IN (?, 0)",
                (chat_id, int(user_id)),
            )
        else:
            rows = conn.execute(
                """
                SELECT message_id FROM cleanup_messages
                WHERE chat_id = ? AND created_at >= ?
                ORDER BY message_id ASC
                """,
                (chat_id, cutoff),
            ).fetchall()
            conn.execute("DELETE FROM cleanup_messages WHERE chat_id = ?", (chat_id,))
        conn.commit()
        return [int(row["message_id"]) for row in rows]

    async def pop_cleanup_messages(self, chat_id: int, user_id: int = 0) -> list[int]:
        async with self._lock:
            return await asyncio.to_thread(
                self._pop_cleanup_messages_sync, chat_id, user_id
            )

    # ------------------------------------------------------------ Search sessions

    def _create_search_session_sync(
        self,
        user_id: int,
        query: str,
        provider: str,
        track_keys: list[str],
        filter_mode: str = "originals",
        allow_batch: bool = False,
        source_label: str | None = None,
    ) -> str:
        conn = self._require_conn()
        now = int(time.time())
        cutoff = now - 86400
        conn.execute("DELETE FROM search_sessions WHERE created_at < ?", (cutoff,))
        sid = secrets.token_hex(4)
        conn.execute(
            """
            INSERT INTO search_sessions (
                sid, user_id, query, provider, track_keys_json,
                filter_mode, allow_batch, source_label, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sid,
                user_id,
                query,
                provider,
                json.dumps(track_keys),
                filter_mode,
                1 if allow_batch else 0,
                source_label,
                now,
            ),
        )
        conn.commit()
        return sid

    async def create_search_session(
        self,
        user_id: int,
        query: str,
        provider: str,
        track_keys: list[str],
        filter_mode: str = "originals",
        allow_batch: bool = False,
        source_label: str | None = None,
    ) -> str:
        async with self._lock:
            return await asyncio.to_thread(
                self._create_search_session_sync,
                user_id,
                query,
                provider,
                track_keys,
                filter_mode,
                allow_batch,
                source_label,
            )

    def _update_search_session_sync(
        self,
        sid: str,
        track_keys: list[str],
        filter_mode: str,
    ) -> None:
        conn = self._require_conn()
        conn.execute(
            """
            UPDATE search_sessions
            SET track_keys_json = ?, filter_mode = ?
            WHERE sid = ?
            """,
            (json.dumps(track_keys), filter_mode, sid),
        )
        conn.commit()

    async def update_search_session(
        self, sid: str, track_keys: list[str], filter_mode: str
    ) -> None:
        async with self._lock:
            await asyncio.to_thread(
                self._update_search_session_sync, sid, track_keys, filter_mode
            )

    def _get_search_session_full_sync(self, sid: str) -> SearchSessionData | None:
        conn = self._require_conn()
        row = conn.execute(
            """
            SELECT sid, user_id, query, provider, track_keys_json,
                   filter_mode, allow_batch, source_label
            FROM search_sessions WHERE sid = ?
            """,
            (sid,),
        ).fetchone()
        if not row:
            return None
        return SearchSessionData(
            sid=str(row["sid"]),
            user_id=int(row["user_id"]),
            query=str(row["query"]),
            provider=str(row["provider"]),
            track_keys=list(json.loads(row["track_keys_json"])),
            filter_mode=str(row["filter_mode"] or "originals"),
            allow_batch=bool(int(row["allow_batch"] or 0)),
            source_label=row["source_label"],
        )

    async def get_search_session_full(self, sid: str) -> SearchSessionData | None:
        async with self._lock:
            return await asyncio.to_thread(self._get_search_session_full_sync, sid)

    async def get_search_session(
        self, sid: str
    ) -> tuple[int, str, str, list[str]] | None:
        full = await self.get_search_session_full(sid)
        if not full:
            return None
        return (full.user_id, full.query, full.provider, full.track_keys)

    # ------------------------------------------------------------ Favorites

    def _toggle_favorite_sync(self, user_id: int, track_key: str) -> bool:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT 1 FROM favorites WHERE user_id = ? AND track_key = ?",
            (user_id, track_key),
        ).fetchone()
        if row:
            conn.execute(
                "DELETE FROM favorites WHERE user_id = ? AND track_key = ?",
                (user_id, track_key),
            )
            conn.commit()
            return False
        conn.execute(
            "INSERT INTO favorites (user_id, track_key, created_at) VALUES (?, ?, ?)",
            (user_id, track_key, int(time.time())),
        )
        conn.commit()
        return True

    async def toggle_favorite(self, user_id: int, track_key: str) -> bool:
        now = int(time.time())
        async with self._lock:
            added = await asyncio.to_thread(self._toggle_favorite_sync, user_id, track_key)
        track = await self.get_track(track_key) if added else None
        self._enqueue_cloud("favorite", user_id, track_key, added, now, track)
        return added

    def _is_favorite_sync(self, user_id: int, track_key: str) -> bool:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT 1 FROM favorites WHERE user_id = ? AND track_key = ?",
            (user_id, track_key),
        ).fetchone()
        return row is not None

    async def is_favorite(self, user_id: int, track_key: str) -> bool:
        async with self._lock:
            return await asyncio.to_thread(self._is_favorite_sync, user_id, track_key)

    def _get_favorites_sync(self, user_id: int, limit: int = 200) -> list[Track]:
        conn = self._require_conn()
        rows = conn.execute(
            """
            SELECT t.*
            FROM favorites f
            JOIN tracks t ON t.key = f.track_key
            WHERE f.user_id = ?
            ORDER BY f.created_at DESC
            LIMIT ?
            """,
            (user_id, limit),
        ).fetchall()
        return [self._row_to_track(r) for r in rows]

    async def get_favorites(self, user_id: int, limit: int = 200) -> list[Track]:
        async with self._lock:
            return await asyncio.to_thread(self._get_favorites_sync, user_id, limit)

    # ------------------------------------------------------------ Playlists

    @staticmethod
    def _generate_share_code() -> str:
        code = secrets.token_urlsafe(8).replace("-", "").replace("_", "")[:8].lower()
        return code if len(code) >= 8 else secrets.token_hex(4)

    def _create_playlist_sync(self, user_id: int, name: str) -> Playlist:
        conn = self._require_conn()
        clean_name = " ".join(name.strip().split())[:48] or "Мой плейлист"
        now = int(time.time())
        for _ in range(10):
            share_code = self._generate_share_code()
            try:
                cur = conn.execute(
                    """
                    INSERT INTO playlists (share_code, user_id, name, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (share_code, user_id, clean_name, now, now),
                )
                conn.commit()
                return Playlist(
                    id=int(cur.lastrowid or 0),
                    share_code=share_code,
                    user_id=user_id,
                    name=clean_name,
                    track_count=0,
                    created_at=now,
                )
            except sqlite3.IntegrityError:
                continue
        raise RuntimeError("Failed to generate a unique playlist share_code.")

    async def create_playlist(self, user_id: int, name: str) -> Playlist:
        async with self._lock:
            pl = await asyncio.to_thread(self._create_playlist_sync, user_id, name)
        self._enqueue_cloud(
            "upsert_playlist", pl.share_code, pl.user_id, pl.name, pl.created_at, pl.created_at
        )
        return pl

    def _delete_playlist_sync(self, playlist_id: int, user_id: int) -> str | None:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT share_code FROM playlists WHERE id = ? AND user_id = ?",
            (playlist_id, user_id),
        ).fetchone()
        if not row:
            return None
        share_code = str(row["share_code"])
        conn.execute(
            "DELETE FROM playlists WHERE id = ? AND user_id = ?",
            (playlist_id, user_id),
        )
        conn.commit()
        return share_code

    async def delete_playlist(self, playlist_id: int, user_id: int) -> bool:
        async with self._lock:
            share_code = await asyncio.to_thread(
                self._delete_playlist_sync, playlist_id, user_id
            )
        if share_code is not None:
            self._enqueue_cloud("delete_playlist", share_code, user_id)
            return True
        return False

    def _rename_playlist_sync(
        self, playlist_id: int, user_id: int, new_name: str
    ) -> tuple[Playlist | None, int]:
        conn = self._require_conn()
        clean_name = " ".join(new_name.strip().split())[:48]
        if not clean_name:
            return None, 0
        now = int(time.time())
        cur = conn.execute(
            "UPDATE playlists SET name = ?, updated_at = ? WHERE id = ? AND user_id = ?",
            (clean_name, now, playlist_id, user_id),
        )
        conn.commit()
        if cur.rowcount == 0:
            return None, 0
        return self._get_playlist_by_id_sync(playlist_id), now

    async def rename_playlist(
        self, playlist_id: int, user_id: int, new_name: str
    ) -> Playlist | None:
        async with self._lock:
            pl, now = await asyncio.to_thread(
                self._rename_playlist_sync, playlist_id, user_id, new_name
            )
        if pl is not None:
            self._enqueue_cloud(
                "upsert_playlist", pl.share_code, pl.user_id, pl.name, pl.created_at, now
            )
        return pl

    def _create_playlist_with_tracks_sync(
        self, user_id: int, name: str, track_keys: list[str]
    ) -> Playlist:
        pl = self._create_playlist_sync(user_id, name)
        conn = self._require_conn()
        now = int(time.time())
        unique_keys: list[str] = []
        seen: set[str] = set()
        for k in track_keys[:100]:
            if k and k not in seen:
                seen.add(k)
                unique_keys.append(k)
        if unique_keys:
            conn.executemany(
                """
                INSERT OR IGNORE INTO playlist_tracks (playlist_id, track_key, position, added_at)
                VALUES (?, ?, ?, ?)
                """,
                [(pl.id, tk, idx, now) for idx, tk in enumerate(unique_keys)],
            )
            conn.commit()
        return Playlist(
            id=pl.id,
            share_code=pl.share_code,
            user_id=pl.user_id,
            name=pl.name,
            track_count=len(unique_keys),
            created_at=pl.created_at,
        )

    async def create_playlist_with_tracks(
        self, user_id: int, name: str, track_keys: list[str]
    ) -> Playlist:
        now = int(time.time())
        async with self._lock:
            pl = await asyncio.to_thread(
                self._create_playlist_with_tracks_sync, user_id, name, track_keys
            )
        self._enqueue_cloud(
            "upsert_playlist", pl.share_code, pl.user_id, pl.name, pl.created_at, now
        )
        tracks = await self.get_playlist_tracks(pl.id)
        if tracks:
            self._enqueue_cloud("sync_tracks", tracks, now)
            for idx, tr in enumerate(tracks):
                self._enqueue_cloud(
                    "playlist_track", pl.share_code, tr.key, True, idx, now, None
                )
        return pl

    def _get_user_playlists_tracks_sample_sync(
        self, user_id: int, limit: int = 20
    ) -> list[Track]:
        conn = self._require_conn()
        rows = conn.execute(
            """
            SELECT t.*
            FROM playlist_tracks pt
            JOIN playlists p ON p.id = pt.playlist_id
            JOIN tracks t ON t.key = pt.track_key
            WHERE p.user_id = ?
            GROUP BY t.key
            ORDER BY MAX(pt.added_at) DESC
            LIMIT ?
            """,
            (user_id, limit),
        ).fetchall()
        return [self._row_to_track(r) for r in rows]

    async def get_user_playlists_tracks_sample(
        self, user_id: int, limit: int = 20
    ) -> list[Track]:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_user_playlists_tracks_sample_sync, user_id, limit
            )

    def _get_user_playlists_sync(self, user_id: int) -> list[Playlist]:
        conn = self._require_conn()
        rows = conn.execute(
            """
            SELECT p.id, p.share_code, p.user_id, p.name, p.created_at,
                   COUNT(pt.track_key) AS track_count
            FROM playlists p
            LEFT JOIN playlist_tracks pt ON pt.playlist_id = p.id
            WHERE p.user_id = ?
            GROUP BY p.id
            ORDER BY p.updated_at DESC, p.id DESC
            """,
            (user_id,),
        ).fetchall()
        return [
            Playlist(
                id=int(r["id"]),
                share_code=str(r["share_code"]),
                user_id=int(r["user_id"]),
                name=str(r["name"]),
                track_count=int(r["track_count"]),
                created_at=int(r["created_at"]),
            )
            for r in rows
        ]

    async def get_user_playlists(self, user_id: int) -> list[Playlist]:
        async with self._lock:
            return await asyncio.to_thread(self._get_user_playlists_sync, user_id)

    def _get_playlist_by_id_sync(self, playlist_id: int) -> Playlist | None:
        conn = self._require_conn()
        r = conn.execute(
            """
            SELECT p.id, p.share_code, p.user_id, p.name, p.created_at,
                   COUNT(pt.track_key) AS track_count
            FROM playlists p
            LEFT JOIN playlist_tracks pt ON pt.playlist_id = p.id
            WHERE p.id = ?
            GROUP BY p.id
            """,
            (playlist_id,),
        ).fetchone()
        if not r:
            return None
        return Playlist(
            id=int(r["id"]),
            share_code=str(r["share_code"]),
            user_id=int(r["user_id"]),
            name=str(r["name"]),
            track_count=int(r["track_count"]),
            created_at=int(r["created_at"]),
        )

    async def get_playlist_by_id(self, playlist_id: int) -> Playlist | None:
        async with self._lock:
            return await asyncio.to_thread(self._get_playlist_by_id_sync, playlist_id)

    def _get_playlist_by_share_code_sync(self, share_code: str) -> Playlist | None:
        conn = self._require_conn()
        r = conn.execute(
            """
            SELECT p.id, p.share_code, p.user_id, p.name, p.created_at,
                   COUNT(pt.track_key) AS track_count
            FROM playlists p
            LEFT JOIN playlist_tracks pt ON pt.playlist_id = p.id
            WHERE p.share_code = ?
            GROUP BY p.id
            """,
            (share_code.strip().lower(),),
        ).fetchone()
        if not r:
            return None
        return Playlist(
            id=int(r["id"]),
            share_code=str(r["share_code"]),
            user_id=int(r["user_id"]),
            name=str(r["name"]),
            track_count=int(r["track_count"]),
            created_at=int(r["created_at"]),
        )

    async def get_playlist_by_share_code(self, share_code: str) -> Playlist | None:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_playlist_by_share_code_sync, share_code
            )

    def _toggle_playlist_track_sync(
        self, playlist_id: int, user_id: int, track_key: str
    ) -> tuple[bool | None, str | None, int]:
        conn = self._require_conn()
        owner = conn.execute(
            "SELECT user_id, share_code FROM playlists WHERE id = ?", (playlist_id,)
        ).fetchone()
        if not owner or int(owner["user_id"]) != user_id:
            return None, None, 0
        share_code = str(owner["share_code"])
        exists = conn.execute(
            "SELECT 1 FROM playlist_tracks WHERE playlist_id = ? AND track_key = ?",
            (playlist_id, track_key),
        ).fetchone()
        now = int(time.time())
        if exists:
            conn.execute(
                "DELETE FROM playlist_tracks WHERE playlist_id = ? AND track_key = ?",
                (playlist_id, track_key),
            )
            conn.execute(
                "UPDATE playlists SET updated_at = ? WHERE id = ?", (now, playlist_id)
            )
            conn.commit()
            return False, share_code, 0
        max_pos_row = conn.execute(
            "SELECT COALESCE(MAX(position), -1) AS mp FROM playlist_tracks WHERE playlist_id = ?",
            (playlist_id,),
        ).fetchone()
        next_pos = int(max_pos_row["mp"]) + 1 if max_pos_row else 0
        conn.execute(
            """
            INSERT INTO playlist_tracks (playlist_id, track_key, position, added_at)
            VALUES (?, ?, ?, ?)
            """,
            (playlist_id, track_key, next_pos, now),
        )
        conn.execute(
            "UPDATE playlists SET updated_at = ? WHERE id = ?", (now, playlist_id)
        )
        conn.commit()
        return True, share_code, next_pos

    async def toggle_playlist_track(
        self, playlist_id: int, user_id: int, track_key: str
    ) -> bool | None:
        now = int(time.time())
        async with self._lock:
            added, share_code, pos = await asyncio.to_thread(
                self._toggle_playlist_track_sync, playlist_id, user_id, track_key
            )
        if added is not None and share_code is not None:
            track = await self.get_track(track_key) if added else None
            self._enqueue_cloud(
                "playlist_track", share_code, track_key, added, pos, now, track
            )
        return added

    def _get_playlist_tracks_sync(self, playlist_id: int) -> list[Track]:
        conn = self._require_conn()
        rows = conn.execute(
            """
            SELECT t.*
            FROM playlist_tracks pt
            JOIN tracks t ON t.key = pt.track_key
            WHERE pt.playlist_id = ?
            ORDER BY pt.position ASC, pt.added_at ASC
            """,
            (playlist_id,),
        ).fetchall()
        return [self._row_to_track(r) for r in rows]

    async def get_playlist_tracks(self, playlist_id: int) -> list[Track]:
        async with self._lock:
            return await asyncio.to_thread(self._get_playlist_tracks_sync, playlist_id)

    def _get_track_playlist_ids_sync(self, user_id: int, track_key: str) -> set[int]:
        conn = self._require_conn()
        rows = conn.execute(
            """
            SELECT pt.playlist_id
            FROM playlist_tracks pt
            JOIN playlists p ON p.id = pt.playlist_id
            WHERE p.user_id = ? AND pt.track_key = ?
            """,
            (user_id, track_key),
        ).fetchall()
        return {int(r["playlist_id"]) for r in rows}

    async def get_track_playlist_ids(self, user_id: int, track_key: str) -> set[int]:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_track_playlist_ids_sync, user_id, track_key
            )

    def _clone_playlist_for_user_sync(
        self, source_playlist_id: int, target_user_id: int
    ) -> Playlist | None:
        source = self._get_playlist_by_id_sync(source_playlist_id)
        if not source:
            return None
        tracks = self._get_playlist_tracks_sync(source_playlist_id)
        cloned = self._create_playlist_sync(target_user_id, source.name)
        conn = self._require_conn()
        now = int(time.time())
        conn.executemany(
            """
            INSERT OR IGNORE INTO playlist_tracks (playlist_id, track_key, position, added_at)
            VALUES (?, ?, ?, ?)
            """,
            [(cloned.id, t.key, idx, now) for idx, t in enumerate(tracks)],
        )
        conn.commit()
        return Playlist(
            id=cloned.id,
            share_code=cloned.share_code,
            user_id=target_user_id,
            name=cloned.name,
            track_count=len(tracks),
            created_at=cloned.created_at,
        )

    async def clone_playlist_for_user(
        self, source_playlist_id: int, target_user_id: int
    ) -> Playlist | None:
        async with self._lock:
            cloned = await asyncio.to_thread(
                self._clone_playlist_for_user_sync, source_playlist_id, target_user_id
            )
        if cloned is not None:
            now = int(time.time())
            tracks = await self.get_playlist_tracks(cloned.id)
            self._enqueue_cloud("sync_tracks", tracks, now)
            self._enqueue_cloud(
                "upsert_playlist",
                cloned.share_code,
                cloned.user_id,
                cloned.name,
                cloned.created_at,
                now,
            )
            for idx, tr in enumerate(tracks):
                self._enqueue_cloud(
                    "playlist_track", cloned.share_code, tr.key, True, idx, now, None
                )
        return cloned

    # ------------------------------------------------------------ History & Stats

    def _record_download_sync(
        self, user_id: int, track_key: str, quality: int, now: int
    ) -> None:
        if not user_id:
            return
        conn = self._require_conn()
        conn.execute(
            """
            INSERT INTO download_history (user_id, track_key, quality, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (user_id, track_key, quality, now),
        )
        conn.commit()

    async def record_download(
        self, user_id: int, track_key: str, quality: int
    ) -> None:
        if not user_id:
            return
        now = int(time.time())
        async with self._lock:
            await asyncio.to_thread(
                self._record_download_sync, user_id, track_key, quality, now
            )
        self._enqueue_cloud("record_download", user_id, track_key, quality, now)

    def _get_user_history_sync(self, user_id: int, limit: int = 30) -> list[Track]:
        conn = self._require_conn()
        rows = conn.execute(
            """
            SELECT t.*
            FROM (
                SELECT track_key, MAX(created_at) AS last_at
                FROM download_history
                WHERE user_id = ?
                GROUP BY track_key
                ORDER BY last_at DESC
                LIMIT ?
            ) h
            JOIN tracks t ON t.key = h.track_key
            ORDER BY h.last_at DESC
            """,
            (user_id, limit),
        ).fetchall()
        return [self._row_to_track(r) for r in rows]

    async def get_user_history(self, user_id: int, limit: int = 30) -> list[Track]:
        async with self._lock:
            return await asyncio.to_thread(self._get_user_history_sync, user_id, limit)

    def _get_user_personal_inline_cached_sync(
        self, user_id: int, preferred_quality: int, limit: int = 12
    ) -> list[tuple[Track, str, int]]:
        """Privacy-safe personal cached tracks (Favorites first, then personal History)."""
        conn = self._require_conn()
        favs = self._get_favorites_sync(user_id, limit=limit)
        hist = self._get_user_history_sync(user_id, limit=limit)
        ordered: list[Track] = []
        seen: set[str] = set()
        for t in [*favs, *hist]:
            if t.key not in seen:
                seen.add(t.key)
                ordered.append(t)
        if not ordered:
            return []
        cached_map = self._get_any_cached_audio_batch_sync(ordered, preferred_quality)
        result: list[tuple[Track, str, int]] = []
        for t in ordered:
            hit = cached_map.get(t.key)
            if hit:
                result.append((t, hit[0], hit[1]))
                if len(result) >= limit:
                    break
        return result

    async def get_user_personal_inline_cached(
        self, user_id: int, preferred_quality: int, limit: int = 12
    ) -> list[tuple[Track, str, int]]:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_user_personal_inline_cached_sync,
                user_id,
                preferred_quality,
                limit,
            )

    def _get_top_bot_tracks_sync(self, limit: int = 24) -> list[Track]:
        conn = self._require_conn()
        rows = conn.execute(
            """
            SELECT t.*, COUNT(dh.id) AS dl_count
            FROM download_history dh
            JOIN tracks t ON t.key = dh.track_key
            GROUP BY dh.track_key
            ORDER BY dl_count DESC, MAX(dh.created_at) DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        if rows:
            return [self._row_to_track(r) for r in rows]
        # Fallback to most recently cached tracks if history is still empty
        fallback = conn.execute(
            """
            SELECT DISTINCT t.*
            FROM audio_cache ac
            JOIN tracks t ON t.key = ac.track_key
            ORDER BY ac.created_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [self._row_to_track(r) for r in fallback]

    async def get_top_bot_tracks(self, limit: int = 24) -> list[Track]:
        async with self._lock:
            return await asyncio.to_thread(self._get_top_bot_tracks_sync, limit)

    def _record_search_query_sync(self, user_id: int, query: str, now: int) -> str | None:
        clean = " ".join(query.strip().split())
        if not user_id or len(clean) < 2:
            return None
        trimmed = clean[:120]
        conn = self._require_conn()
        conn.execute(
            "DELETE FROM search_history WHERE user_id = ? AND LOWER(query) = LOWER(?)",
            (user_id, trimmed),
        )
        conn.execute(
            "INSERT INTO search_history (user_id, query, created_at) VALUES (?, ?, ?)",
            (user_id, trimmed, now),
        )
        conn.execute(
            """
            DELETE FROM search_history
            WHERE user_id = ? AND id NOT IN (
                SELECT id FROM search_history
                WHERE user_id = ?
                ORDER BY created_at DESC
                LIMIT 12
            )
            """,
            (user_id, user_id),
        )
        conn.commit()
        return trimmed

    async def record_search_query(self, user_id: int, query: str) -> None:
        now = int(time.time())
        async with self._lock:
            saved = await asyncio.to_thread(
                self._record_search_query_sync, user_id, query, now
            )
        if saved:
            self._enqueue_cloud("record_search_query", user_id, saved, now)

    def _get_recent_search_queries_sync(self, user_id: int, limit: int = 8) -> list[str]:
        conn = self._require_conn()
        rows = conn.execute(
            """
            SELECT query FROM search_history
            WHERE user_id = ?
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (user_id, limit),
        ).fetchall()
        return [str(r["query"]) for r in rows]

    async def get_recent_search_queries(self, user_id: int, limit: int = 8) -> list[str]:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_recent_search_queries_sync, user_id, limit
            )

    def _get_user_stats_sync(self, user_id: int) -> UserStats:
        conn = self._require_conn()
        dl_row = conn.execute(
            """
            SELECT COUNT(*) AS total, COUNT(DISTINCT track_key) AS uniq
            FROM download_history WHERE user_id = ?
            """,
            (user_id,),
        ).fetchone()
        fav_row = conn.execute(
            "SELECT COUNT(*) AS c FROM favorites WHERE user_id = ?", (user_id,)
        ).fetchone()
        pl_row = conn.execute(
            "SELECT COUNT(*) AS c FROM playlists WHERE user_id = ?", (user_id,)
        ).fetchone()
        cache_row = conn.execute(
            "SELECT COUNT(DISTINCT track_key) AS c FROM audio_cache"
        ).fetchone()
        top_artists_rows = conn.execute(
            """
            SELECT t.artist, COUNT(*) AS cnt
            FROM download_history dh
            JOIN tracks t ON t.key = dh.track_key
            WHERE dh.user_id = ? AND t.artist != ''
            GROUP BY LOWER(t.artist)
            ORDER BY cnt DESC
            LIMIT 5
            """,
            (user_id,),
        ).fetchall()
        dur_row = conn.execute(
            """
            SELECT COALESCE(SUM(t.duration), 0) AS total_dur
            FROM download_history dh
            JOIN tracks t ON t.key = dh.track_key
            WHERE dh.user_id = ? AND t.duration > 0
            """,
            (user_id,),
        ).fetchone()
        top_tracks_rows = conn.execute(
            """
            SELECT t.artist, t.title, COUNT(*) AS cnt
            FROM download_history dh
            JOIN tracks t ON t.key = dh.track_key
            WHERE dh.user_id = ?
            GROUP BY dh.track_key
            ORDER BY cnt DESC, MAX(dh.created_at) DESC
            LIMIT 5
            """,
            (user_id,),
        ).fetchall()
        genre_row = conn.execute(
            """
            SELECT t.genre, COUNT(*) AS cnt
            FROM download_history dh
            JOIN tracks t ON t.key = dh.track_key
            WHERE dh.user_id = ? AND t.genre IS NOT NULL AND TRIM(t.genre) != ''
            GROUP BY LOWER(t.genre)
            ORDER BY cnt DESC
            LIMIT 1
            """,
            (user_id,),
        ).fetchone()
        top_tracks = tuple(
            (
                f"{r['artist']} — {r['title']}"
                if r["artist"] and str(r["artist"]).lower() not in str(r["title"]).lower()
                else str(r["title"]),
                int(r["cnt"]),
            )
            for r in top_tracks_rows
        )
        ref_row = conn.execute(
            "SELECT COUNT(*) AS c FROM users WHERE referred_by = ?", (user_id,)
        ).fetchone()
        return UserStats(
            total_downloads=int(dl_row["total"]) if dl_row else 0,
            unique_tracks=int(dl_row["uniq"]) if dl_row else 0,
            favorites_count=int(fav_row["c"]) if fav_row else 0,
            playlists_count=int(pl_row["c"]) if pl_row else 0,
            top_artists=tuple((str(r["artist"]), int(r["cnt"])) for r in top_artists_rows),
            total_cached_tracks=int(cache_row["c"]) if cache_row else 0,
            total_duration_sec=int(dur_row["total_dur"]) if dur_row else 0,
            top_tracks=top_tracks,
            top_genre=str(genre_row["genre"]).strip() if genre_row and genre_row["genre"] else None,
            referrals_count=int(ref_row["c"]) if ref_row else 0,
        )

    async def get_user_stats(self, user_id: int) -> UserStats:
        async with self._lock:
            return await asyncio.to_thread(self._get_user_stats_sync, user_id)

    # ------------------------------------------------------------ KV Store

    def _get_kv_sync(self, key: str) -> str | None:
        conn = self._require_conn()
        row = conn.execute("SELECT value FROM kv_store WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else None

    async def get_kv(self, key: str) -> str | None:
        async with self._lock:
            return await asyncio.to_thread(self._get_kv_sync, key)

    def _set_kv_sync(self, key: str, value: str) -> None:
        conn = self._require_conn()
        conn.execute(
            """
            INSERT INTO kv_store (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            (key, value, int(time.time())),
        )
        conn.commit()

    async def set_kv(self, key: str, value: str) -> None:
        now = int(time.time())
        async with self._lock:
            await asyncio.to_thread(self._set_kv_sync, key, value)
        self._enqueue_cloud("set_kv", key, value, now)

    # ------------------------------------------------------------ Backup & Maintenance

    @staticmethod
    def _track_to_dict(t: Track) -> dict[str, Any]:
        return {
            "key": t.key,
            "raw_id": t.raw_id,
            "provider": t.provider,
            "title": t.title,
            "artist": t.artist,
            "duration": t.duration,
            "url": t.url,
            "thumbnail_url": t.thumbnail_url,
            "album": t.album,
            "artist_id": t.artist_id,
            "genre": t.genre,
        }

    def _export_user_library_sync(self, user_id: int) -> dict[str, Any]:
        favs = self._get_favorites_sync(user_id, limit=500)
        playlists = self._get_user_playlists_sync(user_id)
        pl_dump = []
        for pl in playlists:
            pl_tracks = self._get_playlist_tracks_sync(pl.id)
            pl_dump.append(
                {
                    "name": pl.name,
                    "tracks": [self._track_to_dict(t) for t in pl_tracks],
                }
            )
        return {
            "version": 2,
            "exported_at": int(time.time()),
            "favorites": [self._track_to_dict(t) for t in favs],
            "playlists": pl_dump,
        }

    async def export_user_library(self, user_id: int) -> dict[str, Any]:
        async with self._lock:
            return await asyncio.to_thread(self._export_user_library_sync, user_id)

    def _import_user_library_sync(
        self, user_id: int, payload: dict[str, Any]
    ) -> tuple[int, int]:
        conn = self._require_conn()
        now = int(time.time())

        def _parse_track(item: dict[str, Any]) -> Track | None:
            if not isinstance(item, dict):
                return None
            key = str(item.get("key") or "").strip()
            raw_id = str(item.get("raw_id") or "").strip()
            provider = str(item.get("provider") or "soundcloud").strip()
            title = str(item.get("title") or "").strip()
            artist = str(item.get("artist") or "Неизвестный исполнитель").strip()
            url = str(item.get("url") or "").strip()
            if not key or not raw_id or not title or not url:
                return None
            return Track(
                key=key,
                raw_id=raw_id,
                provider=provider,
                title=title,
                artist=artist,
                duration=int(item.get("duration") or 0),
                url=url,
                thumbnail_url=item.get("thumbnail_url"),
                album=item.get("album"),
                artist_id=item.get("artist_id"),
                genre=item.get("genre"),
            )

        fav_tracks = [
            t
            for item in (payload.get("favorites") or [])
            if (t := _parse_track(item)) is not None
        ]
        if fav_tracks:
            self._save_tracks_sync(fav_tracks)
            conn.executemany(
                "INSERT OR IGNORE INTO favorites (user_id, track_key, created_at) VALUES (?, ?, ?)",
                [(user_id, t.key, now) for t in fav_tracks],
            )

        imported_playlists = 0
        for pl_obj in payload.get("playlists") or []:
            if not isinstance(pl_obj, dict):
                continue
            pl_name = str(pl_obj.get("name") or "").strip()
            if not pl_name:
                continue
            pl_tracks = [
                t
                for item in (pl_obj.get("tracks") or [])
                if (t := _parse_track(item)) is not None
            ]
            if pl_tracks:
                self._save_tracks_sync(pl_tracks)
            new_pl = self._create_playlist_sync(user_id, pl_name)
            conn.executemany(
                """
                INSERT OR IGNORE INTO playlist_tracks (playlist_id, track_key, position, added_at)
                VALUES (?, ?, ?, ?)
                """,
                [(new_pl.id, t.key, idx, now) for idx, t in enumerate(pl_tracks)],
            )
            imported_playlists += 1

        conn.commit()
        return len(fav_tracks), imported_playlists

    async def import_user_library(
        self, user_id: int, payload: dict[str, Any]
    ) -> tuple[int, int]:
        async with self._lock:
            fav_n, pl_n = await asyncio.to_thread(
                self._import_user_library_sync, user_id, payload
            )
        if self.is_cloud_connected and (fav_n > 0 or pl_n > 0):
            now = int(time.time())
            favs = await self.get_favorites(user_id, limit=500)
            if favs:
                self._enqueue_cloud("sync_tracks", favs, now)
                for tr in favs:
                    self._enqueue_cloud("favorite", user_id, tr.key, True, now, None)
            pls = await self.get_user_playlists(user_id)
            for pl in pls:
                self._enqueue_cloud(
                    "upsert_playlist", pl.share_code, pl.user_id, pl.name, pl.created_at, now
                )
                pl_tracks = await self.get_playlist_tracks(pl.id)
                if pl_tracks:
                    self._enqueue_cloud("sync_tracks", pl_tracks, now)
                for idx, tr in enumerate(pl_tracks):
                    self._enqueue_cloud(
                        "playlist_track", pl.share_code, tr.key, True, idx, now, None
                    )
        return fav_n, pl_n

    def _get_local_admin_stats_sync(self, now: int) -> AdminStats:
        conn = self._require_conn()
        day_ago = now - 86400
        week_ago = now - 7 * 86400
        month_ago = now - 30 * 86400
        u = conn.execute(
            """
            SELECT
                COUNT(*) AS total_users,
                SUM(CASE WHEN first_seen_at >= ? THEN 1 ELSE 0 END) AS new_24h,
                SUM(CASE WHEN first_seen_at >= ? THEN 1 ELSE 0 END) AS new_7d,
                SUM(CASE WHEN last_seen_at >= ? THEN 1 ELSE 0 END) AS act_24h,
                SUM(CASE WHEN last_seen_at >= ? THEN 1 ELSE 0 END) AS act_7d,
                SUM(CASE WHEN last_seen_at >= ? THEN 1 ELSE 0 END) AS act_30d,
                SUM(CASE WHEN referred_by IS NOT NULL THEN 1 ELSE 0 END) AS referrals_total
            FROM users
            """,
            (day_ago, week_ago, day_ago, week_ago, month_ago),
        ).fetchone()
        d = conn.execute(
            """
            SELECT
                COUNT(*) AS total_dl,
                SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) AS dl_24h
            FROM download_history
            """,
            (day_ago,),
        ).fetchone()
        cached = int(
            conn.execute("SELECT COUNT(DISTINCT track_key) FROM audio_cache").fetchone()[0]
        )
        favs = int(conn.execute("SELECT COUNT(*) FROM favorites").fetchone()[0])
        pls = int(conn.execute("SELECT COUNT(*) FROM playlists").fetchone()[0])
        return AdminStats(
            total_users=int((u["total_users"] if u else 0) or 0),
            new_users_24h=int((u["new_24h"] if u else 0) or 0),
            new_users_7d=int((u["new_7d"] if u else 0) or 0),
            active_users_24h=int((u["act_24h"] if u else 0) or 0),
            active_users_7d=int((u["act_7d"] if u else 0) or 0),
            active_users_30d=int((u["act_30d"] if u else 0) or 0),
            total_downloads=int((d["total_dl"] if d else 0) or 0),
            downloads_24h=int((d["dl_24h"] if d else 0) or 0),
            cached_tracks=cached,
            favorites_count=favs,
            playlists_count=pls,
            db_backend="Локальный SQLite",
            cloud_connected=False,
            cloud_latency_ms=None,
            pending_sync_jobs=self.pending_sync_jobs,
            referrals_total=int((u["referrals_total"] if u else 0) or 0),
        )

    async def get_admin_stats(self) -> AdminStats:
        now = int(time.time())
        if self.cloud_db is not None and self._cloud_ready:
            try:
                stats = await self.cloud_db.get_admin_stats(now)
                return replace(
                    stats,
                    pending_sync_jobs=max(stats.pending_sync_jobs, self.pending_sync_jobs),
                )
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Cloud admin stats failed, using local fallback: %s", exc)
        async with self._lock:
            return await asyncio.to_thread(self._get_local_admin_stats_sync, now)

    def _get_admin_top_tracks_sync(
        self, hours: int = 168, limit: int = 10
    ) -> list[tuple[Track, int]]:
        conn = self._require_conn()
        cutoff = int(time.time()) - max(1, hours) * 3600
        rows = conn.execute(
            """
            SELECT t.*, COUNT(*) AS dl_cnt
            FROM download_history dh
            JOIN tracks t ON t.key = dh.track_key
            WHERE dh.created_at >= ?
            GROUP BY dh.track_key
            ORDER BY dl_cnt DESC
            LIMIT ?
            """,
            (cutoff, limit),
        ).fetchall()
        return [(self._row_to_track(r), int(r["dl_cnt"])) for r in rows]

    async def get_admin_top_tracks(
        self, hours: int = 168, limit: int = 10
    ) -> list[tuple[Track, int]]:
        if self.cloud_db is not None and self._cloud_ready:
            cutoff = int(time.time()) - max(1, hours) * 3600
            try:
                cloud_res = await self.cloud_db.get_admin_top_tracks(cutoff, limit=limit)
                if cloud_res is not None:
                    return cloud_res
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Cloud admin top tracks failed, using local fallback: %s", exc)
        async with self._lock:
            return await asyncio.to_thread(self._get_admin_top_tracks_sync, hours, limit)

    def _get_admin_top_queries_sync(
        self, hours: int = 168, limit: int = 8
    ) -> list[tuple[str, int]]:
        conn = self._require_conn()
        cutoff = int(time.time()) - max(1, hours) * 3600
        rows = conn.execute(
            """
            SELECT query, COUNT(*) AS cnt
            FROM search_history
            WHERE created_at >= ?
            GROUP BY LOWER(query)
            ORDER BY cnt DESC
            LIMIT ?
            """,
            (cutoff, limit),
        ).fetchall()
        return [(str(r["query"]), int(r["cnt"])) for r in rows]

    async def get_admin_top_queries(
        self, hours: int = 168, limit: int = 8
    ) -> list[tuple[str, int]]:
        if self.cloud_db is not None and self._cloud_ready:
            cutoff = int(time.time()) - max(1, hours) * 3600
            try:
                cloud_res = await self.cloud_db.get_admin_top_queries(cutoff, limit=limit)
                if cloud_res is not None:
                    return cloud_res
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Cloud admin top queries failed, using local fallback: %s", exc)
        async with self._lock:
            return await asyncio.to_thread(self._get_admin_top_queries_sync, hours, limit)

    def _get_all_user_ids_sync(self) -> list[int]:
        conn = self._require_conn()
        rows = conn.execute("SELECT user_id FROM users ORDER BY last_seen_at DESC").fetchall()
        return [int(r["user_id"]) for r in rows if int(r["user_id"]) > 0]

    async def get_all_user_ids(self) -> list[int]:
        async with self._lock:
            return await asyncio.to_thread(self._get_all_user_ids_sync)

    def _get_admin_growth_analytics_sync(
        self, days: int = 30
    ) -> tuple[list[tuple[str, int]], list[tuple[str, int]], int]:
        """Return (traffic_sources, top_referrers, total_referrals)."""
        conn = self._require_conn()
        cutoff = int(time.time()) - max(1, days) * 86400
        src_rows = conn.execute(
            """
            SELECT COALESCE(NULLIF(TRIM(source), ''), 'direct') AS src, COUNT(*) AS cnt
            FROM users
            WHERE first_seen_at >= ?
            GROUP BY src
            ORDER BY cnt DESC
            """,
            (cutoff,),
        ).fetchall()
        top_ref_rows = conn.execute(
            """
            SELECT u.referred_by,
                   COALESCE(ref.first_name, ref.username, CAST(u.referred_by AS TEXT)) AS name,
                   COUNT(*) AS cnt
            FROM users u
            LEFT JOIN users ref ON ref.user_id = u.referred_by
            WHERE u.referred_by IS NOT NULL
            GROUP BY u.referred_by
            ORDER BY cnt DESC
            LIMIT 8
            """
        ).fetchall()
        total_refs_row = conn.execute(
            "SELECT COUNT(*) FROM users WHERE referred_by IS NOT NULL"
        ).fetchone()
        return (
            [(str(r["src"]), int(r["cnt"])) for r in src_rows],
            [(str(r["name"]), int(r["cnt"])) for r in top_ref_rows],
            int(total_refs_row[0]) if total_refs_row else 0,
        )

    async def get_admin_growth_analytics(
        self, days: int = 30
    ) -> tuple[list[tuple[str, int]], list[tuple[str, int]], int]:
        if self.cloud_db is not None and self._cloud_ready:
            cutoff = int(time.time()) - max(1, days) * 86400
            try:
                cloud_res = await self.cloud_db.get_admin_growth_analytics(cutoff)
                if cloud_res is not None:
                    return cloud_res
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Cloud admin growth analytics failed, using local fallback: %s", exc)
        async with self._lock:
            return await asyncio.to_thread(self._get_admin_growth_analytics_sync, days)

    def _prune_old_data_sync(self) -> dict[str, int]:
        conn = self._require_conn()
        now = int(time.time())
        c1 = conn.execute(
            "DELETE FROM search_sessions WHERE created_at < ?", (now - 86400,)
        ).rowcount
        c2 = conn.execute(
            "DELETE FROM cleanup_messages WHERE created_at < ?", (now - 172800,)
        ).rowcount
        # Prune unreferenced stale tracks older than 30 days to keep DB compact
        c3 = conn.execute(
            """
            DELETE FROM tracks
            WHERE updated_at < ?
              AND key NOT IN (SELECT track_key FROM audio_cache)
              AND key NOT IN (SELECT track_key FROM audio_fx_cache)
              AND key NOT IN (SELECT track_key FROM favorites)
              AND key NOT IN (SELECT track_key FROM playlist_tracks)
              AND key NOT IN (SELECT track_key FROM download_history)
            """,
            (now - 30 * 86400,),
        ).rowcount
        conn.commit()
        return {"sessions": c1, "cleanup": c2, "tracks": c3}

    async def prune_old_data(self) -> dict[str, int]:
        async with self._lock:
            return await asyncio.to_thread(self._prune_old_data_sync)

    def _get_health_metrics_sync(self) -> dict[str, Any]:
        conn = self._require_conn()
        return {
            "db_ok": True,
            "tracks_count": int(
                conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
            ),
            "cached_audio_count": int(
                conn.execute("SELECT COUNT(*) FROM audio_cache").fetchone()[0]
            ),
            "cached_fx_count": int(
                conn.execute("SELECT COUNT(*) FROM audio_fx_cache").fetchone()[0]
            ),
            "users_count": int(
                conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            ),
            "favorites_count": int(
                conn.execute("SELECT COUNT(*) FROM favorites").fetchone()[0]
            ),
            "playlists_count": int(
                conn.execute("SELECT COUNT(*) FROM playlists").fetchone()[0]
            ),
            "cloud_connected": self.is_cloud_connected,
            "cloud_backend": self.cloud_db.backend_name if self.cloud_db else "local",
            "pending_sync_jobs": self.pending_sync_jobs,
        }

    async def get_health_metrics(self) -> dict[str, Any]:
        try:
            await asyncio.wait_for(self._lock.acquire(), timeout=1.0)
        except asyncio.TimeoutError:
            return {
                "db_ok": True,
                "hydrating": True,
                "cloud_connected": self.is_cloud_connected,
                "cloud_backend": self.cloud_db.backend_name if self.cloud_db else "local",
                "pending_sync_jobs": self.pending_sync_jobs,
            }
        try:
            return await asyncio.to_thread(self._get_health_metrics_sync)
        except Exception:  # noqa: BLE001
            return {"db_ok": False}
        finally:
            self._lock.release()
