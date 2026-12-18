"""Tests for mass-market clean UI, 1-tap 320k/max-quality pipeline, async HLS, Cloud DB sync & Admin panel."""

from __future__ import annotations

import asyncio
import io
import re
import shutil
import wave
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.audio_fx import AudioFxProcessor
from src.cloud_db import (
    CloudDatabase,
    TelegramCloudClient,
    TursoHttpClient,
    _encode_turso_arg,
    _parse_turso_result,
    create_cloud_db,
    normalize_turso_http_url,
)
from src.config import DEFAULT_ADMIN_ID, Settings, load_settings
from src.downloader import Downloader, parse_hls_playlist
from src.ffmpeg_utils import transcode_mp3_bytes
from src.handlers.admin import cb_admin_stats, cb_admin_sync, cmd_admin, format_admin_stats
from src.handlers.delivery import _format_audio_caption, deliver_batch
from src.handlers.inline import on_inline_query
from src.handlers.library import _format_stats
from src.handlers.search import _format_search_header, cb_select_track
from src.handlers.start import (
    cmd_start,
    format_help_text,
    format_hub_text,
    format_settings_text,
)
from src.http_client import HttpClient
from src.keyboards import (
    build_audio_action_keyboard,
    build_charts_keyboard,
    build_favorites_keyboard,
    build_fx_studio_keyboard,
    build_history_keyboard,
    build_main_hub_keyboard,
    build_search_keyboard,
    build_settings_keyboard,
)
from src.middlewares import UserTrackingMiddleware
from src.models import (
    TARGET_QUALITY,
    AdminStats,
    Track,
    UserSettings,
    UserStats,
    make_track_key,
)
from src.providers.sc_api import select_best_transcodings
from src.storage import Storage

BANNED_USER_UI_RE = re.compile(
    r"soundcloud|shazam|ffmpeg|lrclib|\bdrm\b|kbps|\bogg\b|\bjson\b|musicbot\s*2\.0|кэш|inline-поиск|inline-режим",
    re.IGNORECASE,
)


def _make_settings(db_path: Path, admin_ids: frozenset[int] = frozenset({DEFAULT_ADMIN_ID})) -> Settings:
    return Settings(
        bot_token="123:test",
        bot_mode="polling",
        effective_mode="polling",
        webhook_url=None,
        webhook_secret="secret",
        webhook_path="/webhook/test",
        host="127.0.0.1",
        port=10000,
        default_quality=TARGET_QUALITY,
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
        admin_ids=admin_ids,
    )


def _track(
    raw_id: str,
    title: str = "Кукушка",
    artist: str = "Кино",
    stream_url: str | None = None,
    hls_url: str | None = None,
    stream_codec: str | None = None,
) -> Track:
    return Track(
        key=make_track_key("soundcloud", raw_id),
        raw_id=raw_id,
        provider="soundcloud",
        title=title,
        artist=artist,
        duration=210,
        url=f"https://soundcloud.com/artist/{raw_id}",
        stream_url=stream_url,
        hls_url=hls_url,
        stream_codec=stream_codec,
    )


# ------------------------------------------------------------ 1. Zero-Geeky Mass-Market UI Audit


def test_user_facing_ui_has_zero_geeky_jargon() -> None:
    cfg = UserSettings(user_id=1)
    tr = _track("t1")
    texts = [
        format_hub_text("my_music_bot", cfg),
        format_help_text("my_music_bot"),
        format_settings_text(cfg),
        _format_search_header("Кино Кукушка", "soundcloud", 18, 0, 6, corrected_from="rbyj"),
        _format_audio_caption(tr, 320, "MP3", 320, "note") or "",
        _format_stats(
            UserStats(
                total_downloads=12,
                unique_tracks=8,
                favorites_count=3,
                playlists_count=2,
                top_artists=(("Кино", 5),),
                total_cached_tracks=999,
            )
        ),
    ]

    for text in texts:
        match = BANNED_USER_UI_RE.search(text)
        assert match is None, f"Geeky term {match.group(0)!r} leaked in UI text:\n{text}"

    keyboards = [
        build_main_hub_keyboard(is_admin=False),
        build_search_keyboard("sid1", [tr], 0, 6, allow_batch=True),
        build_audio_action_keyboard(tr.key, is_fav=False, has_artist=True),
        build_settings_keyboard(),
        build_fx_studio_keyboard(tr.key),
        build_favorites_keyboard([tr], 0),
        build_charts_keyboard([tr], "top", "all", 0),
        build_history_keyboard([tr], ["Кино"], 0),
    ]
    for kb in keyboards:
        for row in kb.inline_keyboard:
            for btn in row:
                match = BANNED_USER_UI_RE.search(btn.text)
                assert match is None, f"Geeky term {match.group(0)!r} leaked in button: {btn.text!r}"
                assert "⚡" not in btn.text or "Ускорить" in btn.text


