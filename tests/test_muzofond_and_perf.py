"""Unit tests for Muzofond parser, zero-transcode/JPEG/prefetch optimizations, and URLInputFile fallback."""

from __future__ import annotations

import asyncio
import io
import struct
import time
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile, URLInputFile
from mutagen.id3 import ID3

from src.config import Settings
from src.downloader import PrefetchCache
from src.ffmpeg_utils import (
    inspect_mp3_bytes,
    is_telegram_ready_jpeg,
    tag_mp3_bytes,
    transcode_mp3_bytes,
)
from src.handlers.search import cb_download_track
from src.models import DownloadResult, Track, make_track_key
from src.providers.muzofond import parse_muzofond_html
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


def _fake_jpeg_with_dims(width: int, height: int) -> bytes:
    sof0 = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00"
    seg = b"\xff\xc0" + struct.pack(">H", len(sof0) + 2) + sof0
    return b"\xff\xd8" + seg + b"\xff\xda\x00\x02\xff\xd9"


def test_parse_muzofond_html_nested_li_and_variant_grouping() -> None:
    sample_html = """
    <ul class="mainSongs">
      <li class="item" data-id="633014" data-duration="408" data-img="/img/collections/398986_small.jpg">
        <div class="actions">
          <ul>
            <li class="play" data-id="633014" data-url="https://dl3s5.muzofond.fm/aHR0cDovL3RyYWNrMS5tcDM="></li>
          </ul>
        </div>
        <div class="desc">
          <div class="trackTitle">
            <a href="/artist/kino"><span class="artist">Кино</span></a> —
            <a href="/track/1"><span class="track">Кукушка</span></a>
          </div>
        </div>
      </li>
      <li class="item" data-id="633015" data-duration="408" data-img="/img/no-cover.jpg">
        <div class="actions">
          <ul>
            <li class="play" data-id="633015" data-url="https://dl3s4.muzofond.fm/aHR0cDovL3RyYWNrMi5tcDM="></li>
          </ul>
        </div>
        <div class="desc">
          <div class="trackTitle">
            <a href="/artist/kino"><span class="artist">Кино</span></a> —
            <a href="/track/2"><span class="track">Кукушка</span></a>
          </div>
        </div>
      </li>
    </ul>
    """
    tracks = parse_muzofond_html(sample_html)
    assert len(tracks) == 1
    assert tracks[0].provider == "muzofond"
    assert tracks[0].artist == "Кино"
    assert tracks[0].title == "Кукушка"
    assert tracks[0].duration == 408
    assert tracks[0].thumbnail_url == "https://muzofond.fm/img/collections/398986_small.jpg"
    assert tracks[0].extra_urls == ("https://dl3s4.muzofond.fm/aHR0cDovL3RyYWNrMi5tcDM=",)


def test_is_telegram_ready_jpeg() -> None:
    assert is_telegram_ready_jpeg(_fake_jpeg_with_dims(300, 300)) is True
    assert is_telegram_ready_jpeg(_fake_jpeg_with_dims(640, 640)) is False
    assert is_telegram_ready_jpeg(b"RIFF....WEBP") is False
    assert is_telegram_ready_jpeg(_fake_jpeg_with_dims(200, 200) + b"\x00" * 210_000) is False


