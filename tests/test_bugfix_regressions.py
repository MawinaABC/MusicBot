"""Comprehensive regression tests covering all 18 audited bugs and edge cases."""

from __future__ import annotations

import asyncio
import base64
import gzip
import io
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import EditMessageMedia, SendAudio, SendMessage
from aiohttp import web

import bot as bot_module
from src.cloud_db import (
    TELEGRAM_CLOUD_FILENAME,
    TELEGRAM_CLOUD_TAG,
    CloudDbError,
    TelegramCloudClient,
    TursoHttpClient,
)
from src.config import DEFAULT_ADMIN_ID, Settings, load_settings
from src.downloader import (
    Downloader,
    DownloadError,
    TrackDrmProtectedError,
    TrackTooLongError,
)
from src.ffmpeg_utils import communicate_with_timeout
from src.handlers.admin import (
    _PENDING_BROADCAST_TEXT,
    cb_admin_broadcast_execute,
    on_admin_broadcast_text,
    wait_active_broadcasts,
)
from src.handlers.delivery import deliver_track
from src.http_client import HttpClient
from src.middlewares import ErrorGuardMiddleware, PendingInputStore
from src.models import TARGET_QUALITY, Track, make_track_key
from src.storage import Storage
from src.web import create_health_app, render_seo_landing_html
from tests.test_cloud_admin_and_ux import _InMemoryCloudDb


def _make_settings(
    db_path: Path,
    *,
    max_duration_sec: int = 900,
    download_timeout_sec: int = 90,
) -> Settings:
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
        max_duration_sec=max_duration_sec,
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
        download_timeout_sec=download_timeout_sec,
        admin_ids=frozenset({DEFAULT_ADMIN_ID}),
    )


def _track(
    raw_id: str,
    title: str = "Song",
    artist: str = "Artist",
    duration: int = 200,
    hls_url: str | None = None,
    stream_codec: str | None = None,
) -> Track:
    return Track(
        key=make_track_key("soundcloud", raw_id),
        raw_id=raw_id,
        provider="soundcloud",
        title=title,
        artist=artist,
        duration=duration,
        url=f"https://soundcloud.com/a/{raw_id}",
        hls_url=hls_url,
        stream_codec=stream_codec,
    )


# ------------------------------------------------------------ Bug #1: Telegram Cloud initial read failure MUST NOT overwrite cloud DB


@pytest.mark.asyncio
async def test_bug1_telegram_cloud_initial_read_failure_never_overwrites_pinned_db(
    tmp_path: Path,
) -> None:
    pinned_msg = SimpleNamespace(
        message_id=777,
        caption=f"Cloud DB {TELEGRAM_CLOUD_TAG}",
        document=SimpleNamespace(file_id="existing_fid", file_name=TELEGRAM_CLOUD_FILENAME),
    )

    fake_bot = SimpleNamespace(
        get_chat=AsyncMock(return_value=SimpleNamespace(id=1369376658, pinned_message=pinned_msg)),
        get_file=AsyncMock(side_effect=RuntimeError("Temporary Telegram timeout")),
        download_file=AsyncMock(),
        edit_message_media=AsyncMock(),
        send_document=AsyncMock(),
        pin_chat_message=AsyncMock(),
    )

    cloud = TelegramCloudClient(bot=fake_bot, chat_id=1369376658, sync_interval_sec=0.1)
    storage = Storage(
        tmp_path / "tg_fail.db",
        cloud_db=cloud,
        cloud_reconnect_base_sec=60.0,
    )
    await storage.init()
    try:
        # Must NOT be marked ready, must NOT retain _message_id, must NOT start flusher
        assert storage.is_cloud_connected is False
        assert cloud.is_initial_load_complete is False
        assert cloud._message_id is None
        assert cloud._flusher_task is None

        # Write local data and explicitly attempt flush -> MUST refuse to overwrite pinned message!
        await storage.touch_user(555, "newuser", "New")
        assert await cloud.flush_snapshot(force=True) is False
        fake_bot.edit_message_media.assert_not_awaited()
        fake_bot.send_document.assert_not_awaited()

        # Admin stats MUST also refuse to overwrite when initial load never completed
        stats = await cloud.get_admin_stats(int(time.time()))
        assert stats.cloud_connected is False
        fake_bot.edit_message_media.assert_not_awaited()
        fake_bot.send_document.assert_not_awaited()
    finally:
        await storage.close()
        fake_bot.edit_message_media.assert_not_awaited()
        fake_bot.send_document.assert_not_awaited()


@pytest.mark.asyncio
async def test_bug1_telegram_cloud_corrupt_or_empty_download_raises_instead_of_empty_snapshot(
    tmp_path: Path,
) -> None:
    pinned_msg = SimpleNamespace(
        message_id=778,
        caption=TELEGRAM_CLOUD_TAG,
        document=SimpleNamespace(file_id="fid_corrupt", file_name=TELEGRAM_CLOUD_FILENAME),
    )
    fake_bot = SimpleNamespace(
        get_chat=AsyncMock(return_value=SimpleNamespace(id=1369376658, pinned_message=pinned_msg)),
        get_file=AsyncMock(return_value=SimpleNamespace(file_path="path.gz")),
        download_file=AsyncMock(return_value=io.BytesIO(b"")),
    )
    cloud = TelegramCloudClient(bot=fake_bot, chat_id=1369376658)
    with pytest.raises(CloudDbError):
        await cloud.init()
    assert cloud.is_initial_load_complete is False
    assert cloud._message_id is None

    # Now test corrupt JSON bytes
    fake_bot.download_file = AsyncMock(return_value=io.BytesIO(gzip.compress(b"{not-json")))
    with pytest.raises(CloudDbError):
        await cloud.init()
    assert cloud.is_initial_load_complete is False
    assert cloud._message_id is None


# ------------------------------------------------------------ Bug #2: Durable sync, backoff retry, reconnect, and outbox persistence