def test_default_config_sets_320k_and_admin_1369376658(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ADMIN_IDS", raising=False)
    monkeypatch.delenv("DEFAULT_QUALITY", raising=False)
    cfg = load_settings(require_token=False)
    assert cfg.default_quality == 320
    assert DEFAULT_ADMIN_ID == 1369376658
    assert 1369376658 in cfg.admin_ids


# ------------------------------------------------------------ 2. 1-Tap Instant Delivery (Search & Deep-Link)


@pytest.mark.asyncio
async def test_search_tap_and_deeplink_download_in_one_click_320(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "oneclick.db")
    await storage.init()
    settings = _make_settings(tmp_path / "oneclick.db")
    tr = _track("instant1", "Группа крови", "Кино")
    await storage.save_tracks([tr])
    await storage.save_cached_audio(tr.key, 320, "fid_320_fast", 5_000_000, track=tr)
    sid = await storage.create_search_session(10, "Кино", "soundcloud", [tr.key])

    downloader = MagicMock()
    message = SimpleNamespace(
        message_id=50,
        chat=SimpleNamespace(id=500),
        from_user=SimpleNamespace(id=10),
        answer=AsyncMock(),
        answer_audio=AsyncMock(),
    )
    bot = SimpleNamespace(delete_message=AsyncMock())
    cb = SimpleNamespace(
        data=f"tr:{sid}:0",
        message=message,
        bot=bot,
        from_user=SimpleNamespace(id=10),
        answer=AsyncMock(),
    )

    try:
        # 1. Tapping track in search delivers directly (no quality picker!)
        await cb_select_track(cb, storage, downloader, settings)
        message.answer_audio.assert_awaited_once()
        assert message.answer_audio.await_args.kwargs["audio"] == "fid_320_fast"
        assert message.answer_audio.await_args.kwargs["caption"] is None

        # 2. Deep-link /start dl_<key> delivers directly in 1 tap!
        message2 = SimpleNamespace(
            message_id=51,
            chat=SimpleNamespace(id=500),
            from_user=SimpleNamespace(id=10),
            bot=bot,
            answer=AsyncMock(),
            answer_audio=AsyncMock(),
        )
        cmd = SimpleNamespace(args=f"dl_{tr.key}")
        await cmd_start(message2, cmd, storage, settings, downloader=downloader)
        message2.answer_audio.assert_awaited_once()
        assert message2.answer_audio.await_args.kwargs["audio"] == "fid_320_fast"
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_inline_results_have_no_quality_or_provider_info(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "inline_clean.db")
    await storage.init()
    settings = _make_settings(tmp_path / "inline_clean.db")
    tr_cached = _track("inc1", "Song Cached", "Band A")
    tr_uncached = _track("inc2", "Song Fresh", "Band B")
    await storage.save_tracks([tr_cached, tr_uncached])
    await storage.save_cached_audio(tr_cached.key, 320, "fid_c1", 4000, track=tr_cached)

    music_service = MagicMock()
    music_service.search_rich = AsyncMock(
        return_value=SimpleNamespace(tracks=[tr_cached, tr_uncached])
    )
    iq = SimpleNamespace(
        query="band",
        from_user=SimpleNamespace(id=42),
        bot=SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="mybot"))),
        answer=AsyncMock(),
    )
    try:
        await on_inline_query(iq, music_service, storage, settings, bot_username="mybot")
        results = iq.answer.await_args.kwargs["results"]
        assert len(results) == 2
        assert getattr(results[0], "caption", None) is None
        assert "SoundCloud" not in results[1].description
        assert "kbps" not in results[1].input_message_content.message_text
        btn_text = results[1].reply_markup.inline_keyboard[0][0].text
        assert "kbps" not in btn_text
    finally:
        await storage.close()


# ------------------------------------------------------------ 3. High-Speed Stream Selection, Async HLS, Recent FX Reuse & Batch Pipelining


def test_select_best_transcodings_ranks_hq_aac_above_mp3_and_opus() -> None:
    raw = {
        "policy": "ALLOW",
        "duration": 200_000,
        "media": {
            "transcodings": [
                {
                    "url": "https://api-v2.soundcloud.com/media/1/stream/opus",
                    "preset": "opus_0_0",
                    "snipped": False,
                    "format": {"protocol": "hls", "mime_type": "audio/ogg; codecs=\"opus\""},
                },
                {
                    "url": "https://api-v2.soundcloud.com/media/1/stream/progressive",
                    "preset": "mp3_1_0",
                    "snipped": False,
                    "format": {"protocol": "progressive", "mime_type": "audio/mpeg"},
                },
                {
                    "url": "https://api-v2.soundcloud.com/media/1/stream/aac160",
                    "preset": "aac_160k",
                    "snipped": False,
                    "format": {"protocol": "hls", "mime_type": "audio/mp4; codecs=\"mp4a.40.2\""},
                },
            ]
        },
    }
    is_drm, prog, hls, codec = select_best_transcodings(raw)
    assert is_drm is False
    assert prog == "https://api-v2.soundcloud.com/media/1/stream/progressive"
    assert hls == "https://api-v2.soundcloud.com/media/1/stream/aac160"
    assert codec == "aac_160"


