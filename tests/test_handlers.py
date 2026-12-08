"""Regression tests for Telegram download callback handler."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.enums import ChatAction

from src.config import Settings
from src.downloader import DownloadError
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


@pytest.mark.asyncio
async def test_cb_download_track_sends_audio_caches_and_cleans_up(
    tmp_path: Path,
) -> None:
    storage = Storage(tmp_path / "bot.db")
    await storage.init()
    settings = _make_settings(tmp_path / "bot.db")

    track = Track(
        key=make_track_key("ytmusic", "vid_ok"),
        raw_id="vid_ok",
        provider="ytmusic",
        title="Кукушка",
        artist="Кино",
        duration=210,
        url="https://music.youtube.com/watch?v=vid_ok",
    )
    await storage.save_tracks([track])

    dl_dir = tmp_path / "dl_tmp"
    dl_dir.mkdir()
    mp3_file = dl_dir / "track.mp3"
    mp3_file.write_bytes(b"ID3test-mp3-data")

    downloader = MagicMock()
    downloader.get_track_lock.return_value = asyncio.Lock()
    downloader.download = AsyncMock(
        return_value=DownloadResult(
            file_path=mp3_file,
            thumbnail_bytes=b"\xff\xd8\xff\xd9",
            quality=192,
            file_size=mp3_file.stat().st_size,
            duration=210,
            used_fallback=False,
            temp_dir=dl_dir,
        )
    )

    status_msg = SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock())
    sent_audio_msg = SimpleNamespace(audio=SimpleNamespace(file_id="cached_fid_192"))
    message = SimpleNamespace(
        chat=SimpleNamespace(id=777),
        answer=AsyncMock(return_value=status_msg),
        answer_audio=AsyncMock(return_value=sent_audio_msg),
    )
    bot = SimpleNamespace(send_chat_action=AsyncMock())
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
        status_msg.delete.assert_awaited_once()
        assert await storage.get_cached_audio(track.key, 192) == "cached_fid_192"
        assert not dl_dir.exists()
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
