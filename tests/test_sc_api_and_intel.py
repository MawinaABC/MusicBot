"""Unit tests for SoundCloud API v2 client, DRM filtering, cache, query intel, links, and lyrics."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from src.cache import SingleFlight, TTLCache
from src.http_client import HttpClient
from src.link_resolver import LinkResolver, detect_music_platform
from src.lyrics import LyricsService
from src.music_service import MusicService
from src.providers.sc_api import (
    SoundCloudApiClient,
    classify_transcodings,
    normalize_api_track,
    upgrade_artwork_url,
)
from src.providers.soundcloud import rank_soundcloud_entries
from src.query_intel import (
    extract_first_url,
    fallback_layout_fix,
    suggest_layout_fix,
)
from src.storage import Storage


def test_ttl_cache_and_lru_bounds() -> None:
    cache: TTLCache[str, int] = TTLCache(max_entries=2, ttl_sec=60.0)
    cache.set("a", 1)
    cache.set("b", 2)
    assert cache.get("a") == (True, 1)  # touches 'a', so 'b' becomes LRU
    cache.set("c", 3)
    assert cache.get("b") == (False, None)
    assert cache.get("a") == (True, 1)
    assert cache.get("c") == (True, 3)


@pytest.mark.asyncio
async def test_single_flight_deduplicates_concurrent_calls() -> None:
    sf: SingleFlight[str, str] = SingleFlight()
    call_count = 0

    async def _work() -> str:
        nonlocal call_count
        call_count += 1
        await asyncio.sleep(0.03)
        return "result_ok"

    results = await asyncio.gather(*(sf.do("k", _work) for _ in range(5)))
    assert results == ["result_ok"] * 5
    assert call_count == 1


def test_classify_transcodings_and_drm_elimination() -> None:
    # 1. Playable progressive MP3 track
    raw_ok = {
        "id": 1001,
        "title": "Кукушка",
        "permalink_url": "https://soundcloud.com/kino/kukushka",
        "duration": 395_000,
        "policy": "ALLOW",
        "artwork_url": "https://i1.sndcdn.com/artworks-abc-large.jpg",
        "user": {"id": 42, "username": "Кино"},
        "publisher_metadata": {"artist": "Виктор Цой", "album_title": "Чёрный альбом"},
        "media": {
            "transcodings": [
                {
                    "url": "https://api-v2.soundcloud.com/media/1001/stream/progressive",
                    "preset": "mp3_1_0",
                    "snipped": False,
                    "format": {"protocol": "progressive", "mime_type": "audio/mpeg"},
                }
            ]
        },
    }
    is_drm, prog_url, _hls = classify_transcodings(raw_ok)
    assert is_drm is False
    assert prog_url == "https://api-v2.soundcloud.com/media/1001/stream/progressive"

    norm_ok = normalize_api_track(raw_ok)
    assert norm_ok is not None
    assert norm_ok["thumbnail"] == "https://i1.sndcdn.com/artworks-abc-t300x300.jpg"
    assert norm_ok["artist"] == "Виктор Цой"
    assert norm_ok["artist_id"] == "42"
    assert norm_ok["album"] == "Чёрный альбом"
    assert norm_ok["is_drm"] is False

    # 2. Go+ DRM-only track (ctr-encrypted-hls + snipped preview)
    raw_drm = {
        "id": 1002,
        "title": "Кукушка",
        "permalink_url": "https://soundcloud.com/official/kukushka",
        "duration": 395_000,
        "playback_count": 99_000_000,
        "policy": "SNIP",
        "user": {"id": 99, "username": "Кино Official"},
        "media": {
            "transcodings": [
                {
                    "url": "https://api-v2.soundcloud.com/media/1002/preview/progressive",
                    "preset": "mp3_1_0",
                    "snipped": True,
                    "format": {"protocol": "progressive"},
                },
                {
                    "url": "https://api-v2.soundcloud.com/media/1002/stream/ctr-hls",
                    "preset": "aac_160k",
                    "snipped": False,
                    "format": {"protocol": "ctr-encrypted-hls"},
                },
            ]
        },
    }
    is_drm_2, prog_url_2, has_hls_2 = classify_transcodings(raw_drm)
    assert is_drm_2 is True
    assert prog_url_2 is None
    assert has_hls_2 is False

    norm_drm = normalize_api_track(raw_drm)
    assert norm_drm is not None and norm_drm["is_drm"] is True

    # Ranking must completely eliminate DRM track even when it has 99M views!
    ranked = rank_soundcloud_entries("кукушка", [norm_drm, norm_ok], limit=10)
    assert [t.raw_id for t in ranked] == ["1001"]


def test_upgrade_artwork_url_and_filter_modes() -> None:
    assert (
        upgrade_artwork_url("https://i1.sndcdn.com/artworks-123-large.jpg")
        == "https://i1.sndcdn.com/artworks-123-t300x300.jpg"
    )
    entries = [
        {
            "id": "orig",
            "webpage_url": "https://soundcloud.com/a/orig",
            "title": "Song Name",
            "uploader": "Artist",
            "duration": 200,
            "view_count": 500_000,
        },
        {
            "id": "rmx",
            "webpage_url": "https://soundcloud.com/dj/rmx",
            "title": "Song Name (Club Remix)",
            "uploader": "DJ",
            "duration": 210,
            "view_count": 300_000,
        },
        {
            "id": "slow",
            "webpage_url": "https://soundcloud.com/vibe/slow",
            "title": "Song Name (Slowed + Reverb)",
            "uploader": "Vibe",
            "duration": 240,
            "view_count": 200_000,
        },
    ]
    assert rank_soundcloud_entries("song name", entries, 5, filter_mode="originals")[0].raw_id == "orig"
    assert rank_soundcloud_entries("song name", entries, 5, filter_mode="remixes")[0].raw_id == "rmx"
    assert rank_soundcloud_entries("song name", entries, 5, filter_mode="slowed")[0].raw_id == "slow"


def test_query_intel_url_and_keyboard_layout() -> None:
    assert (
        extract_first_url("послушай https://open.spotify.com/track/abc123?si=1.")
        == "https://open.spotify.com/track/abc123?si=1"
    )
    assert detect_music_platform("https://open.spotify.com/track/abc") == "spotify"
    assert detect_music_platform("https://youtu.be/dQw4w9WgXcQ") == "youtube"
    assert detect_music_platform("https://on.soundcloud.com/xyz") == "soundcloud"
    assert detect_music_platform("https://music.apple.com/us/album/x/123") == "apple"
    assert detect_music_platform("https://music.yandex.ru/album/1/track/2") == "yandex"

    # Proactive wrong-layout fixes
    assert suggest_layout_fix("rbyj") == "кино"
    assert suggest_layout_fix("ghbdtn") == "привет"
    assert suggest_layout_fix("иуфедуы") == "beatles"
    assert suggest_layout_fix("beatles") is None
    assert suggest_layout_fix("кукушка") is None

    # Fallback layout conversion for pronounceable mistypes like 'rereirf' -> 'кукушка'
    assert fallback_layout_fix("rereirf") == "кукушка"


@pytest.mark.asyncio
async def test_music_service_layout_fallback_and_link_resolver(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "intel.db")
    await storage.init()
    http_client = HttpClient()
    service = MusicService(storage=storage, http_client=http_client)

    try:
        # Mock SoundCloud API search
        async def _fake_sc_search(q: str, limit: int = 45) -> list[dict]:
            if "кино" in q.lower():
                return [
                    {
                        "id": "777",
                        "webpage_url": "https://soundcloud.com/kino/gruppa-krovi",
                        "title": "Кино - Группа крови",
                        "uploader": "Кино",
                        "duration": 280,
                        "view_count": 1_000_000,
                        "is_drm": False,
                    }
                ]
            return []

        service.sc_api.search_tracks = AsyncMock(side_effect=_fake_sc_search)  # type: ignore[method-assign]

        # Mistyped 'rbyj' -> proactively corrected to 'кино'
        res = await service.search_rich("rbyj", limit=10)
        assert res.corrected_from == "rbyj"
        assert res.effective_query == "кино"
        assert len(res.tracks) == 1
        assert res.tracks[0].raw_id == "777"

        # Spotify link resolver (mocked oEmbed + OG HTML)
        resolver = LinkResolver(http_client=http_client)
        resolver._fetch_json = AsyncMock(return_value={"title": "Группа крови"})  # type: ignore[method-assign]
        resolver._fetch_html = AsyncMock(  # type: ignore[method-assign]
            return_value='<meta property="og:description" content="Кино · Song · 1988">'
        )
        resolved = await resolver.resolve("https://open.spotify.com/track/xyz")
        assert resolved is not None
        assert resolved.platform == "spotify"
        assert resolved.search_query == "Кино Группа крови"

        # YouTube link resolver
        resolver._fetch_json = AsyncMock(  # type: ignore[method-assign]
            return_value={
                "title": "Кукушка (Official Music Video) [HD]",
                "author_name": "Кино - Topic",
            }
        )
        yt_res = await resolver.resolve("https://youtu.be/abc12345678")
        assert yt_res is not None
        assert yt_res.platform == "youtube"
        assert yt_res.search_query == "Кино Кукушка"
    finally:
        await http_client.close()
        await storage.close()


@pytest.mark.asyncio
async def test_lyrics_service_parsing() -> None:
    http_client = HttpClient()
    svc = LyricsService(http_client=http_client)
    try:
        parsed = svc._parse_lrclib_item(
            {
                "trackName": "Кукушка",
                "artistName": "Кино",
                "plainLyrics": "Песен ещё не написанных сколько...",
                "syncedLyrics": "[00:10.00] Песен ещё не написанных сколько...",
            }
        )
        assert parsed is not None
        assert parsed.track_name == "Кукушка"
        assert "Песен ещё" in parsed.plain_lyrics
        assert parsed.synced_lyrics is not None

        # Synced-only fallback strips timestamps
        synced_only = svc._parse_lrclib_item(
            {
                "trackName": "Test",
                "artistName": "Band",
                "plainLyrics": "",
                "syncedLyrics": "[00:05.20] Hello world\n[00:10.00] Second line",
            }
        )
        assert synced_only is not None
        assert synced_only.plain_lyrics == "Hello world\nSecond line"
    finally:
        await http_client.close()


@pytest.mark.asyncio
async def test_sc_api_client_id_caching_and_rotation(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "cid.db")
    await storage.init()
    http_client = HttpClient()
    client = SoundCloudApiClient(http_client=http_client, storage=storage)

    try:
        fake_id = "a" * 32
        client._discover_client_id = AsyncMock(return_value=fake_id)  # type: ignore[method-assign]
        cid1 = await client.get_client_id()
        assert cid1 == fake_id
        assert await storage.get_kv("sc_client_id") == fake_id

        # Second client reads cached client_id from SQLite without discovering
        client2 = SoundCloudApiClient(http_client=http_client, storage=storage)
        client2._discover_client_id = AsyncMock(side_effect=AssertionError("should not discover"))  # type: ignore[method-assign]
        assert await client2.get_client_id() == fake_id
    finally:
        await http_client.close()
        await storage.close()
