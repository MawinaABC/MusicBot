"""Unit tests for URL normalization, SoundCloud candidate ranking, and multi-candidate fallback."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yt_dlp

from src.config import Settings
from src.downloader import (
    DownloadError,
    Downloader,
    normalize_download_url,
    rank_soundcloud_candidates,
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
        db_path=tmp_path / "test.db",
        proxy_url=None,
        cookies_file=None,
        keep_alive_enabled=False,
        keep_alive_interval_sec=600,
        keep_alive_url=None,
        enable_health_server=False,
    )


def test_normalize_download_url() -> None:
    yt_track = Track(
        key=make_track_key("ytmusic", "cRVGxc9vSjI"),
        raw_id="cRVGxc9vSjI",
        provider="ytmusic",
        title="Stress Relief",
        artist="late night drive home",
        duration=206,
        url="https://music.youtube.com/watch?v=cRVGxc9vSjI",
    )
    assert (
        normalize_download_url(yt_track)
        == "https://www.youtube.com/watch?v=cRVGxc9vSjI"
    )

    sc_track = Track(
        key=make_track_key("soundcloud", "1126511857"),
        raw_id="1126511857",
        provider="soundcloud",
        title="Stress Relief",
        artist="late night drive home",
        duration=205,
        url="https://soundcloud.com/latenightdrivehome/stress-relief",
    )
    assert (
        normalize_download_url(sc_track)
        == "https://soundcloud.com/latenightdrivehome/stress-relief"
    )


def test_rank_soundcloud_candidates_prefers_exact_full_match() -> None:
    target = Track(
        key=make_track_key("ytmusic", "cRVGxc9vSjI"),
        raw_id="cRVGxc9vSjI",
        provider="ytmusic",
        title="Stress Relief",
        artist="late night drive home",
        duration=206,
        url="https://www.youtube.com/watch?v=cRVGxc9vSjI",
    )
    candidates = [
        Track(
            key="1",
            raw_id="1",
            provider="soundcloud",
            title="Stress Relief (Slowed + Reverb Version)",
            artist="OSAMA",
            duration=206,
            url="https://soundcloud.com/x/slowed",
        ),
        Track(
            key="2",
            raw_id="2",
            provider="soundcloud",
            title="Harvey x Stress Relief (MASHUP)",
            artist="Sam",
            duration=207,
            url="https://soundcloud.com/x/mashup",
        ),
        Track(
            key="3",
            raw_id="3",
            provider="soundcloud",
            title="Stress Relief",
            artist="late night drive home",
            duration=30,
            url="https://soundcloud.com/x/preview",
        ),
        Track(
            key="4",
            raw_id="4",
            provider="soundcloud",
            title="Stress Relief",
            artist="late night drive home",
            duration=205,
            url="https://soundcloud.com/latenightdrivehome/stress-relief",
        ),
    ]

    ranked = rank_soundcloud_candidates(target, candidates)
    assert ranked[0].raw_id == "4"
    assert ranked[-1].raw_id == "3"


@pytest.mark.asyncio
async def test_downloader_recovers_via_second_soundcloud_candidate(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    yt_track = Track(
        key=make_track_key("ytmusic", "cRVGxc9vSjI"),
        raw_id="cRVGxc9vSjI",
        provider="ytmusic",
        title="Stress Relief",
        artist="late night drive home",
        duration=206,
        url="https://music.youtube.com/watch?v=cRVGxc9vSjI",
    )
    sc1 = Track(
        key="sc1",
        raw_id="sc1",
        provider="soundcloud",
        title="Stress Relief",
        artist="late night drive home",
        duration=205,
        url="https://soundcloud.com/broken/1",
    )
    sc2 = Track(
        key="sc2",
        raw_id="sc2",
        provider="soundcloud",
        title="Stress Relief",
        artist="late night drive home",
        duration=204,
        url="https://soundcloud.com/good/2",
    )

    sc_provider = MagicMock()
    sc_provider.search = AsyncMock(return_value=[sc1, sc2])
    downloader = Downloader(settings=settings, soundcloud=sc_provider)

    def fake_download_sync(track: Track, _quality: int, out_dir: Path) -> Path:
        if track.provider == "ytmusic":
            raise yt_dlp.utils.DownloadError(
                "ERROR: [youtube] cRVGxc9vSjI: Failed to extract any player response"
            )
        if track.raw_id == "sc1":
            raise yt_dlp.utils.DownloadError("SoundCloud Go+ geo restricted")
        mp3 = out_dir / "stress_relief.mp3"
        mp3.write_bytes(b"ID3" + b"\x00" * 4096)
        return mp3

    with (
        patch.object(downloader, "_download_sync", side_effect=fake_download_sync),
        patch("src.downloader.get_audio_duration", new=AsyncMock(return_value=204)),
    ):
        result = await downloader.download(yt_track, quality=192)
        try:
            assert result.used_fallback is True
            assert result.file_path.exists()
            assert result.duration == 204
        finally:
            import shutil

            shutil.rmtree(result.temp_dir, ignore_errors=True)


@pytest.mark.asyncio
async def test_downloader_wraps_total_fallback_failure_in_download_error(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    yt_track = Track(
        key=make_track_key("ytmusic", "fail123"),
        raw_id="fail123",
        provider="ytmusic",
        title="Missing Song",
        artist="Unknown",
        duration=180,
        url="https://www.youtube.com/watch?v=fail123",
    )
    sc_provider = MagicMock()
    sc_provider.search = AsyncMock(return_value=[])
    downloader = Downloader(settings=settings, soundcloud=sc_provider)

    with patch.object(
        downloader,
        "_download_sync",
        side_effect=yt_dlp.utils.DownloadError("Failed to extract any player response"),
    ):
        with pytest.raises(DownloadError):
            await downloader.download(yt_track, quality=192)
