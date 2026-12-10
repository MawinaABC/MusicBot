"""Tests for SQLite v2 library, playlists, backup, group-safe auto-clean, self-healing, inline privacy & middlewares."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendAudio

from src.config import Settings
from src.handlers.delivery import deliver_track
from src.handlers.inline import on_inline_query
from src.keyboards import (
    build_add_to_playlist_keyboard,
    build_audio_action_keyboard,
    build_charts_keyboard,
    build_favorites_keyboard,
    build_fx_studio_keyboard,
    build_history_keyboard,
    build_lyrics_keyboard,
    build_main_hub_keyboard,
    build_playlist_detail_keyboard,
    build_playlists_keyboard,
    build_quality_settings_keyboard,
    build_search_keyboard,
    build_stop_batch_keyboard,
    build_track_quality_keyboard,
)
from src.middlewares import PendingInputStore, RateLimitMiddleware
from src.models import DownloadResult, Playlist, Track, make_track_key
from src.storage import Storage


def _make_settings(db_path: Path) -> Settings:
    return Settings(
        bot_token="123:test",
        bot_mode="polling",
        effective_mode="polling",
        webhook_url=None,
        webhook_secret="secret",
        webhook_path="/webhook/test",
        host="127.0.0.1",
        port=10000,
        default_quality=192,
        max_duration_sec=900,
        max_file_size_mb=48,
        search_limit=24,
        page_size=6,
        db_path=db_path,
        proxy_url=None,
        cookies_file=None,
        keep_alive_enabled=False,
        keep_alive_interval_sec=600,
        keep_alive_url=None,
        enable_health_server=False,
    )


def _track(raw_id: str, title: str = "Song", artist: str = "Artist") -> Track:
    return Track(
        key=make_track_key("soundcloud", raw_id),
        raw_id=raw_id,
        provider="soundcloud",
        title=title,
        artist=artist,
        duration=200,
        url=f"https://soundcloud.com/a/{raw_id}",
    )


@pytest.mark.asyncio
async def test_storage_v1_to_v2_migration_and_full_library(tmp_path: Path) -> None:
    # Seed a legacy v1 SQLite database first to verify zero-failure forward migration
    db_path = tmp_path / "legacy_v1.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE tracks (
            key TEXT PRIMARY KEY, raw_id TEXT NOT NULL, provider TEXT NOT NULL,
            title TEXT NOT NULL, artist TEXT NOT NULL, duration INTEGER NOT NULL,
            url TEXT NOT NULL, thumbnail_url TEXT, album TEXT, updated_at INTEGER NOT NULL
        );
        CREATE TABLE user_settings (
            user_id INTEGER PRIMARY KEY, quality INTEGER NOT NULL, updated_at INTEGER NOT NULL
        );
        CREATE TABLE cleanup_messages (
            chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, created_at INTEGER NOT NULL,
            PRIMARY KEY (chat_id, message_id)
        );
        CREATE TABLE search_sessions (
            sid TEXT PRIMARY KEY, user_id INTEGER NOT NULL, query TEXT NOT NULL,
            provider TEXT NOT NULL, track_keys_json TEXT NOT NULL, created_at INTEGER NOT NULL
        );
        """
    )
    conn.commit()
    conn.close()

    storage = Storage(db_path)
    await storage.init()
    try:
        t1 = _track("t1", "Кукушка", "Кино")
        t2 = _track("t2", "Yesterday", "The Beatles")
        await storage.save_tracks([t1, t2])

        # Favorites
        assert await storage.toggle_favorite(10, t1.key) is True
        assert await storage.is_favorite(10, t1.key) is True
        assert [t.key for t in await storage.get_favorites(10)] == [t1.key]

        # Playlists + sharing + cloning
        pl = await storage.create_playlist(10, "В дорогу")
        assert await storage.toggle_playlist_track(pl.id, 10, t1.key) is True
        assert await storage.toggle_playlist_track(pl.id, 10, t2.key) is True
        by_code = await storage.get_playlist_by_share_code(pl.share_code)
        assert by_code is not None and by_code.track_count == 2

        cloned = await storage.clone_playlist_for_user(pl.id, 20)
        assert cloned is not None and cloned.user_id == 20 and cloned.track_count == 2
        assert len(await storage.get_playlist_tracks(cloned.id)) == 2

        # History, search queries & stats
        await storage.record_download(10, t1.key, 192)
        await storage.record_download(10, t1.key, 192)
        await storage.record_download(10, t2.key, 320)
        await storage.record_search_query(10, "Кукушка")
        assert await storage.get_recent_search_queries(10) == ["Кукушка"]
        stats = await storage.get_user_stats(10)
        assert stats.total_downloads == 3
        assert stats.unique_tracks == 2
        assert stats.favorites_count == 1
        assert stats.playlists_count == 1
        assert stats.top_artists[0][0] == "Кино"

        # Export & Import library to a fresh user 30
        dump = await storage.export_user_library(10)
        fav_n, pl_n = await storage.import_user_library(30, dump)
        assert fav_n == 1 and pl_n == 1
        assert len(await storage.get_favorites(30)) == 1
        assert len(await storage.get_user_playlists(30)) == 1

        # Group-safe Auto-Clean isolation (user 10 vs user 20 in same group chat 500)
        await storage.track_cleanup_messages(500, [101, 102], user_id=10)
        await storage.track_cleanup_messages(500, [201, 202], user_id=20)
        popped_10 = await storage.pop_cleanup_messages(500, user_id=10)
        assert popped_10 == [101, 102]
        popped_20 = await storage.pop_cleanup_messages(500, user_id=20)
        assert popped_20 == [201, 202]

        # Health metrics
        metrics = await storage.get_health_metrics()
        assert metrics["db_ok"] is True
        assert metrics["tracks_count"] == 2
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_self_healing_stale_file_id_redownloads(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "heal.db")
    await storage.init()
    settings = _make_settings(tmp_path / "heal.db")
    track = _track("heal1", "Heal Song", "Artist")
    await storage.save_tracks([track])
    await storage.save_cached_audio(track.key, 192, "stale_fid_broken", 12345, track=track)

    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    audio_file = dl_dir / "track.mp3"
    audio_file.write_bytes(b"ID3-fresh-audio")

    downloader = MagicMock()
    downloader.get_track_lock.return_value = asyncio.Lock()
    downloader.download = AsyncMock(
        return_value=DownloadResult(
            file_path=audio_file,
            filename="Artist - Heal Song.mp3",
            quality=192,
            file_size=audio_file.stat().st_size,
            duration=200,
            temp_dir=dl_dir,
            actual_bitrate=192,
            codec="MP3",
        )
    )

    call_idx = 0

    async def _answer_audio(**kwargs):
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            raise TelegramBadRequest(
                method=SendAudio(chat_id=1, audio="stale_fid_broken"),
                message="Bad Request: wrong file identifier",
            )
        return SimpleNamespace(audio=SimpleNamespace(file_id="fresh_fid_ok"))

    status_msg = SimpleNamespace(message_id=55, delete=AsyncMock(), edit_text=AsyncMock())
    message = SimpleNamespace(
        message_id=54,
        chat=SimpleNamespace(id=999),
        answer=AsyncMock(return_value=status_msg),
        answer_audio=AsyncMock(side_effect=_answer_audio),
    )
    bot = SimpleNamespace(send_chat_action=AsyncMock(), delete_message=AsyncMock())

    try:
        ok = await deliver_track(
            message=message,
            bot=bot,
            user_id=77,
            track=track,
            quality=192,
            storage=storage,
            downloader=downloader,
            settings=settings,
        )
        assert ok is True
        assert call_idx == 2
        assert await storage.get_cached_audio(track.key, 192) == "fresh_fid_ok"
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_inline_empty_query_is_private_per_user(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "priv.db")
    await storage.init()
    settings = _make_settings(tmp_path / "priv.db")
    t_secret = _track("sec1", "Secret Song", "Private Artist")
    await storage.save_tracks([t_secret])
    await storage.save_cached_audio(t_secret.key, 192, "fid_secret", 5000, track=t_secret)
    await storage.record_download(111, t_secret.key, 192)  # User 111 downloaded it

    # User 222 opens empty inline query -> MUST NOT see User 111's track!
    iq_222 = SimpleNamespace(
        query="",
        from_user=SimpleNamespace(id=222),
        bot=SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="testbot"))),
        answer=AsyncMock(),
    )
    # User 111 opens empty inline query -> SHOULD see their own cached track!
    iq_111 = SimpleNamespace(
        query="",
        from_user=SimpleNamespace(id=111),
        bot=SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="testbot"))),
        answer=AsyncMock(),
    )
    try:
        await on_inline_query(iq_222, MagicMock(), storage, settings, bot_username="testbot")
        assert iq_222.answer.await_args.kwargs["results"] == []

        await on_inline_query(iq_111, MagicMock(), storage, settings, bot_username="testbot")
        res_111 = iq_111.answer.await_args.kwargs["results"]
        assert len(res_111) == 1
        assert res_111[0].audio_file_id == "fid_secret"
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_rate_limit_middleware_and_pending_store() -> None:
    store = PendingInputStore(ttl_sec=60.0)
    store.set(1, "new_playlist", "tk1")
    assert store.peek(1) is not None
    assert store.pop(1).payload == "tk1"  # type: ignore[union-attr]
    assert store.peek(1) is None

    mw = RateLimitMiddleware(msg_capacity=2.0, msg_refill_per_sec=0.01)
    handler = AsyncMock(return_value="ok")

    from aiogram.types import Message

    # Use MagicMock(spec=Message) so isinstance(ev, Message) is True
    ev = MagicMock(spec=Message)
    ev.from_user = SimpleNamespace(id=555)
    ev.answer = AsyncMock()

    assert await mw(handler, ev, {}) == "ok"
    assert await mw(handler, ev, {}) == "ok"
    assert await mw(handler, ev, {}) is None  # 3rd instant message throttled!
    assert handler.await_count == 2
    ev.answer.assert_awaited_once()