def test_parse_hls_playlist_handles_media_map_master_and_encrypted() -> None:
    m3u8_map = (
        "#EXTM3U\n"
        '#EXT-X-MAP:URI="init.mp4"\n'
        "#EXTINF:5.0,\n"
        "seg1.m4s\n"
        "#EXTINF:5.0,\n"
        "https://cdn.example.com/seg2.m4s\n"
    )
    kind, init_url, segs = parse_hls_playlist(m3u8_map, "https://cdn.example.com/list/index.m3u8")
    assert kind == "media"
    assert init_url == "https://cdn.example.com/list/init.mp4"
    assert segs == [
        "https://cdn.example.com/list/seg1.m4s",
        "https://cdn.example.com/seg2.m4s",
    ]

    m3u8_enc = '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="key.bin"\nseg1.ts\n'
    assert parse_hls_playlist(m3u8_enc, "https://cdn.example.com/p.m3u8")[0] == "encrypted"

    m3u8_master = (
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=128000\nlow.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=256000\nhigh.m3u8\n"
    )
    mk, best_var, _ = parse_hls_playlist(m3u8_master, "https://cdn.example.com/m.m3u8")
    assert mk == "master"
    assert best_var == "https://cdn.example.com/high.m3u8"


@pytest.mark.asyncio
async def test_pure_async_mp3_hls_and_recent_audio_fx_reuse(tmp_path: Path) -> None:
    # Build a real valid 2-second MP3 byte payload to serve as 2 HLS segments
    wav_buf = io.BytesIO()
    with wave.open(wav_buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(44100)
        wf.writeframes(b"\x00\x00" * 88200)
    real_mp3 = await transcode_mp3_bytes(wav_buf.getvalue(), quality=320, title="S", artist="A")
    mid = len(real_mp3) // 2
    seg1, seg2 = real_mp3[:mid], real_mp3[mid:]

    playlist_body = "#EXTM3U\n#EXTINF:1.0,\nhttps://cdn.test/seg1.mp3\n#EXTINF:1.0,\nhttps://cdn.test/seg2.mp3\n"

    class FakeResp:
        def __init__(self, data: bytes | str, status: int = 200) -> None:
            self._data = data
            self.status = status

        async def __aenter__(self) -> FakeResp:
            return self

        async def __aexit__(self, *_args: object) -> None:
            pass

        async def text(self, errors: str = "ignore") -> str:
            return self._data if isinstance(self._data, str) else self._data.decode()

        async def read(self) -> bytes:
            return self._data if isinstance(self._data, bytes) else self._data.encode()

    class FakeSession:
        def get(self, url: str, **_kwargs: Any) -> FakeResp:
            if url.endswith("list.m3u8"):
                return FakeResp(playlist_body)
            if url.endswith("seg1.mp3"):
                return FakeResp(seg1)
            if url.endswith("seg2.mp3"):
                return FakeResp(seg2)
            return FakeResp(b"", status=404)

    fake_http = MagicMock()
    fake_http.get_session.return_value = FakeSession()
    fake_sc_api = MagicMock()
    fake_sc_api.resolve_stream_url = AsyncMock(return_value="https://cdn.test/list.m3u8")

    settings = _make_settings(tmp_path / "hls.db")
    downloader = Downloader(
        settings=settings,
        soundcloud=MagicMock(),
        http_client=fake_http,
        sc_api=fake_sc_api,
    )
    track = _track(
        "hls_mp3_1",
        "Fast Track",
        "Artist",
        hls_url="https://api-v2.soundcloud.com/media/hls/mp3",
        stream_codec="mp3_hls",
    )

    # Download happens purely in RAM (0 temp files, 0 yt-dlp, 0 FFmpeg!)
    res = await downloader.download(track, quality=320)
    assert res.audio_bytes is not None
    assert res.file_path is None
    assert res.temp_dir is None
    assert res.quality == 320
    assert res.file_size > 1000

    # AudioFxProcessor MUST reuse _RecentAudioCache without calling downloader.download again!
    downloader.download = AsyncMock(side_effect=AssertionError("Should reuse RAM cache!"))  # type: ignore[method-assign]
    fx = AudioFxProcessor(downloader=downloader)
    fx_res = await fx.render_track_fx(track, "bass")
    try:
        assert fx_res.file_path.exists()
        assert fx_res.file_size > 1000
    finally:
        shutil.rmtree(fx_res.temp_dir, ignore_errors=True)


# ------------------------------------------------------------ 4. Cloud DB (Turso + Hydration + Write-Behind Sync)


class _InMemoryCloudDb(CloudDatabase):
    """Deterministic in-memory CloudDatabase double to verify full hydration & write-behind sync."""

    backend_name = "Turso Cloud"

    def __init__(self) -> None:
        self.users: dict[int, dict[str, Any]] = {}
        self.tracks: dict[str, dict[str, Any]] = {}
        self.audio_cache: dict[tuple[str, int], dict[str, Any]] = {}
        self.fp_cache: dict[tuple[str, int], dict[str, Any]] = {}
        self.fx_cache: dict[tuple[str, str], dict[str, Any]] = {}
        self.settings: dict[int, dict[str, Any]] = {}
        self.favorites: dict[tuple[int, str], int] = {}
        self.playlists: dict[str, dict[str, Any]] = {}
        self.playlist_tracks: dict[tuple[str, str], dict[str, Any]] = {}
        self.downloads: list[dict[str, Any]] = []
        self.search_history: list[dict[str, Any]] = []
        self.group_settings: dict[int, dict[str, Any]] = {}
        self.kv: dict[str, tuple[str, int]] = {}

    async def init(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def ping(self) -> int:
        return 12

    async def upsert_user(
        self, user_id: int, username: str | None, first_name: str | None, now: int
    ) -> None:
        prev = self.users.get(user_id)
        if prev:
            prev["username"] = username or prev["username"]
            prev["first_name"] = first_name or prev["first_name"]
            prev["last_seen_at"] = max(prev["last_seen_at"], now)
            prev["interactions_count"] += 1
        else:
            self.users[user_id] = {
                "user_id": user_id,
                "username": username,
                "first_name": first_name,
                "first_seen_at": now,
                "last_seen_at": now,
                "interactions_count": 1,
            }

    async def upsert_tracks(self, tracks: list[Track], now: int) -> None:
        for t in tracks:
            self.tracks[t.key] = {
                "key": t.key,
                "raw_id": t.raw_id,
                "provider": t.provider,
                "title": t.title,
                "artist": t.artist,
                "duration": t.duration,
                "url": t.url,
                "thumbnail_url": t.thumbnail_url,
                "album": t.album,
                "extra_urls_json": "[]",
                "artist_id": t.artist_id,
                "genre": t.genre,
                "play_count": t.play_count,
                "like_count": t.like_count,
                "stream_url": t.stream_url,
                "hls_url": t.hls_url,
                "stream_codec": t.stream_codec,
                "updated_at": now,
            }

    async def upsert_audio_cache(
        self,
        track_key: str,
        quality: int,
        file_id: str,
        file_size: int,
        now: int,
        fingerprint: str | None = None,
    ) -> None:
        self.audio_cache[(track_key, quality)] = {
            "track_key": track_key,
            "quality": quality,
            "file_id": file_id,
            "file_size": file_size,
            "created_at": now,
        }
        if fingerprint:
            self.fp_cache[(fingerprint, quality)] = {
                "fingerprint": fingerprint,
                "quality": quality,
                "file_id": file_id,
                "file_size": file_size,
                "created_at": now,
            }

    async def delete_audio_cache(
        self, track_key: str, quality: int, fingerprint: str | None = None
    ) -> None:
        self.audio_cache.pop((track_key, quality), None)
        if fingerprint:
            self.fp_cache.pop((fingerprint, quality), None)

    async def lookup_audio_cache(
        self, track_key: str, quality: int, fingerprint: str | None = None
    ) -> str | None:
        row = self.audio_cache.get((track_key, quality))
        if row:
            return str(row["file_id"])
        if fingerprint:
            fp_row = self.fp_cache.get((fingerprint, quality))
            if fp_row:
                return str(fp_row["file_id"])
        return None

    async def upsert_user_attribution(
        self,
        user_id: int,
        referred_by: int | None,
        source: str | None,
        username: str | None,
        first_name: str | None,
        now: int,
    ) -> None:
        prev = self.users.get(user_id)
        if prev:
            prev["username"] = username or prev["username"]
            prev["first_name"] = first_name or prev["first_name"]
            prev["last_seen_at"] = max(prev["last_seen_at"], now)
            if prev.get("referred_by") is None and referred_by is not None:
                prev["referred_by"] = referred_by
            if prev.get("source") is None and source is not None:
                prev["source"] = source
        else:
            self.users[user_id] = {
                "user_id": user_id,
                "username": username,
                "first_name": first_name,
                "first_seen_at": now,
                "last_seen_at": now,
                "interactions_count": 1,
                "referred_by": referred_by,
                "source": source,
            }

    async def upsert_audio_fx_cache(
        self, track_key: str, fx_name: str, file_id: str, file_size: int, now: int
    ) -> None:
        self.fx_cache[(track_key, fx_name)] = {
            "track_key": track_key,
            "fx_name": fx_name,
            "file_id": file_id,
            "file_size": file_size,
            "created_at": now,
        }

    async def delete_audio_fx_cache(self, track_key: str, fx_name: str) -> None:
        self.fx_cache.pop((track_key, fx_name), None)

    async def record_search_query(self, user_id: int, query: str, now: int) -> None:
        self.search_history = [
            r
            for r in self.search_history
            if not (r["user_id"] == user_id and r["query"].lower() == query.lower())
        ]
        self.search_history.append({"user_id": user_id, "query": query, "created_at": now})

    async def upsert_group_settings(self, chat_id: int, auto_links: bool, now: int) -> None:
        self.group_settings[chat_id] = {
            "chat_id": chat_id,
            "auto_links": 1 if auto_links else 0,
            "updated_at": now,
        }

    async def upsert_user_settings(
        self,
        user_id: int,
        auto_clean: bool,
        show_track_actions: bool,
        now: int,
        *,
        quality: int = TARGET_QUALITY,
        quick_download: bool = True,
        hide_branding: bool = False,
    ) -> None:
        self.settings[user_id] = {
            "user_id": user_id,
            "quality": quality,
            "auto_clean": 1 if auto_clean else 0,
            "quick_download": 1 if quick_download else 0,
            "show_track_actions": 1 if show_track_actions else 0,
            "hide_branding": 1 if hide_branding else 0,
            "updated_at": now,
        }

    async def set_favorite(
        self, user_id: int, track_key: str, added: bool, now: int
    ) -> None:
        if added:
            self.favorites[(user_id, track_key)] = now
        else:
            self.favorites.pop((user_id, track_key), None)

    async def upsert_playlist(
        self, share_code: str, user_id: int, name: str, created_at: int, updated_at: int
    ) -> None:
        self.playlists[share_code] = {
            "share_code": share_code,
            "user_id": user_id,
            "name": name,
            "created_at": created_at,
            "updated_at": updated_at,
        }

    async def delete_playlist(self, share_code: str, user_id: int) -> None:
        pl = self.playlists.get(share_code)
        if pl is None or pl["user_id"] != user_id:
            return
        self.playlists.pop(share_code, None)
        for k in list(self.playlist_tracks.keys()):
            if k[0] == share_code:
                self.playlist_tracks.pop(k, None)

    async def set_playlist_track(
        self, share_code: str, track_key: str, added: bool, position: int, now: int
    ) -> None:
        if added:
            self.playlist_tracks[(share_code, track_key)] = {
                "share_code": share_code,
                "track_key": track_key,
                "position": position,
                "added_at": now,
            }
        else:
            self.playlist_tracks.pop((share_code, track_key), None)

    async def record_download(
        self, user_id: int, track_key: str, quality: int, now: int
    ) -> None:
        self.downloads.append(
            {"user_id": user_id, "track_key": track_key, "quality": quality, "created_at": now}
        )

    async def set_kv(self, key: str, value: str, now: int) -> None:
        self.kv[key] = (value, now)

    async def load_hydration_snapshot(self, max_cached_tracks: int = 8000) -> dict[str, Any]:
        _ = max_cached_tracks
        return {
            "users": list(self.users.values()),
            "kv": [{"key": k, "value": v, "updated_at": ts} for k, (v, ts) in self.kv.items()],
            "user_settings": list(self.settings.values()),
            "audio_cache": list(self.audio_cache.values()),
            "audio_fp_cache": list(self.fp_cache.values()),
            "audio_fx_cache": list(self.fx_cache.values()),
            "favorites": [
                {"user_id": u, "track_key": tk, "created_at": ts}
                for (u, tk), ts in self.favorites.items()
            ],
            "playlists": list(self.playlists.values()),
            "playlist_tracks": list(self.playlist_tracks.values()),
            "downloads": list(self.downloads),
            "search_history": list(self.search_history),
            "group_settings": list(self.group_settings.values()),
            "tracks": list(self.tracks.values()),
        }

    async def get_admin_stats(self, now: int) -> AdminStats:
        day_ago = now - 86400
        return AdminStats(
            total_users=len(self.users),
            new_users_24h=sum(1 for u in self.users.values() if u["first_seen_at"] >= day_ago),
            new_users_7d=len(self.users),
            active_users_24h=sum(1 for u in self.users.values() if u["last_seen_at"] >= day_ago),
            active_users_7d=len(self.users),
            active_users_30d=len(self.users),
            total_downloads=len(self.downloads),
            downloads_24h=len(self.downloads),
            cached_tracks=len(self.audio_cache),
            favorites_count=len(self.favorites),
            playlists_count=len(self.playlists),
            db_backend=self.backend_name,
            cloud_connected=True,
            cloud_latency_ms=15,
        )


def test_turso_hrana_v2_encoding_and_url_normalization() -> None:
    assert (
        normalize_turso_http_url("libsql://music-db-user.turso.io/")
        == "https://music-db-user.turso.io"
    )
    # 64-bit Telegram user IDs MUST be encoded as string integers in Hrana v2
    assert _encode_turso_arg(1369376658) == {"type": "integer", "value": "1369376658"}
    assert _encode_turso_arg(True) == {"type": "integer", "value": "1"}
    assert _encode_turso_arg(None) == {"type": "null"}
    assert _encode_turso_arg("hello") == {"type": "text", "value": "hello"}

    parsed = _parse_turso_result(
        {
            "type": "ok",
            "response": {
                "result": {
                    "cols": [{"name": "total_users"}, {"name": "label"}],
                    "rows": [[{"type": "integer", "value": "42"}, {"type": "text", "value": "ok"}]],
                }
            },
        }
    )
    assert parsed == [{"total_users": 42, "label": "ok"}]


@pytest.mark.asyncio
async def test_cloud_sync_survives_ephemeral_redeploy(tmp_path: Path) -> None:
    cloud = _InMemoryCloudDb()

    # Instance 1 (before Render redeploy)
    s1 = Storage(tmp_path / "ephemeral_1.db", cloud_db=cloud)
    await s1.init()
    tr = _track("persist1", "Звезда по имени Солнце", "Кино")
    await s1.save_tracks([tr])
    await s1.touch_user(1369376658, "admin", "Admin")
    await s1.touch_user(90001, "alice", "Alice")
    await s1.save_cached_audio(tr.key, 320, "fid_cloud_320", 7_000_000, track=tr)
    await s1.toggle_favorite(90001, tr.key)
    pl = await s1.create_playlist(90001, "В машину")
    await s1.toggle_playlist_track(pl.id, 90001, tr.key)
    await s1.set_kv("sc_client_id", "x" * 32)
    await s1.record_download(90001, tr.key, 320)
    await s1.close()  # Automatically flushes write-behind sync queue!

    # Instance 2 (fresh blank container after Render wipe!)
    s2 = Storage(tmp_path / "ephemeral_2_wiped.db", cloud_db=cloud)
    await s2.init()
    try:
        # Everything survived the container wipe via Cloud DB hydration!
        assert await s2.get_kv("sc_client_id") == "x" * 32
        assert await s2.get_cached_audio_for_track(tr, 320) == "fid_cloud_320"
        favs = await s2.get_favorites(90001)
        assert [t.key for t in favs] == [tr.key]
        pls = await s2.get_user_playlists(90001)
        assert len(pls) == 1 and pls[0].name == "В машину" and pls[0].track_count == 1
        admin_stats = await s2.get_admin_stats()
        assert admin_stats.total_users == 2
        assert admin_stats.total_downloads == 1
        assert admin_stats.cloud_connected is True
    finally:
        await s2.close()


# ------------------------------------------------------------ 5. Admin Panel (ID 1369376658) & UserTrackingMiddleware


@pytest.mark.asyncio
async def test_user_tracking_middleware_and_strict_admin_access(tmp_path: Path) -> None:
    cloud = _InMemoryCloudDb()
    storage = Storage(tmp_path / "admin.db", cloud_db=cloud)
    await storage.init()
    settings = _make_settings(tmp_path / "admin.db")

    mw = UserTrackingMiddleware(storage=storage, debounce_sec=60.0)
    handler = AsyncMock(return_value="ok")

    try:
        # Simulate 3 distinct users interacting with the bot
        for uid, uname in ((1369376658, "boss"), (1001, "u1"), (1002, "u2")):
            ev = SimpleNamespace(from_user=SimpleNamespace(id=uid, username=uname, first_name=uname, is_bot=False))
            await mw(handler, ev, {})
            # Second immediate event from same user is RAM-debounced
            await mw(handler, ev, {})

        if mw._bg_tasks:
            await asyncio.gather(*list(mw._bg_tasks))
        await storage.flush_cloud_sync(timeout_sec=3.0)

        # 1. Non-admin user gets ZERO response from /admin and denied on adm:open
        msg_stranger = SimpleNamespace(
            message_id=1,
            chat=SimpleNamespace(id=1001),
            from_user=SimpleNamespace(id=1001),
            answer=AsyncMock(),
        )
        await cmd_admin(msg_stranger, storage, settings)
        msg_stranger.answer.assert_not_awaited()

        cb_stranger = SimpleNamespace(
            data="adm:open",
            from_user=SimpleNamespace(id=1001),
            message=SimpleNamespace(edit_text=AsyncMock()),
            answer=AsyncMock(),
        )
        await cb_admin_stats(cb_stranger, storage, settings)
        cb_stranger.message.edit_text.assert_not_awaited()
        assert "Нет доступа" in cb_stranger.answer.await_args.args[0]

        # 2. Admin (1369376658) sees exact user count & Cloud DB status!
        msg_admin = SimpleNamespace(
            message_id=2,
            chat=SimpleNamespace(id=1369376658),
            from_user=SimpleNamespace(id=1369376658),
            answer=AsyncMock(return_value=SimpleNamespace(message_id=3)),
        )
        await cmd_admin(msg_admin, storage, settings)
        msg_admin.answer.assert_awaited_once()
        admin_text = msg_admin.answer.await_args.args[0]
        assert "Всего пользователей:</b> 3" in admin_text
        assert "Turso Cloud" in admin_text

        # 3. Main hub keyboard hides admin button for regular users, shows for admin
        user_kb_cbs = [
            b.callback_data
            for row in build_main_hub_keyboard(is_admin=False).inline_keyboard
            for b in row
        ]
        admin_kb_cbs = [
            b.callback_data
            for row in build_main_hub_keyboard(is_admin=True).inline_keyboard
            for b in row
        ]
        assert "adm:open" not in user_kb_cbs
        assert "adm:open" in admin_kb_cbs

        # 4. Admin sync button flushes cleanly
        cb_sync = SimpleNamespace(
            data="adm:sync",
            from_user=SimpleNamespace(id=1369376658),
            message=SimpleNamespace(edit_text=AsyncMock()),
            answer=AsyncMock(),
        )
        await cb_admin_sync(cb_sync, storage, settings)
        cb_sync.message.edit_text.assert_awaited_once()
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_turso_http_client_end_to_end_pipeline() -> None:
    from aiohttp import web

    received_auth: list[str] = []
    received_sqls: list[str] = []

    async def handle_pipeline(request: web.Request) -> web.Response:
        received_auth.append(request.headers.get("Authorization", ""))
        body = await request.json()
        results = []
        for req in body.get("requests") or []:
            if req.get("type") == "close":
                results.append({"type": "ok", "response": {"type": "close"}})
                continue
            sql = str((req.get("stmt") or {}).get("sql") or "")
            received_sqls.append(sql)
            if "SELECT 1" in sql:
                results.append(
                    {
                        "type": "ok",
                        "response": {
                            "type": "execute",
                            "result": {
                                "cols": [{"name": "ok"}],
                                "rows": [[{"type": "integer", "value": "1"}]],
                            },
                        },
                    }
                )
            elif "FROM cloud_users" in sql:
                results.append(
                    {
                        "type": "ok",
                        "response": {
                            "type": "execute",
                            "result": {
                                "cols": [
                                    {"name": "total_users"},
                                    {"name": "new_24h"},
                                    {"name": "new_7d"},
                                    {"name": "act_24h"},
                                    {"name": "act_7d"},
                                    {"name": "act_30d"},
                                ],
                                "rows": [
                                    [
                                        {"type": "integer", "value": "77"},
                                        {"type": "integer", "value": "5"},
                                        {"type": "integer", "value": "21"},
                                        {"type": "integer", "value": "14"},
                                        {"type": "integer", "value": "40"},
                                        {"type": "integer", "value": "65"},
                                    ]
                                ],
                            },
                        },
                    }
                )
            elif "FROM cloud_downloads" in sql:
                results.append(
                    {
                        "type": "ok",
                        "response": {
                            "type": "execute",
                            "result": {
                                "cols": [{"name": "total_dl"}, {"name": "dl_24h"}],
                                "rows": [
                                    [
                                        {"type": "integer", "value": "320"},
                                        {"type": "integer", "value": "28"},
                                    ]
                                ],
                            },
                        },
                    }
                )
            else:
                results.append(
                    {
                        "type": "ok",
                        "response": {
                            "type": "execute",
                            "result": {
                                "cols": [{"name": "c"}],
                                "rows": [[{"type": "integer", "value": "10"}]],
                            },
                        },
                    }
                )
        return web.json_response({"results": results})

    app = web.Application()
    app.router.add_post("/v2/pipeline", handle_pipeline)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    http_client = HttpClient()
    client = TursoHttpClient(
        database_url=f"http://127.0.0.1:{port}",
        auth_token="secret-turso-token",
        http_client=http_client,
    )
    try:
        latency = await client.ping()
        assert latency >= 1
        stats = await client.get_admin_stats(now=1_700_000_000)
        assert stats.total_users == 77
        assert stats.new_users_24h == 5
        assert stats.active_users_30d == 65
        assert stats.total_downloads == 320
        assert stats.cloud_connected is True
        assert stats.db_backend == "Turso Cloud"
        assert all(h == "Bearer secret-turso-token" for h in received_auth)
        formatted = format_admin_stats(stats)
        assert "77" in formatted and "Turso Cloud" in formatted
    finally:
        await http_client.close()
        await runner.cleanup()


@pytest.mark.asyncio
async def test_deliver_batch_pipelined_delivery(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "batch.db")
    await storage.init()
    settings = _make_settings(tmp_path / "batch.db")
    t1 = _track("b1", "Track One", "Artist")
    t2 = _track("b2", "Track Two", "Artist")
    await storage.save_tracks([t1, t2])
    await storage.save_cached_audio(t1.key, 320, "fid_b1", 1000, track=t1)
    await storage.save_cached_audio(t2.key, 320, "fid_b2", 1000, track=t2)

    prog_msg = SimpleNamespace(message_id=99, edit_text=AsyncMock(), delete=AsyncMock())
    message = SimpleNamespace(
        message_id=98,
        chat=SimpleNamespace(id=300),
        answer=AsyncMock(return_value=prog_msg),
        answer_audio=AsyncMock(),
    )
    bot = SimpleNamespace(delete_message=AsyncMock())
    downloader = MagicMock()

    try:
        await deliver_batch(
            message=message,
            bot=bot,
            user_id=55,
            tracks=[t1, t2],
            title="Мой плейлист",
            storage=storage,
            downloader=downloader,
            settings=settings,
        )
        assert message.answer_audio.await_count == 2
        sent_fids = [
            call.kwargs["audio"] for call in message.answer_audio.await_args_list
        ]
        assert sent_fids == ["fid_b1", "fid_b2"]
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_zero_config_telegram_cloud_db_survives_redeploy_with_zero_spam(
    tmp_path: Path,
) -> None:
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import EditMessageMedia

    # Simulate Telegram's server-side pinned document storage in admin chat 1369376658
    tg_state: dict[str, Any] = {"pinned": None, "files": {}, "next_msg_id": 500}

    async def fake_send_document(chat_id: int, document: Any, caption: str = "", disable_notification: bool = False) -> Any:
        assert chat_id == 1369376658
        assert disable_notification is True
        msg_id = tg_state["next_msg_id"]
        tg_state["next_msg_id"] += 1
        fid = f"tg_doc_{msg_id}"
        tg_state["files"][fid] = document.data
        msg = SimpleNamespace(
            message_id=msg_id,
            caption=caption,
            document=SimpleNamespace(file_id=fid, file_name=document.filename),
        )
        tg_state["last_sent"] = msg
        return msg

    async def fake_pin_chat_message(chat_id: int, message_id: int, disable_notification: bool = False) -> None:
        assert chat_id == 1369376658
        assert disable_notification is True
        tg_state["pinned"] = tg_state["last_sent"]

    async def fake_edit_message_media(chat_id: int, message_id: int, media: Any) -> None:
        assert chat_id == 1369376658
        if tg_state["pinned"] is None or tg_state["pinned"].message_id != message_id:
            raise TelegramBadRequest(
                method=EditMessageMedia(media=media),
                message="Bad Request: message to edit not found",
            )
        fid = f"tg_doc_edit_{len(tg_state['files'])}"
        tg_state["files"][fid] = media.media.data
        tg_state["pinned"] = SimpleNamespace(
            message_id=message_id,
            caption=media.caption,
            document=SimpleNamespace(file_id=fid, file_name=media.media.filename),
        )

    async def fake_get_chat(chat_id: int) -> Any:
        assert chat_id == 1369376658
        return SimpleNamespace(id=chat_id, pinned_message=tg_state["pinned"])

    async def fake_get_file(file_id: str) -> Any:
        return SimpleNamespace(file_path=file_id)

    async def fake_download_file(file_path: str) -> io.BytesIO:
        return io.BytesIO(tg_state["files"][file_path])

    fake_bot = SimpleNamespace(
        send_document=AsyncMock(side_effect=fake_send_document),
        pin_chat_message=AsyncMock(side_effect=fake_pin_chat_message),
        edit_message_media=AsyncMock(side_effect=fake_edit_message_media),
        get_chat=AsyncMock(side_effect=fake_get_chat),
        get_file=AsyncMock(side_effect=fake_get_file),
        download_file=AsyncMock(side_effect=fake_download_file),
    )

    settings = _make_settings(tmp_path / "tg_inst1.db")
    http_client = HttpClient()

    # 1. With ZERO external cloud env vars, create_cloud_db auto-selects TelegramCloudClient!
    cloud1 = create_cloud_db(settings, http_client, bot=fake_bot)
    assert isinstance(cloud1, TelegramCloudClient)
    assert cloud1.chat_id == 1369376658

    s1 = Storage(tmp_path / "tg_inst1.db", cloud_db=cloud1)
    await s1.init()
    tr = _track("tg1", "Перемен", "Кино")
    await s1.save_tracks([tr])
    await s1.touch_user(1369376658, "boss", "Boss")
    await s1.touch_user(77701, "user1", "User 1")
    await s1.save_cached_audio(tr.key, 320, "fid_tg_320", 6_500_000, track=tr)
    await s1.toggle_favorite(77701, tr.key)
    pl = await s1.create_playlist(77701, "Избранное 2026")
    await s1.toggle_playlist_track(pl.id, 77701, tr.key)
    await s1.record_download(77701, tr.key, 320)
    await s1.set_kv("sc_client_id", "z" * 32)

    # First flush creates & pins ONE single silent message
    assert await s1.flush_cloud_sync(timeout_sec=5.0) is True
    assert fake_bot.send_document.await_count == 1
    assert fake_bot.pin_chat_message.await_count == 1
    assert fake_bot.edit_message_media.await_count == 0

    # Second write + flush edits the SAME pinned message in-place (ZERO spam!)
    await s1.touch_user(77702, "user2", "User 2")
    assert await s1.flush_cloud_sync(timeout_sec=5.0) is True
    assert fake_bot.send_document.await_count == 1
    assert fake_bot.edit_message_media.await_count == 1
    await s1.close()

    # 2. Container wiped on Render -> fresh blank SQLite hydrates 100% from Telegram Cloud!
    cloud2 = create_cloud_db(settings, http_client, bot=fake_bot)
    assert isinstance(cloud2, TelegramCloudClient)
    s2 = Storage(tmp_path / "tg_inst2_wiped.db", cloud_db=cloud2)
    await s2.init()
    try:
        assert await s2.get_kv("sc_client_id") == "z" * 32
        assert await s2.get_cached_audio_for_track(tr, 320) == "fid_tg_320"
        assert [t.key for t in await s2.get_favorites(77701)] == [tr.key]
        pls = await s2.get_user_playlists(77701)
        assert len(pls) == 1 and pls[0].name == "Избранное 2026" and pls[0].track_count == 1

        stats = await s2.get_admin_stats()
        assert stats.total_users == 3
        assert stats.total_downloads == 1
        assert stats.cloud_connected is True
        assert "Telegram Cloud" in stats.db_backend

        # 3. Recovery if pinned message gets deleted -> seamlessly recreates & re-pins!
        tg_state["pinned"] = None
        await s2.touch_user(77703, "user3", "User 3")
        assert await s2.flush_cloud_sync(timeout_sec=5.0) is True
        assert fake_bot.send_document.await_count == 2
        assert tg_state["pinned"] is not None
    finally:
        await s2.close()
        await http_client.close()