@pytest.mark.asyncio
async def test_bug2_cloud_sync_retries_without_dropping_and_reconnects_after_outage(
    tmp_path: Path,
) -> None:
    cloud = _InMemoryCloudDb()
    init_calls = 0
    orig_init = cloud.init

    async def flaky_init() -> None:
        nonlocal init_calls
        init_calls += 1
        if init_calls <= 2:
            raise CloudDbError("Network down at startup")
        await orig_init()

    fav_calls = 0
    orig_set_fav = cloud.set_favorite

    async def flaky_fav(uid: int, tk: str, added: bool, now: int) -> None:
        nonlocal fav_calls
        fav_calls += 1
        if fav_calls <= 3:
            raise CloudDbError("Transient Turso 503")
        await orig_set_fav(uid, tk, added, now)

    cloud.init = flaky_init  # type: ignore[method-assign]
    cloud.set_favorite = flaky_fav  # type: ignore[method-assign]

    storage = Storage(
        tmp_path / "resilient.db",
        cloud_db=cloud,
        cloud_reconnect_base_sec=0.05,
        cloud_retry_base_sec=0.02,
    )
    await storage.init()
    try:
        # Initially offline
        assert storage.is_cloud_connected is False

        # Queue writes while offline -> MUST NOT be dropped!
        tr = _track("r1", "Resilient Track", "Band")
        await storage.save_tracks([tr])
        await storage.toggle_favorite(101, tr.key)
        await storage.set_kv("offline_key", "offline_val")

        # Wait for periodic reconnect + retry backoff to succeed!
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if storage.is_cloud_connected and (101, tr.key) in cloud.favorites:
                break
            await asyncio.sleep(0.05)

        assert storage.is_cloud_connected is True
        assert fav_calls >= 4
        assert (101, tr.key) in cloud.favorites
        assert cloud.kv["offline_key"][0] == "offline_val"
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_bug2_unsent_ops_persist_to_sqlite_outbox_across_restart(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "outbox.db"
    cloud = _InMemoryCloudDb()
    cloud.init = AsyncMock(side_effect=CloudDbError("Offline during run 1"))  # type: ignore[method-assign]

    s1 = Storage(
        db_file,
        cloud_db=cloud,
        cloud_reconnect_base_sec=60.0,
    )
    await s1.init()
    await s1.set_kv("persisted_k", "persisted_v")
    await s1.close()

    # Run 2: cloud is now online -> outbox automatically loads and replays!
    cloud2 = _InMemoryCloudDb()
    s2 = Storage(db_file, cloud_db=cloud2, cloud_reconnect_base_sec=0.05)
    await s2.init()
    try:
        assert await s2.flush_cloud_sync(timeout_sec=3.0) is True
        assert cloud2.kv["persisted_k"][0] == "persisted_v"
    finally:
        await s2.close()


# ------------------------------------------------------------ Bugs #3, #4, #7, #9: Referrals, all settings, FX cache, search history, group settings, downloads


@pytest.mark.asyncio
async def test_bugs3_4_7_9_full_state_and_settings_survive_cloud_hydration(
    tmp_path: Path,
) -> None:
    cloud = _InMemoryCloudDb()
    s1 = Storage(tmp_path / "inst1.db", cloud_db=cloud)
    await s1.init()
    try:
        tr = _track("full1", "Full State", "Artist")
        await s1.save_tracks([tr])
        await s1.touch_user(10, "alice", "Alice")
        await s1.register_user_attribution(
            11, referred_by=10, source="match", username="bob", first_name="Bob"
        )

        # Bug #9: quick_download toggles True -> False -> True and persists
        assert (await s1.get_user_settings(10)).quick_download is True
        assert await s1.toggle_quick_download(10) is False
        assert (await s1.get_user_settings(10)).quick_download is False

        # Bug #4: quality, hide_branding, auto_clean, show_track_actions all sync
        await s1.set_user_quality(10, 192)
        assert await s1.toggle_hide_branding(10) is True
        assert await s1.toggle_user_auto_clean(10) is False
        assert await s1.toggle_track_actions(10) is False

        # Bug #7: FX cache, search history, group settings, downloads
        await s1.save_cached_fx(tr.key, "slowed", "fid_fx_slowed", 123456)
        await s1.record_search_query(10, "Кино Кукушка")
        assert await s1.toggle_group_auto_links(-100999) is False
        await s1.record_download(10, tr.key, 320)

        assert await s1.flush_cloud_sync(timeout_sec=5.0) is True
    finally:
        await s1.close()

    # Fresh cold-start instance hydrates EVERYTHING
    s2 = Storage(tmp_path / "inst2.db", cloud_db=cloud)
    await s2.init()
    try:
        assert await s2.get_user_referrals_count(10) == 1
        sources, top_refs, total_refs = await s2.get_admin_growth_analytics(30)
        assert total_refs == 1
        assert any(src == "match" and cnt == 1 for src, cnt in sources)
        assert any(name == "Alice" and cnt == 1 for name, cnt in top_refs)

        cfg = await s2.get_user_settings(10)
        assert cfg.quality == 192
        assert cfg.quick_download is False
        assert cfg.hide_branding is True
        assert cfg.auto_clean is False
        assert cfg.show_track_actions is False

        assert await s2.get_cached_fx(tr.key, "slowed") == "fid_fx_slowed"
        assert await s2.get_recent_search_queries(10) == ["Кино Кукушка"]
        assert await s2.get_group_auto_links(-100999) is False
        assert [t.key for t in await s2.get_user_history(10)] == [tr.key]
    finally:
        await s2.close()


# ------------------------------------------------------------ Bug #5: Telegram Cloud flush retry & pin failure


@pytest.mark.asyncio
async def test_bug5_telegram_cloud_pin_failure_retries_without_spam_and_bg_retries_flush(
    tmp_path: Path,
) -> None:
    tg_state: dict[str, Any] = {"pinned": None, "sent_count": 0, "pin_attempts": 0, "edit_attempts": 0}

    async def fake_get_chat(chat_id: int) -> Any:
        return SimpleNamespace(id=chat_id, pinned_message=tg_state["pinned"])

    async def fake_send_document(chat_id: int, document: Any, caption: str = "", disable_notification: bool = False) -> Any:
        tg_state["sent_count"] += 1
        msg = SimpleNamespace(
            message_id=900 + tg_state["sent_count"],
            caption=caption,
            document=SimpleNamespace(file_id="fid_1", file_name=document.filename),
        )
        tg_state["last_msg"] = msg
        return msg

    async def fake_pin(chat_id: int, message_id: int, disable_notification: bool = False) -> None:
        tg_state["pin_attempts"] += 1
        if tg_state["pin_attempts"] == 1:
            raise RuntimeError("Transient pin error")
        tg_state["pinned"] = tg_state["last_msg"]

    async def fake_edit_media(chat_id: int, message_id: int, media: Any) -> None:
        tg_state["edit_attempts"] += 1
        if tg_state["edit_attempts"] == 1:
            raise TelegramBadRequest(
                method=EditMessageMedia(media=media),
                message="Bad Request: message is not modified",
            )

    fake_bot = SimpleNamespace(
        get_chat=AsyncMock(side_effect=fake_get_chat),
        send_document=AsyncMock(side_effect=fake_send_document),
        pin_chat_message=AsyncMock(side_effect=fake_pin),
        edit_message_media=AsyncMock(side_effect=fake_edit_media),
    )

    cloud = TelegramCloudClient(bot=fake_bot, chat_id=1369376658, sync_interval_sec=0.05)
    storage = Storage(tmp_path / "tg_pin.db", cloud_db=cloud)
    await storage.init()
    try:
        await storage.touch_user(1, "u1", "U1")
        # First flush: send_document succeeds, pin fails -> MUST return False, NOT update _last_hash!
        ok1 = await storage.flush_cloud_sync(timeout_sec=3.0)
        assert ok1 is False
        assert tg_state["sent_count"] == 1
        assert cloud._pin_pending is True
        assert cloud._last_hash == ""

        # Background flusher MUST automatically retry pinning WITHOUT a new write and WITHOUT sending a 2nd doc!
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and cloud._pin_pending:
            await asyncio.sleep(0.05)

        assert cloud._pin_pending is False
        assert tg_state["pin_attempts"] >= 2
        assert tg_state["sent_count"] == 1  # Zero spam!
        assert tg_state["pinned"] is not None
        assert cloud._last_hash != ""
    finally:
        await storage.close()


# ------------------------------------------------------------ Bug #6: Export & hydration preserve old favorites/playlists beyond limit


@pytest.mark.asyncio
async def test_bug6_snapshot_preserves_old_favorites_and_playlist_tracks_past_limit(
    tmp_path: Path,
) -> None:
    storage = Storage(tmp_path / "limit.db")
    await storage.init()
    try:
        old_fav = _track("old_fav", "Old Favorite", "Classic")
        old_pl = _track("old_pl", "Old Playlist Song", "Classic")
        recent_tracks = [_track(f"rec_{i}", f"Recent {i}", "Pop") for i in range(6)]

        await storage.save_tracks([old_fav, old_pl])
        # Backdate old_fav and old_pl so they are strictly older than recent tracks
        assert storage._conn is not None
        storage._conn.execute(
            "UPDATE tracks SET updated_at = 100 WHERE key IN (?, ?)",
            (old_fav.key, old_pl.key),
        )
        storage._conn.commit()

        await storage.toggle_favorite(42, old_fav.key)
        pl = await storage.create_playlist(42, "Oldies")
        await storage.toggle_playlist_track(pl.id, 42, old_pl.key)

        await storage.save_tracks(recent_tracks)
        for idx, tr in enumerate(recent_tracks):
            await storage.save_cached_audio(tr.key, 320, f"fid_{idx}", 5000, track=tr)

        # Export with tiny max_cached_tracks=2: old_fav & old_pl MUST STILL be exported!
        snap = await storage.export_cloud_snapshot(max_cached_tracks=2)
        exported_keys = {t["key"] for t in snap["tracks"]}
        assert old_fav.key in exported_keys
        assert old_pl.key in exported_keys
    finally:
        await storage.close()


# ------------------------------------------------------------ Bug #8: Hydration reconciles deletions and merges download_history


@pytest.mark.asyncio
async def test_bug8_hydration_removes_stale_local_items_and_merges_downloads(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "stale.db"
    t1 = _track("t1", "Keep", "A")
    t2 = _track("t2", "DeletedInCloud", "B")
    t3 = _track("t3", "CloudOnly", "C")

    # Seed local SQLite with stale favorite, stale playlist, and 1 local download
    s0 = Storage(db_file)
    await s0.init()
    await s0.save_tracks([t1, t2])
    await s0.toggle_favorite(1, t1.key)
    await s0.toggle_favorite(1, t2.key)
    stale_pl = await s0.create_playlist(1, "Deleted Playlist")
    await s0.toggle_playlist_track(stale_pl.id, 1, t2.key)
    await s0.record_download(1, t1.key, 320)
    await s0.close()

    # Cloud has ONLY t1 in favorites, NO playlists, and 2 historical downloads for t3
    cloud = _InMemoryCloudDb()
    await cloud.upsert_tracks([t1, t3], 1000)
    await cloud.set_favorite(1, t1.key, True, 1000)
    await cloud.record_download(1, t3.key, 320, 900)
    await cloud.record_download(1, t3.key, 320, 901)

    s1 = Storage(db_file, cloud_db=cloud)
    await s1.init()
    try:
        # Stale favorite t2 & stale playlist MUST be removed!
        assert [t.key for t in await s1.get_favorites(1)] == [t1.key]
        assert await s1.get_user_playlists(1) == []

        # Local download (t1) AND cloud downloads (t3 x2) MUST BOTH be present (merged)!
        stats = await s1.get_user_stats(1)
        assert stats.total_downloads == 3

        # Re-applying the same snapshot MUST be idempotent (no duplicate downloads!)
        snap = await cloud.load_hydration_snapshot()
        s1._apply_hydration_snapshot_sync(snap, reconcile_deletions=True)
        stats2 = await s1.get_user_stats(1)
        assert stats2.total_downloads == 3
    finally:
        await s1.close()


# ------------------------------------------------------------ Bug #10 & #14: HLS leftovers isolation & DRM fallback duration check


@pytest.mark.asyncio
async def test_bug10_hls_leftover_files_never_picked_by_ytdlp_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _make_settings(tmp_path / "hls_clean.db")
    fake_sc_api = MagicMock()
    fake_sc_api.resolve_stream_url = AsyncMock(return_value="https://cdn.test/pl.m3u8")

    class FakeResp:
        def __init__(self, data: bytes | str, status: int = 200) -> None:
            self._data = data
            self.status = status

        async def __aenter__(self) -> FakeResp:
            return self

        async def __aexit__(self, *_a: object) -> None:
            pass

        async def text(self, errors: str = "ignore") -> str:
            return self._data if isinstance(self._data, str) else self._data.decode()

        async def read(self) -> bytes:
            return self._data if isinstance(self._data, bytes) else self._data.encode()

    class FakeSession:
        def get(self, url: str, **_kw: Any) -> FakeResp:
            if url.endswith(".m3u8"):
                return FakeResp("#EXTM3U\n#EXTINF:2.0,\nhttps://cdn.test/seg.aac\n")
            return FakeResp(b"X" * 50_000)

    fake_http = MagicMock()
    fake_http.get_session.return_value = FakeSession()

    downloader = Downloader(
        settings=settings,
        soundcloud=MagicMock(),
        http_client=fake_http,
        sc_api=fake_sc_api,
    )
    # Simulate remux raising TimeoutError AFTER _hls_raw.bin was written
    downloader._remux_to_m4a = AsyncMock(side_effect=asyncio.TimeoutError())  # type: ignore[method-assign]

    observed_files_before_ydl: list[str] = []

    class FakeYDL:
        def __init__(self, opts: dict) -> None:
            self.opts = opts

        def __enter__(self) -> FakeYDL:
            return self

        def __exit__(self, *_a: object) -> None:
            pass

        def download(self, _urls: list[str]) -> None:
            out_dir = Path(self.opts["outtmpl"]).parent
            observed_files_before_ydl.extend(p.name for p in out_dir.iterdir())
            out = Path(self.opts["outtmpl"].replace(".%(ext)s", ".m4a"))
            out.write_bytes(b"ftypM4A " + b"\x00" * 4096)

    monkeypatch.setattr("src.downloader.yt_dlp.YoutubeDL", FakeYDL)
    monkeypatch.setattr("src.downloader.ensure_ffmpeg", lambda: str(tmp_path))

    tr = _track(
        "hls_fail_1",
        "Fallback Song",
        "Artist",
        hls_url="https://api-v2.soundcloud.com/media/hls/aac",
        stream_codec="aac_160",
    )
    res = await downloader.download(tr)
    try:
        assert observed_files_before_ydl == []
        assert res.file_path is not None
        assert res.file_path.suffix == ".m4a"
        assert res.file_path.name != "_hls_raw.bin"
        assert res.temp_dir is not None
        assert not (res.temp_dir / "_hls_tmp").exists()
    finally:
        if res.temp_dir:
            import shutil

            shutil.rmtree(res.temp_dir, ignore_errors=True)


@pytest.mark.asyncio
async def test_bug14_drm_fallback_enforces_max_duration_sec(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path / "drm_dur.db", max_duration_sec=300)
    downloader = Downloader(settings=settings, soundcloud=MagicMock())
    drm_track = _track("drm1", "Go+ Song", "Star", duration=200)
    too_long_alt = _track("alt_long", "Extended 1h Mix", "Star", duration=3600)

    downloader._download_single = AsyncMock(side_effect=TrackDrmProtectedError("DRM"))  # type: ignore[method-assign]

    async def fallback_finder(_t: Track) -> Track:
        return too_long_alt

    try:
        with pytest.raises(TrackTooLongError):
            await downloader.download(drm_track, fallback_finder=fallback_finder)
        # _download_single must have been called ONLY once (for drm_track), NEVER for too_long_alt!
        assert downloader._download_single.await_count == 1
    finally:
        await downloader.http_client.close()


# ------------------------------------------------------------ Bug #11: Subprocess killed on timeout & yt-dlp thread cancelled


@pytest.mark.asyncio
async def test_bug11_communicate_with_timeout_kills_child_process() -> None:
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import time; time.sleep(30)",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    with pytest.raises(asyncio.TimeoutError):
        await communicate_with_timeout(proc, timeout=0.15)
    assert proc.returncode is not None


@pytest.mark.asyncio
async def test_bug11_ytdlp_worker_cancelled_via_progress_hook_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _make_settings(tmp_path / "yt_to.db", download_timeout_sec=1)
    downloader = Downloader(settings=settings, soundcloud=MagicMock())
    cancelled_in_thread = False

    class SlowYDL:
        def __init__(self, opts: dict) -> None:
            self.hooks = opts.get("progress_hooks") or []

        def __enter__(self) -> SlowYDL:
            return self

        def __exit__(self, *_a: object) -> None:
            pass

        def download(self, _urls: list[str]) -> None:
            nonlocal cancelled_in_thread
            for i in range(50):
                time.sleep(0.08)
                try:
                    for h in self.hooks:
                        h({"status": "downloading", "downloaded_bytes": i, "total_bytes": 100})
                except Exception:
                    cancelled_in_thread = True
                    raise

    monkeypatch.setattr("src.downloader.yt_dlp.YoutubeDL", SlowYDL)
    monkeypatch.setattr("src.downloader.ensure_ffmpeg", lambda: str(tmp_path))

    tr = _track("slow1", "Slow", "Artist")
    try:
        with pytest.raises(DownloadError):
            await downloader.download(tr)
        assert cancelled_in_thread is True
    finally:
        await downloader.http_client.close()


# ------------------------------------------------------------ Bug #12: ErrorGuardMiddleware never replays handler & delivery respects full retry_after


@pytest.mark.asyncio
async def test_bug12_error_guard_middleware_does_not_replay_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mw = ErrorGuardMiddleware()
    sleep_mock = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep_mock)

    side_effects: list[str] = []

    async def mutating_handler(_ev: Any, _data: dict[str, Any]) -> None:
        side_effects.append("mutated_db")
        raise TelegramRetryAfter(
            method=SendMessage(chat_id=1, text="hi"),
            message="Flood control",
            retry_after=25,
        )

    event = SimpleNamespace()
    res = await mw(mutating_handler, event, {})
    assert res is None
    assert side_effects == ["mutated_db"]  # Executed strictly ONCE!
    sleep_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_bug12_deliver_track_respects_full_retry_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = Storage(tmp_path / "dl_ra.db")
    await storage.init()
    settings = _make_settings(tmp_path / "dl_ra.db")
    tr = _track("ra1", "Flood Track", "Artist")
    await storage.save_tracks([tr])
    await storage.save_cached_audio(tr.key, 320, "fid_ra1", 1000, track=tr)
    await storage.set_user_auto_clean(10, False, 320)

    sleeps: list[float] = []

    async def fake_sleep(sec: float, result: Any = None) -> Any:
        sleeps.append(sec)
        return result

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    calls = 0

    async def flaky_send(**_kw: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TelegramRetryAfter(
                method=SendAudio(chat_id=10, audio="fid_ra1"),
                message="Flood control",
                retry_after=25,
            )
        return SimpleNamespace(audio=SimpleNamespace(file_id="fid_ra1"))

    msg = SimpleNamespace(
        chat=SimpleNamespace(id=10, type="private"),
        answer_audio=AsyncMock(side_effect=flaky_send),
        answer=AsyncMock(),
    )
    try:
        ok = await deliver_track(
            message=msg,
            bot=SimpleNamespace(delete_message=AsyncMock()),
            user_id=10,
            track=tr,
            storage=storage,
            downloader=MagicMock(),
            settings=settings,
        )
        assert ok is True
        assert calls == 2
        assert any(s >= 25.0 for s in sleeps)
    finally:
        await storage.close()


# ------------------------------------------------------------ Bug #13: Broadcast runs in background, persists in KV, respects full retry_after


@pytest.mark.asyncio
async def test_bug13_broadcast_background_kv_persistence_and_full_retry_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = Storage(tmp_path / "bc.db")
    await storage.init()
    settings = _make_settings(tmp_path / "bc.db")
    await storage.touch_user(101, "u1", "U1")
    await storage.touch_user(102, "u2", "U2")

    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def track_sleep(sec: float, result: Any = None) -> Any:
        sleeps.append(sec)
        await real_sleep(0)
        return result

    try:
        pending = PendingInputStore()
        pending.set(DEFAULT_ADMIN_ID, "admin_broadcast")
        msg = SimpleNamespace(
            text="Важное объявление!",
            from_user=SimpleNamespace(id=DEFAULT_ADMIN_ID),
            answer=AsyncMock(),
        )
        await on_admin_broadcast_text(msg, storage, settings, pending)

        # Simulate process restart: clear in-memory dict! Text MUST load from SQLite KV.
        _PENDING_BROADCAST_TEXT.clear()

        attempts_101 = 0

        async def flaky_send_message(chat_id: int, text: str) -> None:
            nonlocal attempts_101
            if chat_id == 101 and attempts_101 == 0:
                attempts_101 += 1
                raise TelegramRetryAfter(
                    method=SendMessage(chat_id=chat_id, text=text),
                    message="Too Many Requests",
                    retry_after=25,
                )

        monkeypatch.setattr("src.handlers.admin.asyncio.sleep", track_sleep)

        bot_mock = SimpleNamespace(send_message=AsyncMock(side_effect=flaky_send_message))
        cb = SimpleNamespace(
            data="adm:bc_send",
            from_user=SimpleNamespace(id=DEFAULT_ADMIN_ID),
            bot=bot_mock,
            message=SimpleNamespace(edit_text=AsyncMock()),
            answer=AsyncMock(),
        )

        # Handler returns immediately (background task)
        await cb_admin_broadcast_execute(cb, storage, settings)
        await wait_active_broadcasts(timeout=5.0)

        # Both users received message (101 retried after full 25.5s, NOT capped at 10s!)
        assert bot_mock.send_message.await_count == 3
        assert any(s >= 25.0 for s in sleeps)
        status_raw = await storage.get_kv(f"admin_broadcast_status:{DEFAULT_ADMIN_ID}")
        assert status_raw is not None
        status = json.loads(status_raw)
        assert status["status"] == "done"
        assert status["sent_ok"] == 2
        assert status["failed"] == 0
    finally:
        await storage.close()


# ------------------------------------------------------------ Bug #15: Invalid YTDLP_COOKIES_B64 & temp cookie cleanup on startup failure


def test_bug15_invalid_cookies_b64_does_not_crash_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("COOKIES_FILE", raising=False)
    monkeypatch.setenv("YTDLP_COOKIES_B64", "!!!NOT_VALID_BASE64!!!")
    cfg = load_settings(require_token=False)
    assert cfg.cookies_file is None
    assert cfg.cookies_is_temp is False


@pytest.mark.asyncio
async def test_bug15_temp_cookies_cleaned_up_on_init_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11")
    monkeypatch.delenv("COOKIES_FILE", raising=False)
    monkeypatch.setenv("YTDLP_COOKIES_B64", base64.b64encode(b"# Netscape HTTP Cookie File\n").decode())
    monkeypatch.setenv("DB_PATH", str(tmp_path / "fail_boot.db"))

    captured_cookie_path: list[Path] = []
    orig_load = bot_module.load_settings

    def spy_load(*args: Any, **kwargs: Any) -> Settings:
        s = orig_load(*args, **kwargs)
        assert s.cookies_file is not None and s.cookies_is_temp is True
        captured_cookie_path.append(Path(s.cookies_file))
        return s

    monkeypatch.setattr(bot_module, "load_settings", spy_load)
    monkeypatch.setattr(
        bot_module.Storage,
        "init",
        AsyncMock(side_effect=RuntimeError("Boom during storage.init")),
    )

    with pytest.raises(RuntimeError, match="Boom during storage.init"):
        await bot_module.main()

    assert len(captured_cookie_path) == 1
    assert not captured_cookie_path[0].exists()


# ------------------------------------------------------------ Bug #16: Cloud delete_playlist checks owner before deleting tracks


@pytest.mark.asyncio
async def test_bug16_turso_delete_playlist_checks_owner_atomically() -> None:
    captured_sqls: list[str] = []

    async def handle_pipeline(request: web.Request) -> web.Response:
        body = await request.json()
        results = []
        for req in body.get("requests") or []:
            if req.get("type") == "close":
                results.append({"type": "ok", "response": {"type": "close"}})
                continue
            sql = str((req.get("stmt") or {}).get("sql") or "")
            captured_sqls.append(sql)
            results.append(
                {
                    "type": "ok",
                    "response": {"type": "execute", "result": {"cols": [], "rows": []}},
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
    client = TursoHttpClient(f"http://127.0.0.1:{port}", "tok", http_client)
    try:
        await client.delete_playlist("abc12345", user_id=999)
        assert captured_sqls[0].strip().upper() == "BEGIN"
        assert "EXISTS" in captured_sqls[1] and "user_id = ?" in captured_sqls[1]
        assert "DELETE FROM cloud_playlists" in captured_sqls[2]
        assert captured_sqls[-1].strip().upper() == "COMMIT"
    finally:
        await http_client.close()
        await runner.cleanup()

    # Also verify non-owner cannot delete tracks in _InMemoryCloudDb
    mem = _InMemoryCloudDb()
    await mem.upsert_playlist("code1", 10, "Mine", 1, 1)
    await mem.set_playlist_track("code1", "tk1", True, 0, 1)
    await mem.delete_playlist("code1", user_id=999)  # Wrong owner!
    assert "code1" in mem.playlists
    assert ("code1", "tk1") in mem.playlist_tracks


# ------------------------------------------------------------ Bug #17: share_code collision retry


@pytest.mark.asyncio
async def test_bug17_create_playlist_retries_on_share_code_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = Storage(tmp_path / "share_retry.db")
    await storage.init()
    codes = iter(["dupcode1", "dupcode1", "uniqcode"])
    monkeypatch.setattr(storage, "_generate_share_code", lambda: next(codes))

    try:
        p1 = await storage.create_playlist(1, "First")
        p2 = await storage.create_playlist(1, "Second")
        assert p1.share_code == "dupcode1"
        assert p2.share_code == "uniqcode"
    finally:
        await storage.close()


# ------------------------------------------------------------ Bug #18: SEO landing page users_count & /health caching


@pytest.mark.asyncio
async def test_bug18_seo_page_shows_users_without_zero_tracks_and_caches_health() -> None:
    html_only_users = render_seo_landing_html("mybot", tracks_count=0, users_count=42)
    assert "42" in html_only_users
    assert "пользователей" in html_only_users
    assert "треков в базе" not in html_only_users

    html_both = render_seo_landing_html("mybot", tracks_count=1500, users_count=42)
    assert "1 500" in html_both
    assert "42" in html_both

    calls = 0

    async def counting_metrics() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"db_ok": True, "tracks_count": 100, "users_count": 20}

    app = create_health_app(
        mode="webhook",
        metrics_provider=counting_metrics,
        bot_username="mybot",
        metrics_cache_ttl_sec=10.0,
    )
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    try:
        async with aiohttp.ClientSession() as session:
            for _ in range(3):
                async with session.get(f"http://127.0.0.1:{port}/health") as r:
                    assert r.status == 200
            async with session.get(
                f"http://127.0.0.1:{port}/", headers={"Accept": "text/html"}
            ) as r:
                assert r.status == 200
        # All 4 requests within TTL hit the cache -> metrics_provider called strictly ONCE!
        assert calls == 1
    finally:
        await runner.cleanup()


# ------------------------------------------------------------ Extra Integration Coverage: Turso migrations/analytics, Telegram Cloud recovery, >4096 queue


@pytest.mark.asyncio
async def test_bug1_telegram_cloud_recovers_after_initial_failure_without_wiping_cloud(
    tmp_path: Path,
) -> None:
    existing_snapshot = {
        "version": 2,
        "users": [
            {
                "user_id": 500,
                "username": "veteran",
                "first_name": "Veteran",
                "first_seen_at": 100,
                "last_seen_at": 200,
                "interactions_count": 5,
                "referred_by": None,
                "source": "web",
            }
        ],
        "kv": [{"key": "important", "value": "keep_me", "updated_at": 200}],
        "user_settings": [
            {
                "user_id": 500,
                "quality": 192,
                "auto_clean": 0,
                "quick_download": 0,
                "show_track_actions": 1,
                "hide_branding": 1,
                "updated_at": 200,
            }
        ],
        "audio_cache": [],
        "audio_fp_cache": [],
        "audio_fx_cache": [
            {
                "track_key": "tk_old",
                "fx_name": "8d",
                "file_id": "fid_8d",
                "file_size": 5000,
                "created_at": 200,
            }
        ],
        "favorites": [],
        "playlists": [],
        "playlist_tracks": [],
        "downloads": [],
        "search_history": [{"user_id": 500, "query": "Pink Floyd", "created_at": 200}],
        "group_settings": [{"chat_id": -100777, "auto_links": 0, "updated_at": 200}],
        "tracks": [],
    }
    gz_payload = gzip.compress(json.dumps(existing_snapshot).encode("utf-8"))
    pinned = SimpleNamespace(
        message_id=333,
        caption=TELEGRAM_CLOUD_TAG,
        document=SimpleNamespace(file_id="fid_existing", file_name=TELEGRAM_CLOUD_FILENAME),
    )

    state: dict[str, Any] = {"get_file_calls": 0, "edited_payload": None}

    async def fake_get_file(file_id: str) -> Any:
        state["get_file_calls"] += 1
        if state["get_file_calls"] == 1:
            raise RuntimeError("Initial read network timeout")
        return SimpleNamespace(file_path=file_id)

    async def fake_edit_media(chat_id: int, message_id: int, media: Any) -> None:
        assert message_id == 333
        state["edited_payload"] = json.loads(gzip.decompress(media.media.data).decode("utf-8"))

    fake_bot = SimpleNamespace(
        get_chat=AsyncMock(return_value=SimpleNamespace(id=1369376658, pinned_message=pinned)),
        get_file=AsyncMock(side_effect=fake_get_file),
        download_file=AsyncMock(return_value=io.BytesIO(gz_payload)),
        edit_message_media=AsyncMock(side_effect=fake_edit_media),
        send_document=AsyncMock(),
        pin_chat_message=AsyncMock(),
    )

    cloud = TelegramCloudClient(bot=fake_bot, chat_id=1369376658, sync_interval_sec=0.05)
    storage = Storage(
        tmp_path / "tg_recover.db",
        cloud_db=cloud,
        cloud_reconnect_base_sec=0.05,
    )
    await storage.init()
    try:
        # Initial read failed -> offline, no writes sent
        assert storage.is_cloud_connected is False
        await storage.touch_user(501, "offline_new", "OfflineNew")
        fake_bot.edit_message_media.assert_not_awaited()

        # Reconnect succeeds -> hydrates veteran user & settings WITHOUT losing offline_new!
        assert await storage.flush_cloud_sync(timeout_sec=5.0) is True
        assert storage.is_cloud_connected is True
        assert await storage.get_kv("important") == "keep_me"
        cfg500 = await storage.get_user_settings(500)
        assert cfg500.hide_branding is True and cfg500.quick_download is False and cfg500.quality == 192
        assert await storage.get_cached_fx("tk_old", "8d") == "fid_8d"
        assert await storage.get_group_auto_links(-100777) is False
        assert await storage.get_recent_search_queries(500) == ["Pink Floyd"]

        # Uploaded snapshot contains BOTH veteran (500) AND offline_new (501)!
        assert state["edited_payload"] is not None
        uploaded_uids = {u["user_id"] for u in state["edited_payload"]["users"]}
        assert {500, 501}.issubset(uploaded_uids)
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_bug2_queue_does_not_drop_past_4096_operations(tmp_path: Path) -> None:
    cloud = _InMemoryCloudDb()
    cloud.init = AsyncMock(side_effect=CloudDbError("Offline"))  # type: ignore[method-assign]
    storage = Storage(
        tmp_path / "big_queue.db",
        cloud_db=cloud,
        cloud_reconnect_base_sec=60.0,
    )
    await storage.init()
    try:
        for i in range(4200):
            storage._enqueue_cloud("set_kv", f"k{i}", str(i), 1000)
        assert storage.pending_sync_jobs == 4200
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_bugs3_4_7_turso_migrations_and_cloud_admin_analytics() -> None:
    executed_sqls: list[str] = []

    async def handle_pipeline(request: web.Request) -> web.Response:
        body = await request.json()
        results = []
        for req in body.get("requests") or []:
            if req.get("type") == "close":
                results.append({"type": "ok", "response": {"type": "close"}})
                continue
            sql = str((req.get("stmt") or {}).get("sql") or "")
            executed_sqls.append(sql)
            if "PRAGMA table_info(cloud_users)" in sql:
                # Simulate legacy DB missing referred_by & source
                results.append(
                    {
                        "type": "ok",
                        "response": {
                            "type": "execute",
                            "result": {
                                "cols": [{"name": "name"}],
                                "rows": [[{"type": "text", "value": "user_id"}]],
                            },
                        },
                    }
                )
            elif "PRAGMA table_info(cloud_user_settings)" in sql:
                # Simulate legacy DB missing quality, quick_download, hide_branding
                results.append(
                    {
                        "type": "ok",
                        "response": {
                            "type": "execute",
                            "result": {
                                "cols": [{"name": "name"}],
                                "rows": [[{"type": "text", "value": "user_id"}]],
                            },
                        },
                    }
                )
            elif "FROM cloud_search_history" in sql and "GROUP BY" in sql:
                results.append(
                    {
                        "type": "ok",
                        "response": {
                            "type": "execute",
                            "result": {
                                "cols": [{"name": "query"}, {"name": "cnt"}],
                                "rows": [[{"type": "text", "value": "Кино"}, {"type": "integer", "value": "7"}]],
                            },
                        },
                    }
                )
            elif "FROM cloud_users" in sql and "GROUP BY src" in sql:
                results.append(
                    {
                        "type": "ok",
                        "response": {
                            "type": "execute",
                            "result": {
                                "cols": [{"name": "src"}, {"name": "cnt"}],
                                "rows": [[{"type": "text", "value": "ref"}, {"type": "integer", "value": "4"}]],
                            },
                        },
                    }
                )
            elif "FROM cloud_users u" in sql:
                results.append(
                    {
                        "type": "ok",
                        "response": {
                            "type": "execute",
                            "result": {
                                "cols": [{"name": "referred_by"}, {"name": "name"}, {"name": "cnt"}],
                                "rows": [
                                    [
                                        {"type": "integer", "value": "10"},
                                        {"type": "text", "value": "Alice"},
                                        {"type": "integer", "value": "4"},
                                    ]
                                ],
                            },
                        },
                    }
                )
            elif "WHERE referred_by IS NOT NULL" in sql and "COUNT(*)" in sql:
                results.append(
                    {
                        "type": "ok",
                        "response": {
                            "type": "execute",
                            "result": {
                                "cols": [{"name": "c"}],
                                "rows": [[{"type": "integer", "value": "4"}]],
                            },
                        },
                    }
                )
            else:
                results.append(
                    {
                        "type": "ok",
                        "response": {"type": "execute", "result": {"cols": [], "rows": []}},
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
    client = TursoHttpClient(f"http://127.0.0.1:{port}", "tok", http_client)
    try:
        await client.init()
        joined = "\n".join(executed_sqls)
        assert "ALTER TABLE cloud_users ADD COLUMN referred_by INTEGER" in joined
        assert "ALTER TABLE cloud_users ADD COLUMN source TEXT" in joined
        assert "ALTER TABLE cloud_user_settings ADD COLUMN quality" in joined
        assert "ALTER TABLE cloud_user_settings ADD COLUMN quick_download" in joined
        assert "ALTER TABLE cloud_user_settings ADD COLUMN hide_branding" in joined
        assert "CREATE INDEX IF NOT EXISTS idx_cu_referred_by" in joined

        top_q = await client.get_admin_top_queries(cutoff=0, limit=5)
        assert top_q == [("Кино", 7)]

        srcs, refs, total = await client.get_admin_growth_analytics(cutoff=0)
        assert srcs == [("ref", 4)]
        assert refs == [("Alice", 4)]
        assert total == 4
    finally:
        await http_client.close()
        await runner.cleanup()


@pytest.mark.asyncio
async def test_startup_non_blocking_cloud_hydration_and_fast_health_check(
    tmp_path: Path,
) -> None:
    """Verify slow cloud init never blocks startup or /health beyond cloud_init_wait_sec."""
    cloud = _InMemoryCloudDb()
    gate = asyncio.Event()

    async def slow_init() -> None:
        await gate.wait()

    cloud.init = slow_init  # type: ignore[method-assign]

    storage = Storage(tmp_path / "fast_boot.db", cloud_db=cloud)
    t0 = time.monotonic()
    await storage.init(cloud_init_wait_sec=0.1)
    elapsed = time.monotonic() - t0
    try:
        assert elapsed < 1.5
        assert storage.is_cloud_connected is False

        # Health metrics respond immediately even while cloud connect is pending
        metrics = await storage.get_health_metrics()
        assert metrics["db_ok"] is True

        # Once cloud responds, background task finishes connecting seamlessly
        gate.set()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not storage.is_cloud_connected:
            await asyncio.sleep(0.02)
        assert storage.is_cloud_connected is True
    finally:
        gate.set()
        await storage.close()


@pytest.mark.asyncio
async def test_early_web_server_binds_before_runtime_and_handles_webhooks(
    tmp_path: Path,
) -> None:
    """Verify EarlyWebServer serves /health 200 immediately and buffers webhooks until attach."""
    import socket
    from aiogram import Bot, Dispatcher
    from src.web import EarlyWebServer

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    settings = Settings(
        bot_token="123456:TESTTOKEN",
        bot_mode="webhook",
        effective_mode="webhook",
        webhook_url=f"http://127.0.0.1:{port}",
        webhook_secret="secret-xyz",
        webhook_path="/webhook/testpath",
        host="127.0.0.1",
        port=port,
        default_quality=320,
        max_duration_sec=900,
        max_file_size_mb=48,
        search_limit=24,
        page_size=6,
        db_path=tmp_path / "early.db",
        proxy_url=None,
        cookies_file=None,
        keep_alive_enabled=False,
        keep_alive_interval_sec=600,
        keep_alive_url=None,
        enable_health_server=True,
    )

    server = EarlyWebServer(settings, webhook_ready_timeout_sec=3.0)
    await server.start()
    bot = Bot(token=settings.bot_token)
    dp = Dispatcher()
    try:
        async with aiohttp.ClientSession() as session:
            # 1. Before runtime attaches: /health is already 200 OK with starting=True
            async with session.get(f"http://127.0.0.1:{port}/health") as resp:
                assert resp.status == 200
                body = await resp.json()
                assert body["status"] == "ok"
                assert body["starting"] is True

            # 2. A webhook POST arriving right before attach waits and then gets checked
            async def _send_early_post() -> int:
                async with session.post(
                    f"http://127.0.0.1:{port}/webhook/testpath",
                    headers={"X-Telegram-Bot-Api-Secret-Token": "wrong-secret"},
                    json={"update_id": 1},
                ) as resp:
                    return resp.status

            post_task = asyncio.create_task(_send_early_post())
            await asyncio.sleep(0.05)

            async def _live_metrics() -> dict[str, Any]:
                return {"db_ok": True, "tracks_count": 42, "users_count": 7}

            await server.attach_webhook(
                bot,
                dp,
                metrics_provider=_live_metrics,
                bot_username="TestBot",
            )
            assert await post_task == 401

            # 3. After attach: /health immediately reflects live metrics without stale starting flag
            async with session.get(f"http://127.0.0.1:{port}/health") as resp:
                assert resp.status == 200
                body2 = await resp.json()
                assert body2["status"] == "ok"
                assert "starting" not in body2
                assert body2["tracks_count"] == 42
                assert body2["users_count"] == 7
    finally:
        await server.stop()
        await bot.session.close()