def test_all_new_keyboards_callback_data_under_64_bytes() -> None:
    tracks = [_track(f"id_{i}", f"Длинная песня {i}", "Очень длинный артист") for i in range(10)]
    pl = Playlist(id=99999, share_code="abc12345", user_id=1, name="Мой супер плейлист", track_count=10)

    keyboards = [
        build_main_hub_keyboard(),
        build_search_keyboard(
            sid="a1b2c3d4",
            tracks=tracks,
            page=0,
            page_size=6,
            provider="soundcloud",
            default_quality=192,
            cached_keys={tracks[0].key},
            filter_mode="remixes",
            allow_batch=True,
            quick_download=True,
        ),
        build_track_quality_keyboard(
            track_key=tracks[0].key,
            default_quality=192,
            cached_qualities={128, 320},
            sid="a1b2c3d4",
            page=1,
            is_fav=True,
        ),
        build_audio_action_keyboard(tracks[0].key, is_fav=True),
        build_quality_settings_keyboard(
            320, sid="a1b2c3d4", page=1, auto_clean=True, quick_download=True, show_track_actions=True
        ),
        build_fx_studio_keyboard(tracks[0].key, cached_fx={"slowed", "bass"}),
        build_favorites_keyboard(tracks, page=0, cached_keys={tracks[0].key}),
        build_playlists_keyboard([pl]),
        build_add_to_playlist_keyboard(tracks[0].key, [pl], {pl.id}),
        build_playlist_detail_keyboard(pl, tracks, page=0, is_owner=True),
        build_playlist_detail_keyboard(pl, tracks, page=0, is_owner=False),
        build_charts_keyboard(tracks, kind="top", genre_slug="hiphop", page=0),
        build_history_keyboard(tracks, ["Кино", "Beatles"], page=0),
        build_lyrics_keyboard(tracks[0].key, page=0, total_pages=3),
        build_stop_batch_keyboard("deadbeef"),
    ]

    for kb in keyboards:
        for row in kb.inline_keyboard:
            for btn in row:
                if btn.callback_data is not None:
                    raw = btn.callback_data.encode("utf-8")
                    assert len(raw) <= 64, f"Callback exceeds 64 bytes: {btn.callback_data}"
                    assert not btn.callback_data.startswith("sw:")
