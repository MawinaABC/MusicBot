"""Regression tests for Telegram download callback handler."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.enums import ChatAction

from src.config import Settings
from src.downloader import DownloadError, TrackDrmProtectedError
from src.handlers.search import cb_download_track
from src.models import DownloadResult, Track, make_track_key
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
        default_quality=320,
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


@pytest.mark.asyncio
async def test_cb_download_track_sends_audio_caches_and_cleans_up(
    tmp_path: Path,
) -> None:
    storage = Storage(tmp_path / "bot.db")
    await storage.init()
    settings = _make_settings(tmp_path / "bot.db")

    track = Track(
        key=make_track_key("soundcloud", "vid_ok"),
        raw_id="vid_ok",
        provider="soundcloud",
        title="Кукушка",
        artist="Кино",
        duration=210,
        url="https://soundcloud.com/kino/kukushka",
    )
    await storage.save_tracks([track])

    dl_dir = tmp_path / "dl_tmp"
    dl_dir.mkdir()
    m4a_file = dl_dir / "track.m4a"
    m4a_file.write_bytes(b"ftypM4A-test-data")

    downloader = MagicMock()
    downloader.get_track_lock.return_value = asyncio.Lock()
    downloader.download = AsyncMock(
        return_value=DownloadResult(
            file_path=m4a_file,
            filename="Кино - Кукушка.m4a",
            thumbnail_bytes=b"\xff\xd8\xff\xd9",
            quality=320,
            file_size=m4a_file.stat().st_size,
            duration=210,
            temp_dir=dl_dir,
        )
    )

    await storage.track_cleanup_messages(777, [9])

    status_msg = SimpleNamespace(
        message_id=11, delete=AsyncMock(), edit_text=AsyncMock()
    )
    sent_audio_msg = SimpleNamespace(audio=SimpleNamespace(file_id="cached_fid_320"))
    message = SimpleNamespace(
        message_id=10,
        chat=SimpleNamespace(id=777),
        answer=AsyncMock(return_value=status_msg),
        answer_audio=AsyncMock(return_value=sent_audio_msg),
    )
    bot = SimpleNamespace(send_chat_action=AsyncMock(), delete_message=AsyncMock())
    callback = SimpleNamespace(
        data=f"dl:{track.key}:192",
        message=message,
        bot=bot,
        from_user=SimpleNamespace(id=101),
        answer=AsyncMock(),
    )

    try:
        await cb_download_track(
            callback=callback,
            storage=storage,
            downloader=downloader,
            settings=settings,
        )

        bot.send_chat_action.assert_awaited_once_with(
            chat_id=777, action=ChatAction.UPLOAD_VOICE
        )
        message.answer_audio.assert_awaited_once()
        # Clean audio player: no bitrate/quality caption
        assert message.answer_audio.await_args.kwargs.get("caption") is None
        deleted_ids = {
            call.kwargs["message_id"]
            for call in bot.delete_message.await_args_list
        }
        assert deleted_ids == {9, 10, 11}
        assert await storage.get_cached_audio(track.key, 320) == "cached_fid_320"
        assert not dl_dir.exists()
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_cb_download_track_keeps_messages_when_auto_clean_disabled(
    tmp_path: Path,
) -> None:
    storage = Storage(tmp_path / "no_clean.db")
    await storage.init()
    settings = _make_settings(tmp_path / "no_clean.db")
    await storage.set_user_auto_clean(105, False, settings.default_quality)
    await storage.track_cleanup_messages(778, [20])

    track = Track(
        key=make_track_key("soundcloud", "vid_keep"),
        raw_id="vid_keep",
        provider="soundcloud",
        title="Keep",
        artist="Artist",
        duration=200,
        url="https://soundcloud.com/artist/keep",
    )
    await storage.save_tracks([track])

    dl_dir = tmp_path / "dl_keep"
    dl_dir.mkdir()
    m4a_file = dl_dir / "track.m4a"
    m4a_file.write_bytes(b"ftypM4A-test-data")

    downloader = MagicMock()
    downloader.get_track_lock.return_value = asyncio.Lock()
    downloader.download = AsyncMock(
        return_value=DownloadResult(
            file_path=m4a_file,
            filename="Artist - Keep.m4a",
            quality=192,
            file_size=m4a_file.stat().st_size,
            duration=200,
            temp_dir=dl_dir,
        )
    )

    status_msg = SimpleNamespace(
        message_id=22, delete=AsyncMock(), edit_text=AsyncMock()
    )
    sent_audio_msg = SimpleNamespace(audio=SimpleNamespace(file_id="fid_keep"))
    message = SimpleNamespace(
        message_id=21,
        chat=SimpleNamespace(id=778),
        answer=AsyncMock(return_value=status_msg),
        answer_audio=AsyncMock(return_value=sent_audio_msg),
    )
    bot = SimpleNamespace(send_chat_action=AsyncMock(), delete_message=AsyncMock())
    callback = SimpleNamespace(
        data=f"dl:{track.key}:192",
        message=message,
        bot=bot,
        from_user=SimpleNamespace(id=105),
        answer=AsyncMock(),
    )

    try:
        await cb_download_track(
            callback=callback,
            storage=storage,
            downloader=downloader,
            settings=settings,
        )
        bot.delete_message.assert_not_awaited()
        status_msg.delete.assert_awaited_once()
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_cb_download_track_cache_hit_runs_auto_clean(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "cache_clean.db")
    await storage.init()
    settings = _make_settings(tmp_path / "cache_clean.db")
    track = Track(
        key=make_track_key("soundcloud", "vid_cached"),
        raw_id="vid_cached",
        provider="soundcloud",
        title="Cached",
        artist="Artist",
        duration=180,
        url="https://soundcloud.com/artist/cached",
    )
    await storage.save_tracks([track])
    await storage.save_cached_audio(track.key, 320, "fid_cached", 2_000_000, track=track)
    await storage.track_cleanup_messages(779, [30])

    downloader = MagicMock()
    message = SimpleNamespace(
        message_id=31,
        chat=SimpleNamespace(id=779),
        answer=AsyncMock(),
        answer_audio=AsyncMock(),
    )
    bot = SimpleNamespace(delete_message=AsyncMock())
    callback = SimpleNamespace(
        data=f"dl:{track.key}:192",
        message=message,
        bot=bot,
        from_user=SimpleNamespace(id=106),
        answer=AsyncMock(),
    )

    try:
        await cb_download_track(
            callback=callback,
            storage=storage,
            downloader=downloader,
            settings=settings,
        )
        message.answer_audio.assert_awaited_once()
        deleted_ids = {
            call.kwargs["message_id"]
            for call in bot.delete_message.await_args_list
        }
        assert deleted_ids == {30, 31}
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_cb_download_track_updates_status_on_download_error(
    tmp_path: Path,
) -> None:
    storage = Storage(tmp_path / "bot.db")
    await storage.init()
    settings = _make_settings(tmp_path / "bot.db")

    track = Track(
        key=make_track_key("ytmusic", "vid_fail"),
        raw_id="vid_fail",
        provider="ytmusic",
        title="Broken",
        artist="Artist",
        duration=180,
        url="https://music.youtube.com/watch?v=vid_fail",
    )
    await storage.save_tracks([track])

    downloader = MagicMock()
    downloader.get_track_lock.return_value = asyncio.Lock()
    downloader.download = AsyncMock(side_effect=DownloadError("blocked"))

    status_msg = SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock())
    message = SimpleNamespace(
        chat=SimpleNamespace(id=888),
        answer=AsyncMock(return_value=status_msg),
        answer_audio=AsyncMock(),
    )
    bot = SimpleNamespace(send_chat_action=AsyncMock())
    callback = SimpleNamespace(
        data=f"dl:{track.key}:320",
        message=message,
        bot=bot,
        from_user=SimpleNamespace(id=102),
        answer=AsyncMock(),
    )

    try:
        await cb_download_track(
            callback=callback,
            storage=storage,
            downloader=downloader,
            settings=settings,
        )
        status_msg.edit_text.assert_awaited_once()
        message.answer_audio.assert_not_awaited()
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_cb_download_track_shows_drm_message(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "drm.db")
    await storage.init()
    settings = _make_settings(tmp_path / "drm.db")

    track = Track(
        key=make_track_key("soundcloud", "drm1"),
        raw_id="drm1",
        provider="soundcloud",
        title="DRM Song",
        artist="Artist",
        duration=180,
        url="https://soundcloud.com/artist/drm-song",
    )
    await storage.save_tracks([track])

    downloader = MagicMock()
    downloader.get_track_lock.return_value = asyncio.Lock()
    downloader.download = AsyncMock(side_effect=TrackDrmProtectedError("DRM"))

    status_msg = SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock())
    message = SimpleNamespace(
        chat=SimpleNamespace(id=889),
        answer=AsyncMock(return_value=status_msg),
        answer_audio=AsyncMock(),
    )
    bot = SimpleNamespace(send_chat_action=AsyncMock())
    callback = SimpleNamespace(
        data=f"dl:{track.key}:192",
        message=message,
        bot=bot,
        from_user=SimpleNamespace(id=103),
        answer=AsyncMock(),
    )

    try:
        await cb_download_track(
            callback=callback,
            storage=storage,
            downloader=downloader,
            settings=settings,
        )
        status_msg.edit_text.assert_awaited_once()
        msg_text = status_msg.edit_text.await_args.args[0]
        assert "правообладателем" in msg_text
        assert "DRM" not in msg_text
        assert "SoundCloud" not in msg_text
        message.answer_audio.assert_not_awaited()
    finally:
        await storage.close()
