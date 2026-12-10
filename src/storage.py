"""SQLite v2 persistence: tracks, caches, user settings, library, playlists, history, and stats."""

from __future__ import annotations

import asyncio
import json
import secrets
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.models import (
    ALLOWED_QUALITIES,
    Playlist,
    Track,
    UserSettings,
    UserStats,
    make_track_fingerprint,
)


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


class Storage:
    """Thread-safe async wrapper around SQLite (WAL mode) with safe auto-migrations."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = asyncio.Lock()
        self._conn: sqlite3.Connection | None = None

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
                updated_at INTEGER NOT NULL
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
                quick_download INTEGER NOT NULL DEFAULT 0,
                show_track_actions INTEGER NOT NULL DEFAULT 1,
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
            """
        )

        # Safe forward migrations for databases upgraded from v1
        self._ensure_column(self._conn, "tracks", "extra_urls_json", "TEXT NOT NULL DEFAULT '[]'")
        self._ensure_column(self._conn, "tracks", "artist_id", "TEXT")
        self._ensure_column(self._conn, "tracks", "genre", "TEXT")
        self._ensure_column(self._conn, "tracks", "play_count", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column(self._conn, "tracks", "like_count", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column(self._conn, "tracks", "stream_url", "TEXT")

        self._ensure_column(self._conn, "user_settings", "auto_clean", "INTEGER NOT NULL DEFAULT 1")
        self._ensure_column(self._conn, "user_settings", "quick_download", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column(
            self._conn, "user_settings", "show_track_actions", "INTEGER NOT NULL DEFAULT 1"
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

    async def init(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self._init_sync)

    async def close(self) -> None:
        async with self._lock:
            if self._conn is not None:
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
        )

    # ------------------------------------------------------------------ Tracks

    def _save_tracks_sync(self, tracks: list[Track]) -> None:
        conn = self._require_conn()
        now = int(time.time())
        conn.executemany(
            """
            INSERT INTO tracks (
                key, raw_id, provider, title, artist, duration, url,
                thumbnail_url, album, extra_urls_json,
                artist_id, genre, play_count, like_count, stream_url, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    now,
                )
                for t in tracks
            ],
        )
        conn.commit()

    async def save_tracks(self, tracks: list[Track]) -> None:
        if not tracks:
            return
        async with self._lock:
            await asyncio.to_thread(self._save_tracks_sync, tracks)

    def _get_track_sync(self, key: str) -> Track | None:
        conn = self._require_conn()
        row = conn.execute("SELECT * FROM tracks WHERE key = ?", (key,)).fetchone()
        return self._row_to_track(row) if row else None

    async def get_track(self, key: str) -> Track | None:
        async with self._lock:
            return await asyncio.to_thread(self._get_track_sync, key)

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
        async with self._lock:
            return await asyncio.to_thread(self._get_tracks_by_keys_sync, keys)

    # ------------------------------------------------------------ Audio cache

    def _get_cached_audio_sync(self, track_key: str, quality: int) -> str | None:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT file_id FROM audio_cache WHERE track_key = ? AND quality = ?",
            (track_key, quality),
        ).fetchone()
        return str(row["file_id"]) if row else None

    async def get_cached_audio(self, track_key: str, quality: int) -> str | None:
        async with self._lock:
            return await asyncio.to_thread(self._get_cached_audio_sync, track_key, quality)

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
        async with self._lock:
            return await asyncio.to_thread(
                self._get_cached_audio_for_track_sync, track, quality
            )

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
        async with self._lock:
            await asyncio.to_thread(
                self._save_cached_audio_sync, track_key, quality, file_id, file_size, track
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
        async with self._lock:
            await asyncio.to_thread(
                self._delete_cached_audio_sync, track_key, quality, track
            )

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
        self, track_key: str, fx_name: str, file_id: str, file_size: int
    ) -> None:
        conn = self._require_conn()
        now = int(time.time())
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
        async with self._lock:
            await asyncio.to_thread(
                self._save_cached_fx_sync, track_key, fx_name, file_id, file_size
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

    # ------------------------------------------------------------ User settings

    def _get_user_settings_sync(
        self, user_id: int, default_quality: int = 192
    ) -> UserSettings:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT quality, auto_clean, quick_download, show_track_actions FROM user_settings WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if not row:
            return UserSettings(user_id=user_id, quality=default_quality)
        q = int(row["quality"]) if int(row["quality"]) in ALLOWED_QUALITIES else default_quality
        return UserSettings(
            user_id=user_id,
            quality=q,
            auto_clean=bool(int(row["auto_clean"])) if row["auto_clean"] is not None else True,
            quick_download=bool(int(row["quick_download"])) if row["quick_download"] is not None else False,
            show_track_actions=bool(int(row["show_track_actions"])) if row["show_track_actions"] is not None else True,
        )

    async def get_user_settings(
        self, user_id: int, default_quality: int = 192
    ) -> UserSettings:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_user_settings_sync, user_id, default_quality
            )

    def _get_user_quality_sync(self, user_id: int, default_quality: int) -> int:
        return self._get_user_settings_sync(user_id, default_quality).quality

    async def get_user_quality(self, user_id: int, default_quality: int) -> int:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_user_quality_sync, user_id, default_quality
            )

    def _set_user_quality_sync(self, user_id: int, quality: int) -> None:
        if quality not in ALLOWED_QUALITIES:
            raise ValueError(f"Unsupported quality: {quality}")
        conn = self._require_conn()
        now = int(time.time())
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

    async def set_user_quality(self, user_id: int, quality: int) -> None:
        async with self._lock:
            await asyncio.to_thread(self._set_user_quality_sync, user_id, quality)

    def _get_user_auto_clean_sync(self, user_id: int, default: bool = True) -> bool:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT auto_clean FROM user_settings WHERE user_id = ?", (user_id,)
        ).fetchone()
        if row is None or row["auto_clean"] is None:
            return default
        return bool(int(row["auto_clean"]))

    async def get_user_auto_clean(self, user_id: int, default: bool = True) -> bool:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_user_auto_clean_sync, user_id, default
            )

    def _set_user_auto_clean_sync(
        self, user_id: int, enabled: bool, default_quality: int = 192
    ) -> None:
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

    async def set_user_auto_clean(
        self, user_id: int, enabled: bool, default_quality: int = 192
    ) -> None:
        async with self._lock:
            await asyncio.to_thread(
                self._set_user_auto_clean_sync, user_id, enabled, default_quality
            )

    def _toggle_user_auto_clean_sync(
        self, user_id: int, default_quality: int = 192
    ) -> bool:
        current = self._get_user_auto_clean_sync(user_id, default=True)
        new_value = not current
        self._set_user_auto_clean_sync(user_id, new_value, default_quality=default_quality)
        return new_value

    async def toggle_user_auto_clean(
        self, user_id: int, default_quality: int = 192
    ) -> bool:
        async with self._lock:
            return await asyncio.to_thread(
                self._toggle_user_auto_clean_sync, user_id, default_quality
            )

    def _toggle_quick_download_sync(
        self, user_id: int, default_quality: int = 192
    ) -> bool:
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
        return new_val

    async def toggle_quick_download(
        self, user_id: int, default_quality: int = 192
    ) -> bool:
        async with self._lock:
            return await asyncio.to_thread(
                self._toggle_quick_download_sync, user_id, default_quality
            )

    def _toggle_track_actions_sync(
        self, user_id: int, default_quality: int = 192
    ) -> bool:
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
        return new_val

    async def toggle_track_actions(
        self, user_id: int, default_quality: int = 192
    ) -> bool:
        async with self._lock:
            return await asyncio.to_thread(
                self._toggle_track_actions_sync, user_id, default_quality
            )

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
        async with self._lock:
            return await asyncio.to_thread(self._toggle_favorite_sync, user_id, track_key)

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

    def _create_playlist_sync(self, user_id: int, name: str) -> Playlist:
        conn = self._require_conn()
        clean_name = " ".join(name.strip().split())[:48] or "Мой плейлист"
        now = int(time.time())
        share_code = secrets.token_urlsafe(6).replace("-", "").replace("_", "")[:8].lower()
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

    async def create_playlist(self, user_id: int, name: str) -> Playlist:
        async with self._lock:
            return await asyncio.to_thread(self._create_playlist_sync, user_id, name)

    def _delete_playlist_sync(self, playlist_id: int, user_id: int) -> bool:
        conn = self._require_conn()
        cur = conn.execute(
            "DELETE FROM playlists WHERE id = ? AND user_id = ?",
            (playlist_id, user_id),
        )
        conn.commit()
        return cur.rowcount > 0

    async def delete_playlist(self, playlist_id: int, user_id: int) -> bool:
        async with self._lock:
            return await asyncio.to_thread(
                self._delete_playlist_sync, playlist_id, user_id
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
    ) -> bool | None:
        conn = self._require_conn()
        owner = conn.execute(
            "SELECT user_id FROM playlists WHERE id = ?", (playlist_id,)
        ).fetchone()
        if not owner or int(owner["user_id"]) != user_id:
            return None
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
            return False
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
        return True

    async def toggle_playlist_track(
        self, playlist_id: int, user_id: int, track_key: str
    ) -> bool | None:
        async with self._lock:
            return await asyncio.to_thread(
                self._toggle_playlist_track_sync, playlist_id, user_id, track_key
            )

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
            return await asyncio.to_thread(
                self._clone_playlist_for_user_sync, source_playlist_id, target_user_id
            )

    # ------------------------------------------------------------ History & Stats

    def _record_download_sync(
        self, user_id: int, track_key: str, quality: int
    ) -> None:
        if not user_id:
            return
        conn = self._require_conn()
        now = int(time.time())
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
        async with self._lock:
            await asyncio.to_thread(
                self._record_download_sync, user_id, track_key, quality
            )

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

    def _record_search_query_sync(self, user_id: int, query: str) -> None:
        clean = " ".join(query.strip().split())
        if not user_id or len(clean) < 2:
            return
        conn = self._require_conn()
        now = int(time.time())
        conn.execute(
            "DELETE FROM search_history WHERE user_id = ? AND LOWER(query) = LOWER(?)",
            (user_id, clean),
        )
        conn.execute(
            "INSERT INTO search_history (user_id, query, created_at) VALUES (?, ?, ?)",
            (user_id, clean[:120], now),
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

    async def record_search_query(self, user_id: int, query: str) -> None:
        async with self._lock:
            await asyncio.to_thread(self._record_search_query_sync, user_id, query)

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
        return UserStats(
            total_downloads=int(dl_row["total"]) if dl_row else 0,
            unique_tracks=int(dl_row["uniq"]) if dl_row else 0,
            favorites_count=int(fav_row["c"]) if fav_row else 0,
            playlists_count=int(pl_row["c"]) if pl_row else 0,
            top_artists=tuple((str(r["artist"]), int(r["cnt"])) for r in top_artists_rows),
            total_cached_tracks=int(cache_row["c"]) if cache_row else 0,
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
        async with self._lock:
            await asyncio.to_thread(self._set_kv_sync, key, value)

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
            artist = str(item.get("artist") or "SoundCloud").strip()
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
            return await asyncio.to_thread(
                self._import_user_library_sync, user_id, payload
            )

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
                conn.execute("SELECT COUNT(*) FROM user_settings").fetchone()[0]
            ),
            "favorites_count": int(
                conn.execute("SELECT COUNT(*) FROM favorites").fetchone()[0]
            ),
            "playlists_count": int(
                conn.execute("SELECT COUNT(*) FROM playlists").fetchone()[0]
            ),
        }

    async def get_health_metrics(self) -> dict[str, Any]:
        try:
            async with self._lock:
                return await asyncio.to_thread(self._get_health_metrics_sync)
        except Exception:  # noqa: BLE001
            return {"db_ok": False}
