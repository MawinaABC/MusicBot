"""Unit tests for SQLite storage, models, and inline keyboard callback_data limits."""

from __future__ import annotations

import html
from pathlib import Path

import pytest

from src.keyboards import (
    build_audio_action_keyboard,
    build_quality_settings_keyboard,
    build_search_keyboard,
    build_settings_keyboard,
)
from src.models import (
    Track,
    format_duration,
    make_track_key,
    parse_duration,
    sanitize_filename,
)
from src.storage import Storage


def test_models_helpers() -> None:
    assert format_duration(0) == "?:??"
    assert format_duration(65) == "1:05"
    assert format_duration(3661) == "1:01:01"

    assert parse_duration(215) == 215
    assert parse_duration("3:45") == 225
    assert parse_duration("1:02:03") == 3723
    assert parse_duration(None) == 0

    assert sanitize_filename('Artist: "Title" <2026>?') == "Artist_ _Title_ _2026"
    key1 = make_track_key("ytmusic", "abc123")
    key2 = make_track_key("soundcloud", "abc123")
    assert len(key1) == 12
    assert key1 != key2


@pytest.mark.asyncio
async def test_storage_tracks_cache_and_sessions(tmp_path: Path) -> None:
    db_path = tmp_path / "test.db"
    storage = Storage(db_path)
    await storage.init()

    try:
        track = Track(
            key=make_track_key("ytmusic", "vid1"),
            raw_id="vid1",
            provider="ytmusic",
            title="Кукушка",
            artist="Кино",
            duration=400,
            url="https://music.youtube.com/watch?v=vid1",
            thumbnail_url="https://example.com/thumb.jpg",
            album="Чёрный альбом",
        )
        await storage.save_tracks([track])

        loaded = await storage.get_track(track.key)
        assert loaded == track

        # Quality-isolated audio cache
        await storage.save_cached_audio(track.key, 128, "file_128", 3_000_000)
        await storage.save_cached_audio(track.key, 320, "file_320", 8_000_000)

        assert await storage.get_cached_audio_for_track(track, 128) == "file_128"
        assert await storage.get_cached_audio_for_track(track, 192) is None
        assert await storage.get_cached_audio_for_track(track, 320) == "file_320"
        assert await storage.get_cached_qualities_for_track(track) == {128, 320}
        batch = await storage.get_any_cached_audio_batch([track], preferred_quality=128)
        assert batch == {track.key: ("file_128", 128)}

        # Preferred vs fallback quality lookup
        assert await storage.get_any_cached_audio(track.key, 128) == ("file_128", 128)
        assert await storage.get_any_cached_audio(track.key, 192) == ("file_320", 320)

        # User quality & auto-clean preferences
        assert await storage.get_user_quality(42, 192) == 192
        await storage.set_user_quality(42, 320)
        assert await storage.get_user_quality(42, 192) == 320

        assert await storage.get_user_auto_clean(42) is True
        assert await storage.toggle_user_auto_clean(42, 192) is False
        assert await storage.get_user_auto_clean(42) is False
        assert await storage.get_user_quality(42, 192) == 320
        await storage.set_user_auto_clean(42, True, 192)
        assert await storage.get_user_auto_clean(42) is True

        # Cleanup message tracking
        await storage.track_cleanup_messages(100, [1, 2, 3])
        assert await storage.pop_cleanup_messages(100) == [1, 2, 3]
        assert await storage.pop_cleanup_messages(100) == []

        # Search sessions
        sid = await storage.create_search_session(
            user_id=42,
            query="Кукушка Кино",
            provider="ytmusic",
            track_keys=[track.key],
        )
        session = await storage.get_search_session(sid)
        assert session == (42, "Кукушка Кино", "ytmusic", [track.key])
    finally:
        await storage.close()


def test_keyboards_callback_data_under_64_bytes() -> None:
    tracks = [
        Track(
            key=make_track_key("ytmusic", f"id_{i}"),
            raw_id=f"id_{i}",
            provider="ytmusic",
            title=f"Очень длинное название песни номер {i} на русском языке",
            artist="Очень длинный исполнитель",
            duration=210 + i,
            url=f"https://music.youtube.com/watch?v=id_{i}",
        )
        for i in range(15)
    ]

    search_kb = build_search_keyboard(
        sid="a1b2c3d4",
        tracks=tracks,
        page=1,
        page_size=6,
        provider="soundcloud",
        default_quality=320,
    )
    audio_kb = build_audio_action_keyboard(
        track_key=tracks[0].key,
        is_fav=False,
        has_artist=True,
    )
    settings_kb = build_settings_keyboard(sid="a1b2c3d4", page=1)
    compat_kb = build_quality_settings_keyboard(
        current_quality=320, sid="a1b2c3d4", page=1
    )

    for kb in (search_kb, audio_kb, settings_kb, compat_kb):
        for row in kb.inline_keyboard:
            for btn in row:
                if btn.callback_data is not None:
                    assert len(btn.callback_data.encode("utf-8")) <= 64
                    assert not btn.callback_data.startswith("sw:")

    # HTML escaping sanity check
    escaped = html.escape("<script>alert('x')</script>")
    assert "<" not in escaped
