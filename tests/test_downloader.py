"""Unit tests for Hitmo parser, URL normalization, strict matching, and multi-provider fallback."""

from __future__ import annotations

import shutil
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yt_dlp

from src.config import Settings
from src.downloader import (
    DownloadError,
    Downloader,
    normalize_download_url,
    select_matching_candidates,
)
from src.models import Track, make_track_key
from src.providers.hitmo import parse_hitmo_html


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


def test_parse_hitmo_html_handles_relative_urls_and_deduplicates() -> None:
    sample_html = """
    <ul>
      <li class="tracks__item track" data-musmeta='{"artist":"Ravyn Lenae","title":"Love Me Not","url":"https://rus.hitmotop.com/get/cuts/1.mp3","img":"https://statcore.hitmcdn.com/cover/1.jpg","id":"track-1"}'>
        <div class="track__fulltime">03:33</div>
      </li>
      <li class="tracks__item track" data-musmeta='{"artist":"Ravyn Lenae","title":"Love Me Not","url":"/get/cuts/dup.mp3","img":"/static/img/no-cover.png","id":"track-dup"}'>
        <div class="track__fulltime">03:33</div>
      </li>
      <li class="tracks__item track" data-musmeta='{"artist":"Ravyn Lenae","title":"Love Me Not (feat. Rex Orange County)","url":"/get/music/2.mp3","img":"/cover/2.jpg","id":"track-2"}'>
        <div class="track__fulltime">03:08</div>
      </li>
    </ul>
    """
    tracks = parse_hitmo_html(sample_html)
    assert len(tracks) == 2
    assert tracks[0].provider == "hitmo"
    assert tracks[0].title == "Love Me Not"
    assert tracks[0].duration == 213
    assert tracks[0].url == "https://rus.hitmotop.com/get/cuts/1.mp3"
    assert tracks[1].url == "https://rus.hitmotop.com/get/music/2.mp3"
    assert tracks[1].thumbnail_url == "https://rus.hitmotop.com/cover/2.jpg"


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


def test_select_matching_candidates_rejects_wrong_songs_variants_and_loops() -> None:
    target = Track(
        key=make_track_key("ytmusic", "HfpR4tAmI7E"),
        raw_id="HfpR4tAmI7E",
        provider="ytmusic",
        title="Love Me Not",
        artist="Ravyn Lenae",
        duration=213,
        url="https://www.youtube.com/watch?v=HfpR4tAmI7E",
    )
    candidates = [
        # 30s Go+ preview -> MUST reject
        Track(
            key="p",
            raw_id="p",
            provider="soundcloud",
            title="Love Me Not",
            artist="Ravyn Lenae",
            duration=30,
            url="https://soundcloud.com/x/preview",
        ),
        # Slowed -> MUST reject
        Track(
            key="s",
            raw_id="s",
            provider="soundcloud",
            title="Love Me Not (slowed + reverb)",
            artist="Ravyn Lenae",
            duration=223,
            url="https://soundcloud.com/x/slowed",
        ),
        # 10-minute loop -> MUST reject
        Track(
            key="l",
            raw_id="l",
            provider="soundcloud",
            title="Love Me Not - Ravyn Lenae",
            artist="Rii3",
            duration=640,
            url="https://soundcloud.com/x/loop",
        ),
        # Cover / wrong artist -> MUST reject
        Track(
            key="c",
            raw_id="c",
            provider="soundcloud",
            title="Love Me Not (cover)",
            artist="Olivia Dean",
            duration=210,
            url="https://soundcloud.com/x/cover",
        ),
        # Completely different song with similar title word -> MUST reject
        Track(
            key="w",
            raw_id="w",
            provider="hitmo",
            title="Love Me Again",
            artist="John Newman",
            duration=215,
            url="https://rus.hitmotop.com/get/wrong.mp3",
        ),
        # Exact full match -> MUST accept
        Track(
            key="ok",
            raw_id="ok",
            provider="hitmo",
            title="Love Me Not",
            artist="Ravyn Lenae",
            duration=213,
            url="https://rus.hitmotop.com/get/ok.mp3",
        ),
    ]

    matched = select_matching_candidates(target, candidates)
    assert [c.raw_id for c in matched] == ["ok"]


@pytest.mark.asyncio
async def test_downloader_falls_back_from_youtube_to_hitmo(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    yt_track = Track(
        key=make_track_key("ytmusic", "HfpR4tAmI7E"),
        raw_id="HfpR4tAmI7E",
        provider="ytmusic",
        title="Love Me Not",
        artist="Ravyn Lenae",
        duration=213,
        url="https://www.youtube.com/watch?v=HfpR4tAmI7E",
    )
    hm_match = Track(
        key="hm1",
        raw_id="hm1",
        provider="hitmo",
        title="Love Me Not",
        artist="Ravyn Lenae",
        duration=213,
        url="https://rus.hitmotop.com/get/ok.mp3",
    )

    sc_provider = MagicMock()
    sc_provider.search = AsyncMock(return_value=[])
    hitmo_provider = MagicMock()
    hitmo_provider.search = AsyncMock(return_value=[hm_match])

    downloader = Downloader(
        settings=settings, soundcloud=sc_provider, hitmo=hitmo_provider
    )

    async def fake_direct_mp3(
        _track: Track, _quality: int, out_dir: Path
    ) -> tuple[Path, int]:
        mp3 = out_dir / "love_me_not.mp3"
        mp3.write_bytes(b"ID3" + b"\x00" * 4096)
        return mp3, 213

    with (
        patch.object(
            downloader,
            "_download_sync",
            side_effect=yt_dlp.utils.DownloadError(
                "Failed to extract any player response"
            ),
        ),
        patch.object(downloader, "_download_direct_mp3", side_effect=fake_direct_mp3),
    ):
        result = await downloader.download(yt_track, quality=192)
        try:
            assert result.used_fallback is True
            assert result.fallback_provider == "hitmo"
            assert result.duration == 213
            assert result.file_path.exists()
        finally:
            shutil.rmtree(result.temp_dir, ignore_errors=True)


@pytest.mark.asyncio
async def test_downloader_raises_download_error_when_only_wrong_songs_exist(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    yt_track = Track(
        key=make_track_key("ytmusic", "rare123"),
        raw_id="rare123",
        provider="ytmusic",
        title="Unique Song Title",
        artist="Exact Artist",
        duration=200,
        url="https://www.youtube.com/watch?v=rare123",
    )
    wrong_candidate = Track(
        key="wrong",
        raw_id="wrong",
        provider="soundcloud",
        title="Completely Unrelated Track",
        artist="Random DJ",
        duration=200,
        url="https://soundcloud.com/x/wrong",
    )

    sc_provider = MagicMock()
    sc_provider.search = AsyncMock(return_value=[wrong_candidate])
    hitmo_provider = MagicMock()
    hitmo_provider.search = AsyncMock(return_value=[])

    downloader = Downloader(
        settings=settings, soundcloud=sc_provider, hitmo=hitmo_provider
    )

    with patch.object(
        downloader,
        "_download_sync",
        side_effect=yt_dlp.utils.DownloadError("Failed to extract any player response"),
    ):
        with pytest.raises(DownloadError):
            await downloader.download(yt_track, quality=192)
