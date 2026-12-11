"""Unit tests for SoundCloud Downloader (native M4A, fast MP3 transcode, DRM, audio/JPEG utils)."""

from __future__ import annotations

import io
import shutil
import struct
import wave
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yt_dlp
from mutagen.id3 import ID3

from src.config import Settings
from src.downloader import Downloader, TrackDrmProtectedError
from src.ffmpeg_utils import (
    inspect_mp3_bytes,
    is_telegram_ready_jpeg,
    tag_mp3_bytes,
    transcode_mp3_bytes,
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
        default_quality=320,
        max_duration_sec=900,
        max_file_size_mb=48,
        search_limit=24,
        page_size=6,
        db_path=tmp_path / "test.db",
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


def test_is_telegram_ready_jpeg() -> None:
    assert is_telegram_ready_jpeg(_fake_jpeg_with_dims(300, 300)) is True
    assert is_telegram_ready_jpeg(_fake_jpeg_with_dims(640, 640)) is False
    assert is_telegram_ready_jpeg(b"RIFF....WEBP") is False


@pytest.mark.asyncio
async def test_tag_inspect_and_piped_transcode_mp3_bytes() -> None:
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

    retagged = tag_mp3_bytes(mp3_320, title="New Title", artist="New Artist")
    tags = ID3(io.BytesIO(retagged))
    assert tags["TIT2"].text == ["New Title"]
    assert tags["TPE1"].text == ["New Artist"]


@pytest.mark.asyncio
async def test_downloader_preserves_native_m4a_without_transcode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _make_settings(tmp_path)
    downloader = Downloader(settings=settings, soundcloud=MagicMock())
    sc_track = Track(
        key=make_track_key("soundcloud", "1126511857"),
        raw_id="1126511857",
        provider="soundcloud",
        title="Stress Relief",
        artist="late night drive home",
        duration=205,
        url="https://soundcloud.com/latenightdrivehome/stress-relief",
    )

    class FakeYDL:
        def __init__(self, opts: dict) -> None:
            self.opts = opts

        def __enter__(self) -> FakeYDL:
            return self

        def __exit__(self, *_args: object) -> None:
            pass

        def download(self, _urls: list[str]) -> None:
            assert self.opts["concurrent_fragment_downloads"] == 12
            out = Path(self.opts["outtmpl"].replace(".%(ext)s", ".m4a"))
            out.write_bytes(b"ftypM4A " + b"\x00" * 4096)

    monkeypatch.setattr("src.downloader.yt_dlp.YoutubeDL", FakeYDL)
    monkeypatch.setattr("src.downloader.ensure_ffmpeg", lambda: str(tmp_path))

    try:
        result = await downloader.download(sc_track, quality=192)
        try:
            assert result.file_path is not None
            assert result.file_path.suffix == ".m4a"
            assert result.filename.endswith(".m4a")
        finally:
            if result.temp_dir is not None:
                shutil.rmtree(result.temp_dir, ignore_errors=True)
    finally:
        await downloader.http_client.close()


@pytest.mark.asyncio
async def test_downloader_transcodes_non_native_wav_to_mp3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _make_settings(tmp_path)
    downloader = Downloader(settings=settings, soundcloud=MagicMock())
    sc_track = Track(
        key=make_track_key("soundcloud", "222"),
        raw_id="222",
        provider="soundcloud",
        title="Opus Track",
        artist="Artist",
        duration=1,
        url="https://soundcloud.com/artist/opus-track",
    )

    class FakeYDL:
        def __init__(self, opts: dict) -> None:
            self.opts = opts

        def __enter__(self) -> FakeYDL:
            return self

        def __exit__(self, *_args: object) -> None:
            pass

        def download(self, _urls: list[str]) -> None:
            out = Path(self.opts["outtmpl"].replace(".%(ext)s", ".wav"))
            with wave.open(str(out), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(44100)
                wf.writeframes(b"\x00\x00" * 44100)

    monkeypatch.setattr("src.downloader.yt_dlp.YoutubeDL", FakeYDL)

    try:
        result = await downloader.download(sc_track, quality=128)
        try:
            assert result.file_path is not None
            assert result.file_path.suffix == ".mp3"
            assert result.file_size > 1000
        finally:
            if result.temp_dir is not None:
                shutil.rmtree(result.temp_dir, ignore_errors=True)
    finally:
        await downloader.http_client.close()


@pytest.mark.asyncio
async def test_downloader_raises_drm_error_on_soundcloud_go_plus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _make_settings(tmp_path)
    downloader = Downloader(settings=settings, soundcloud=MagicMock())
    sc_track = Track(
        key=make_track_key("soundcloud", "1802473740"),
        raw_id="1802473740",
        provider="soundcloud",
        title="Love Me Not",
        artist="Ravyn Lenae",
        duration=213,
        url="https://soundcloud.com/ravynlenaesounds/love-me-not",
    )

    class FakeDrmYDL:
        def __init__(self, _opts: dict) -> None:
            pass

        def __enter__(self) -> FakeDrmYDL:
            return self

        def __exit__(self, *_args: object) -> None:
            pass

        def download(self, _urls: list[str]) -> None:
            raise yt_dlp.utils.DownloadError(
                "ERROR: [soundcloud] 1802473740: This video is DRM protected"
            )

    monkeypatch.setattr("src.downloader.yt_dlp.YoutubeDL", FakeDrmYDL)
    monkeypatch.setattr("src.downloader.ensure_ffmpeg", lambda: str(tmp_path))

    try:
        with pytest.raises(TrackDrmProtectedError):
            await downloader.download(sc_track, quality=192)
    finally:
        await downloader.http_client.close()
