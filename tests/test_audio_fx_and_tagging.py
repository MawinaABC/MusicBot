"""Tests for Audio FX Studio (real FFmpeg), ID3/MP4 cover tagging, bounded locks, and DRM fallback."""

from __future__ import annotations

import shutil
import struct
import wave
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from mutagen.id3 import ID3

from src.audio_fx import AudioFxProcessor, parse_trim_range
from src.config import Settings
from src.downloader import (
    Downloader,
    TrackDrmProtectedError,
    _BoundedLockPool,
)
from src.ffmpeg_utils import (
    inspect_audio_file,
    tag_audio_file,
    transcode_mp3,
)
from src.models import Track, make_track_key


def _make_settings(tmp_path: Path) -> Settings:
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
        db_path=tmp_path / "fx.db",
        proxy_url=None,
        cookies_file=None,
        keep_alive_enabled=False,
        keep_alive_interval_sec=600,
        keep_alive_url=None,
        enable_health_server=False,
    )


def _write_test_wav(path: Path, seconds: int = 4) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(44100)
        wf.writeframes(b"\x10\x00\xef\xff" * (44100 * seconds))


def _tiny_jpeg() -> bytes:
    sof0 = struct.pack(">BHHB", 8, 16, 16, 3) + b"\x01\x11\x00"
    seg = b"\xff\xc0" + struct.pack(">H", len(sof0) + 2) + sof0
    return b"\xff\xd8" + seg + b"\xff\xda\x00\x02\xff\xd9"


def test_parse_trim_range() -> None:
    assert parse_trim_range("0:30-1:00", max_duration=200) == (30, 60)
    assert parse_trim_range("15 45", max_duration=200) == (15, 45)
    assert parse_trim_range("1:00 - 1:25", max_duration=200) == (60, 85)
    assert parse_trim_range("1:00-0:30", max_duration=200) is None
    assert parse_trim_range("0:10-0:11", max_duration=200) is None  # <3s
    assert parse_trim_range("invalid", max_duration=200) is None


def test_bounded_lock_pool_evicts_unlocked_entries() -> None:
    pool = _BoundedLockPool(max_entries=16)
    for i in range(40):
        pool.get((f"k_{i}", 192))
    assert len(pool) <= 16


@pytest.mark.asyncio
async def test_mp3_tagging_with_embedded_cover_art(tmp_path: Path) -> None:
    wav_path = tmp_path / "src.wav"
    mp3_path = tmp_path / "out.mp3"
    _write_test_wav(wav_path, seconds=2)
    await transcode_mp3(wav_path, mp3_path, quality=192, title="Old", artist="OldA")

    cover = _tiny_jpeg()
    tag_audio_file(mp3_path, title="Кукушка", artist="Кино", album="Чёрный альбом", cover_jpeg=cover)

    tags = ID3(str(mp3_path))
    assert tags["TIT2"].text == ["Кукушка"]
    assert tags["TPE1"].text == ["Кино"]
    assert tags["TALB"].text == ["Чёрный альбом"]
    apics = tags.getall("APIC")
    assert len(apics) == 1
    assert apics[0].data == cover

    dur, kbps, codec = inspect_audio_file(mp3_path)
    assert dur >= 2
    assert kbps >= 160
    assert codec == "MP3"


@pytest.mark.asyncio
@pytest.mark.parametrize("fx_preset", ["slowed", "nightcore", "bass", "8d", "voice", "trim"])
async def test_audio_fx_processor_real_ffmpeg(tmp_path: Path, fx_preset: str) -> None:
    settings = _make_settings(tmp_path)
    downloader = Downloader(settings=settings, soundcloud=MagicMock())
    fx = AudioFxProcessor(downloader=downloader)

    src_wav = tmp_path / "input.wav"
    _write_test_wav(src_wav, seconds=5)
    out_dir = tmp_path / f"fx_{fx_preset}"
    out_dir.mkdir()

    track = Track(
        key=make_track_key("soundcloud", "fx1"),
        raw_id="fx1",
        provider="soundcloud",
        title="Test Song",
        artist="Test Artist",
        duration=5,
        url="https://soundcloud.com/test/song",
    )

    try:
        res = await fx.process_file(
            src_path=src_wav,
            out_dir=out_dir,
            track=track,
            fx_preset=fx_preset,
            thumbnail_bytes=_tiny_jpeg(),
            trim_range=(0, 4) if fx_preset == "trim" else None,
        )
        assert res.file_path.exists()
        assert res.file_size > 500
        if fx_preset == "voice":
            assert res.is_voice is True
            assert res.file_path.suffix == ".ogg"
        else:
            assert res.is_voice is False
            assert res.file_path.suffix == ".mp3"
            tags = ID3(str(res.file_path))
            assert "Test Song" in tags["TIT2"].text[0]
            assert tags.getall("APIC")
    finally:
        await downloader.http_client.close()


@pytest.mark.asyncio
async def test_downloader_auto_drm_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _make_settings(tmp_path)
    downloader = Downloader(settings=settings, soundcloud=MagicMock())

    drm_track = Track(
        key=make_track_key("soundcloud", "drm_id"),
        raw_id="drm_id",
        provider="soundcloud",
        title="Hit Song",
        artist="Star",
        duration=200,
        url="https://soundcloud.com/star/hit-drm",
    )
    open_track = Track(
        key=make_track_key("soundcloud", "open_id"),
        raw_id="open_id",
        provider="soundcloud",
        title="Hit Song",
        artist="Star",
        duration=198,
        url="https://soundcloud.com/repost/hit-open",
    )

    def _fake_download_sync(track: Track, quality: int, out_dir: Path, progress_cb=None) -> Path:
        if track.raw_id == "drm_id":
            raise TrackDrmProtectedError("DRM")
        out = out_dir / "fallback.m4a"
        out.write_bytes(b"ftypM4A " + b"\x00" * 4096)
        return out

    monkeypatch.setattr(downloader, "_download_sync", _fake_download_sync)

    try:
        res = await downloader.download(
            drm_track,
            quality=192,
            fallback_finder=AsyncMock(return_value=open_track),
        )
        try:
            assert res.file_path is not None and res.file_path.exists()
            assert res.fallback_note is not None
            assert "DRM" in res.fallback_note
        finally:
            if res.temp_dir:
                shutil.rmtree(res.temp_dir, ignore_errors=True)
    finally:
        await downloader.http_client.close()