@pytest.mark.asyncio
async def test_tag_inspect_and_piped_transcode_mp3_bytes() -> None:
    # Build a tiny valid silent MP3 via ffmpeg piped transcode from a raw WAV
    wav_buf = io.BytesIO()
    with wave.open(wav_buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(44100)
        wf.writeframes(b"\x00\x00" * 44100)

    mp3_320 = await transcode_mp3_bytes(
        wav_buf.getvalue(), quality=320, title="Init", artist="Band"
    )
    dur_320, kbps_320 = inspect_mp3_bytes(mp3_320)
    assert dur_320 >= 1
    assert kbps_320 >= 250

    # Retag in memory without touching disk
    retagged = tag_mp3_bytes(mp3_320, title="New Title", artist="New Artist")
    tags = ID3(io.BytesIO(retagged))
    assert tags["TIT2"].text == ["New Title"]
    assert tags["TPE1"].text == ["New Artist"]

    # Downsample 320 -> 128 via piped ffmpeg
    mp3_128 = await transcode_mp3_bytes(
        mp3_320, quality=128, title="Downsampled", artist="Band"
    )
    dur_128, kbps_128 = inspect_mp3_bytes(mp3_128)
    assert dur_128 >= 1
    assert kbps_128 <= 160
    assert len(mp3_128) < len(mp3_320)


def test_prefetch_cache_lru_and_ttl() -> None:
    cache = PrefetchCache(max_entries=2, max_total_bytes=100, ttl_sec=0.2)
    cache.put("a", b"x" * 60, None)
    cache.put("b", b"y" * 60, b"t")  # evicts "a" due to max_total_bytes=100
    assert cache.get("a") is None
    assert cache.get("b") == (b"y" * 60, b"t")

    time.sleep(0.25)
    assert cache.get("b") is None


@pytest.mark.asyncio
async def test_cross_provider_fingerprint_cache_and_batch_lookup(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "fp.db")
    await storage.init()
    try:
        hm_track = Track(
            key=make_track_key("hitmo", "1"),
            raw_id="1",
            provider="hitmo",
            title="Love Me Not (Official Audio)",
            artist="Ravyn Lenae",
            duration=213,
            url="https://rus.hitmotop.com/1.mp3",
        )
        mz_track = Track(
            key=make_track_key("muzofond", "2"),
            raw_id="2",
            provider="muzofond",
            title="Love Me Not",
            artist="Ravyn Lenae",
            duration=214,
            url="https://dl3s5.muzofond.fm/2.mp3",
        )
        await storage.save_tracks([hm_track, mz_track])
        await storage.save_cached_audio(
            hm_track.key, 192, "tg_fid_192", 4_000_000, track=hm_track
        )

        # Cross-provider hit!
        assert await storage.get_cached_audio_for_track(mz_track, 192) == "tg_fid_192"
        assert await storage.get_cached_qualities_for_track(mz_track) == {192}

        batch = await storage.get_any_cached_audio_batch([mz_track], preferred_quality=192)
        assert batch == {mz_track.key: ("tg_fid_192", 192)}
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_cb_download_track_url_input_file_and_ram_fallback(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "handler.db")
    await storage.init()
    settings = _make_settings(tmp_path / "handler.db")

    track = Track(
        key=make_track_key("hitmo", "cdn1"),
        raw_id="cdn1",
        provider="hitmo",
        title="Stress Relief",
        artist="late night drive home",
        duration=206,
        url="https://rus.hitmotop.com/track.mp3",
    )
    await storage.save_tracks([track])

    downloader = MagicMock()
    downloader.get_track_lock.return_value = asyncio.Lock()
    downloader.download = AsyncMock(
        side_effect=[
            DownloadResult(
                direct_url="https://cdn.example.com/track.mp3",
                filename="track.mp3",
                quality=192,
                file_size=4_000_000,
                duration=206,
            ),
            DownloadResult(
                audio_bytes=b"ID3" + b"\x00" * 1024,
                filename="track.mp3",
                quality=192,
                file_size=1027,
                duration=206,
            ),
        ]
    )

    status_msg = SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock())
    sent_audio_msg = SimpleNamespace(audio=SimpleNamespace(file_id="fid_ram_ok"))

    async def fake_answer_audio(**kwargs):
        if isinstance(kwargs.get("audio"), URLInputFile):
            raise TelegramBadRequest(method=MagicMock(), message="failed to get HTTP URL content")
        return sent_audio_msg

    message = SimpleNamespace(
        chat=SimpleNamespace(id=555),
        answer=AsyncMock(return_value=status_msg),
        answer_audio=AsyncMock(side_effect=fake_answer_audio),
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

        assert downloader.download.await_count == 2
        assert message.answer_audio.await_count == 2
        second_call_audio = message.answer_audio.await_args_list[1].kwargs["audio"]
        assert isinstance(second_call_audio, BufferedInputFile)
        assert await storage.get_cached_audio_for_track(track, 192) == "fid_ram_ok"
        status_msg.delete.assert_awaited_once()
    finally:
        await storage.close()
