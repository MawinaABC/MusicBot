"""SQLite persistence for tracks, Telegram file_id cache, user quality, and search sessions."""

from __future__ import annotations

import asyncio
import json
import secrets
import sqlite3
import time
from pathlib import Path

from src.models import ALLOWED_QUALITIES, Track


class Storage:
    """Thread-safe async wrapper around SQLite."""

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
        return conn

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

            CREATE TABLE IF NOT EXISTS user_settings (
                user_id INTEGER PRIMARY KEY,
                quality INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS search_sessions (
                sid TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                query TEXT NOT NULL,
                provider TEXT NOT NULL,
                track_keys_json TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_audio_cache_created_at
                ON audio_cache (created_at DESC);
            """
        )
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
        )

    def _save_tracks_sync(self, tracks: list[Track]) -> None:
        conn = self._require_conn()
        now = int(time.time())
        conn.executemany(
            """
            INSERT INTO tracks (
                key, raw_id, provider, title, artist, duration, url, thumbnail_url, album, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                title = excluded.title,
                artist = excluded.artist,
                duration = excluded.duration,
                url = excluded.url,
                thumbnail_url = excluded.thumbnail_url,
                album = excluded.album,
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

    def _save_cached_audio_sync(
        self, track_key: str, quality: int, file_id: str, file_size: int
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
        conn.commit()

    async def save_cached_audio(
        self, track_key: str, quality: int, file_id: str, file_size: int
    ) -> None:
        async with self._lock:
            await asyncio.to_thread(
                self._save_cached_audio_sync, track_key, quality, file_id, file_size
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

    def _get_user_quality_sync(self, user_id: int, default_quality: int) -> int:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT quality FROM user_settings WHERE user_id = ?", (user_id,)
        ).fetchone()
        if row and int(row["quality"]) in ALLOWED_QUALITIES:
            return int(row["quality"])
        return default_quality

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

    def _create_search_session_sync(
        self, user_id: int, query: str, provider: str, track_keys: list[str]
    ) -> str:
        conn = self._require_conn()
        now = int(time.time())
        cutoff = now - 86400  # 24h TTL
        conn.execute("DELETE FROM search_sessions WHERE created_at < ?", (cutoff,))
        sid = secrets.token_hex(4)  # 8 chars
        conn.execute(
            """
            INSERT INTO search_sessions (sid, user_id, query, provider, track_keys_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (sid, user_id, query, provider, json.dumps(track_keys), now),
        )
        conn.commit()
        return sid

    async def create_search_session(
        self, user_id: int, query: str, provider: str, track_keys: list[str]
    ) -> str:
        async with self._lock:
            return await asyncio.to_thread(
                self._create_search_session_sync, user_id, query, provider, track_keys
            )

    def _get_search_session_sync(
        self, sid: str
    ) -> tuple[int, str, str, list[str]] | None:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT user_id, query, provider, track_keys_json FROM search_sessions WHERE sid = ?",
            (sid,),
        ).fetchone()
        if not row:
            return None
        return (
            int(row["user_id"]),
            str(row["query"]),
            str(row["provider"]),
            list(json.loads(row["track_keys_json"])),
        )

    async def get_search_session(
        self, sid: str
    ) -> tuple[int, str, str, list[str]] | None:
        async with self._lock:
            return await asyncio.to_thread(self._get_search_session_sync, sid)
