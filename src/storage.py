"""SQLite persistence for tracks, Telegram file_id cache, user quality, and search sessions."""

from __future__ import annotations

import asyncio
import json
import secrets
import sqlite3
import time
from pathlib import Path

from src.models import ALLOWED_QUALITIES, Track, make_track_fingerprint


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
                extra_urls_json TEXT NOT NULL DEFAULT '[]',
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

            CREATE TABLE IF NOT EXISTS user_settings (
                user_id INTEGER PRIMARY KEY,
                quality INTEGER NOT NULL,
                auto_clean INTEGER NOT NULL DEFAULT 1,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS cleanup_messages (
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                PRIMARY KEY (chat_id, message_id)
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
        cols = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(tracks)").fetchall()
        }
        if "extra_urls_json" not in cols:
            self._conn.execute(
                "ALTER TABLE tracks ADD COLUMN extra_urls_json TEXT NOT NULL DEFAULT '[]'"
            )
        user_cols = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(user_settings)").fetchall()
        }
        if "auto_clean" not in user_cols:
            self._conn.execute(
                "ALTER TABLE user_settings ADD COLUMN auto_clean INTEGER NOT NULL DEFAULT 1"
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
        raw_extra = row["extra_urls_json"] if "extra_urls_json" in row.keys() else "[]"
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
        )

    def _save_tracks_sync(self, tracks: list[Track]) -> None:
        conn = self._require_conn()
        now = int(time.time())
        conn.executemany(
            """
            INSERT INTO tracks (
                key, raw_id, provider, title, artist, duration, url, thumbnail_url, album, extra_urls_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                title = excluded.title,
                artist = excluded.artist,
                duration = excluded.duration,
                url = excluded.url,
                thumbnail_url = excluded.thumbnail_url,
                album = excluded.album,
                extra_urls_json = excluded.extra_urls_json,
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

        # Also check fingerprint cache in one batch for tracks not hit by track_key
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

    def _track_cleanup_messages_sync(self, chat_id: int, message_ids: list[int]) -> None:
        clean_ids = [int(mid) for mid in message_ids if mid]
        if not clean_ids:
            return
        conn = self._require_conn()
        now = int(time.time())
        cutoff = now - 172800  # 48h Telegram delete_message window
        conn.execute("DELETE FROM cleanup_messages WHERE created_at < ?", (cutoff,))
        conn.executemany(
            """
            INSERT OR REPLACE INTO cleanup_messages (chat_id, message_id, created_at)
            VALUES (?, ?, ?)
            """,
            [(chat_id, mid, now) for mid in clean_ids],
        )
        conn.execute(
            """
            DELETE FROM cleanup_messages
            WHERE chat_id = ? AND message_id NOT IN (
                SELECT message_id FROM cleanup_messages
                WHERE chat_id = ?
                ORDER BY created_at DESC, message_id DESC
                LIMIT 50
            )
            """,
            (chat_id, chat_id),
        )
        conn.commit()

    async def track_cleanup_messages(self, chat_id: int, message_ids: list[int]) -> None:
        async with self._lock:
            await asyncio.to_thread(
                self._track_cleanup_messages_sync, chat_id, message_ids
            )

    def _pop_cleanup_messages_sync(self, chat_id: int) -> list[int]:
        conn = self._require_conn()
        cutoff = int(time.time()) - 172800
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

    async def pop_cleanup_messages(self, chat_id: int) -> list[int]:
        async with self._lock:
            return await asyncio.to_thread(self._pop_cleanup_messages_sync, chat_id)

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
