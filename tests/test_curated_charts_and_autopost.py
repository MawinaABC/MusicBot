"""Tests for curated Spotify editorial charts, strict SoundCloud original verifier, autopost & admin controls."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.autopost import AutoChannelPublisher
from src.config import DEFAULT_ADMIN_ID, Settings, load_settings
from src.curated_charts import (
    DEFAULT_AUTOPOST_PLAYLISTS,
    PLAYLIST_NEW_MUSIC_FRIDAY,
    PLAYLIST_RAP_CAVIAR,
    PLAYLIST_TODAYS_TOP_HITS,
    CuratedChartsService,
    CuratedPlaylistSpec,
    CuratedSeedTrack,
    build_canonical_track,
    canonical_song_fingerprint,
    clean_song_title_for_search,
    extract_spotify_playlist_id,
    filter_quality_sc_tracks,
    is_strict_soundcloud_original,
    parse_spotify_embed_seeds,
)
from src.handlers.admin import (
    cb_admin_autopost_clear_skipped,
    cb_admin_autopost_panel,
    cb_admin_autopost_playlists,
    cb_admin_autopost_preview,
    cb_admin_autopost_publish_preview,
    cb_admin_autopost_remove_playlist,
    cb_admin_autopost_reset_playlists,
    cb_admin_autopost_skip,
    on_admin_autopost_playlist_input,
)
from src.keyboards import (
    build_admin_autopost_keyboard,
    build_admin_autopost_preview_keyboard,
    build_admin_keyboard,
    build_admin_playlists_keyboard,
)
from src.middlewares import PendingInputStore
from src.models import TARGET_QUALITY, Track, make_track_key
from src.music_service import MusicService
from src.providers.soundcloud import count_unwanted_modifiers
from src.storage import Storage

BANNED_USER_UI_RE = re.compile(
    r"soundcloud|shazam|ffmpeg|lrclib|\bdrm\b|kbps|\bogg\b|\bjson\b|musicbot\s*2\.0|кэш|inline-поиск|inline-режим",
    re.IGNORECASE,
)


def _make_settings(
    db_path: Path,
    *,
    autopost_channel_id: str | None = "@MawinaMusic",
    autopost_spotify_playlists: tuple[str, ...] = (),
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
        admin_ids=frozenset({DEFAULT_ADMIN_ID}),
        autopost_channel_id=autopost_channel_id,
        autopost_spotify_playlists=autopost_spotify_playlists,
    )


def _sc_entry(
    raw_id: str,
    *,
    title: str,
    artist: str,
    uploader: str | None = None,
    duration: int = 200,
    view_count: int = 50_000,
    like_count: int = 1_200,
    is_drm: bool = False,
    stream_url: str | None = "https://api-v2.soundcloud.com/media/prog",
    hls_url: str | None = "https://api-v2.soundcloud.com/media/hls",
    stream_codec: str = "aac_160",
) -> dict:
    return {
        "id": raw_id,
        "webpage_url": f"https://soundcloud.com/u/{raw_id}",
        "title": title,
        "artist": artist,
        "uploader": uploader if uploader is not None else artist,
        "duration": duration,
        "view_count": view_count,
        "like_count": like_count,
        "is_drm": is_drm,
        "stream_url": stream_url,
        "hls_url": hls_url,
        "stream_codec": stream_codec,
    }


def _fake_embed_html(name: str, items: list[dict]) -> str:
    payload = {"props": {"pageProps": {"state": {"data": {"entity": {"name": name, "trackList": items}}}}}}
    return f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script></html>'


# ------------------------------------------------------------ 1. Playlist ID & Embed Parsing


def test_spotify_playlist_id_extraction_and_embed_seed_parsing() -> None:
    assert (
        extract_spotify_playlist_id(
            "https://open.spotify.com/playlist/37i9dQZF1DX4JAvHpjipBk?si=abc123"
        )
        == "37i9dQZF1DX4JAvHpjipBk"
    )
    assert (
        extract_spotify_playlist_id("spotify:playlist:37i9dQZF1DXcBWIGoYBM5M")
        == "37i9dQZF1DXcBWIGoYBM5M"
    )
    assert extract_spotify_playlist_id("37i9dQZF1DX0XUsuxWHRQd") == "37i9dQZF1DX0XUsuxWHRQd"
    assert extract_spotify_playlist_id("https://open.spotify.com/track/0VjIjW4GlUZAMYd2vXMi3b") is None
    assert extract_spotify_playlist_id("not a url") is None

    embed_html = _fake_embed_html(
        "New Music Friday",
        [
            {
                "uri": "spotify:track:1",
                "title": "My Only Vice (feat. The Weeknd)",
                "subtitle": "Justice,\u00a0The Weeknd,\u00a0GTA VI",
                "duration": 299887,
            },
            {
                "uri": "spotify:track:2",
                "title": "K Like A Russian",
                "subtitle": "Juice WRLD",
                "duration": 253000,
            },
            # Duplicate canonical song should be deduplicated
            {
                "uri": "spotify:track:3",
                "title": "K Like A Russian (Explicit)",
                "subtitle": "Juice WRLD",
                "duration": 253000,
            },
        ],
    )
    title, seeds = parse_spotify_embed_seeds(embed_html, PLAYLIST_NEW_MUSIC_FRIDAY.playlist_id)
    assert title == "New Music Friday"
    assert len(seeds) == 2
    assert seeds[0].artist == "Justice"
    assert seeds[0].duration_sec == 300
    assert seeds[1].artist == "Juice WRLD"
    assert seeds[1].duration_sec == 253
    assert clean_song_title_for_search("My Only Vice (feat. The Weeknd)") == "My Only Vice"
    assert clean_song_title_for_search("Free - 10 Year Anniversary") == "Free"


def test_config_parses_autopost_spotify_playlists(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "AUTOPOST_SPOTIFY_PLAYLISTS",
        "https://open.spotify.com/playlist/37i9dQZF1DX4JAvHpjipBk, 37i9dQZF1DXcBWIGoYBM5M",
    )
    cfg = load_settings(require_token=False)
    assert len(cfg.autopost_spotify_playlists) == 2
    assert cfg.autopost_spotify_playlists[1] == "37i9dQZF1DXcBWIGoYBM5M"


# ------------------------------------------------------------ 2. Strict Original Verifier (Real Junk Cases!)


def test_strict_verifier_rejects_fakes_remixes_unicode_slowed_and_accepts_clean_originals() -> None:
    # Unicode NFKC catches fancy italic Slowed Reverb even in base SoundCloud scorer
    assert count_unwanted_modifiers("Karol G BbY WOW", "BBY WOW - Karol G - (𝘚𝘭𝘰𝘸𝘦𝘥 𝘙𝘦𝘷𝘦𝘳𝘣)") >= 1

    # 1. Instrumental with low plays -> REJECT
    s_justice = CuratedSeedTrack("Justice", "My Only Vice (feat. The Weeknd)", 300, "p1", "NMF", "")
    assert not is_strict_soundcloud_original(
        s_justice,
        _sc_entry("1", title="MY ONLY VICE inst (My Only Vice + Prologue)", artist="Javad", duration=300, view_count=13, like_count=0),
    )

    # 2. Wrong artist / cover / .m4a -> REJECT
    s_jade = CuratedSeedTrack("JADE", "Angel Of My Dreams 222", 213, "p1", "NMF", "")
    assert not is_strict_soundcloud_original(
        s_jade,
        _sc_entry("2", title="Angel Of My Dreams_JADE canta gu alvarez.m4a", artist="Gu777gust", duration=210, view_count=1500),
    )

    # 3. Unicode-italic Slowed Reverb -> REJECT
    s_karol = CuratedSeedTrack("KAROL G", "BbY WOW", 225, "p2", "TTH", "")
    assert not is_strict_soundcloud_original(
        s_karol,
        _sc_entry("3", title="BBY WOW - Karol G - (𝘚𝘭𝘰𝘸𝘦𝘥 𝘙𝘦𝘷𝘦𝘳𝘣)", artist="ReverbFan", duration=228, view_count=17_260),
    )

    # 4. Mashup with 'X' & extra title words -> REJECT
    s_ari = CuratedSeedTrack("Ariana Grande", "hate that i made you love me", 197, "p2", "TTH", "")
    assert not is_strict_soundcloud_original(
        s_ari,
        _sc_entry(
            "4",
            title="Hate That I Made You Love Me X One of The Girls (Ariana Grande x The Weeknd)",
            artist="Ariana Grande, The Weeknd",
            duration=195,
            view_count=762_649,
        ),
    )

    # 5. Glued MwonVersion / CHAINZMIX / DJ (Fast) -> REJECT
    s_ts = CuratedSeedTrack("Taylor Swift", "Patient Zero", 225, "p2", "TTH", "")
    assert not is_strict_soundcloud_original(
        s_ts,
        _sc_entry("5", title="Taylor Swift - Patient Zero ( MwonVersion )", artist="Mwon", duration=222, view_count=6206),
    )
    s_drake = CuratedSeedTrack("Drake", "Quebec", 130, "p3", "RapCaviar", "")
    assert not is_strict_soundcloud_original(
        s_drake,
        _sc_entry("6", title="Drake - QUEBEC (Fast)", artist="DJ Frisco954", duration=132, view_count=141_929),
    )

    # 6. DRM or duration mismatch > 8s -> REJECT
    s_olivia = CuratedSeedTrack("Olivia Rodrigo", "the cure", 297, "p2", "TTH", "")
    assert not is_strict_soundcloud_original(
        s_olivia,
        _sc_entry("7", title="Olivia Rodrigo - the cure", artist="Olivia Rodrigo", duration=297, is_drm=True),
    )
    assert not is_strict_soundcloud_original(
        s_olivia,
        _sc_entry("8", title="Olivia Rodrigo - the cure", artist="Olivia Rodrigo", duration=340),
    )

    # 7. Genuine clean originals -> ACCEPT + Canonicalize messy uploader metadata!
    s_juice = CuratedSeedTrack("Juice WRLD", "K Like A Russian", 253, "p1", "NMF", "")
    e_juice = _sc_entry(
        "100",
        title="K Like A Russian",
        artist="Juice WRLD",
        duration=253,
        view_count=1_581_852,
        like_count=30_533,
    )
    assert is_strict_soundcloud_original(s_juice, e_juice, fresh_release=True)
    canon_juice = build_canonical_track(s_juice, e_juice)
    assert canon_juice is not None
    assert canon_juice.artist == "Juice WRLD"
    assert canon_juice.title == "K Like A Russian"
    assert canon_juice.key == make_track_key("soundcloud", "100")

    # Messy SoundCloud uploader title gets replaced by clean Spotify metadata
    e_karol_clean = _sc_entry(
        "101",
        title="4 bby wow - karol g",
        artist="Alexander",
        duration=224,
        view_count=2698,
        like_count=32,
    )
    assert is_strict_soundcloud_original(s_karol, e_karol_clean)
    canon_karol = build_canonical_track(s_karol, e_karol_clean)
    assert canon_karol is not None
    assert canon_karol.artist == "KAROL G"
    assert canon_karol.title == "BbY WOW"


# ------------------------------------------------------------ 3. Curated Priority Cascade, Dedup & Artist Cooldown


@pytest.mark.asyncio
async def test_curated_autopost_nmf_priority_cascade_dedup_and_artist_cooldown(
    tmp_path: Path,
) -> None:
    storage = Storage(tmp_path / "curated_ap.db")
    await storage.init()
    settings = _make_settings(tmp_path / "curated_ap.db", autopost_channel_id="@MawinaMusic")

    nmf_html = _fake_embed_html(
        "New Music Friday",
        [
            {"title": "K Like A Russian", "subtitle": "Juice WRLD", "duration": 253000},
            {"title": "Blocked Track", "subtitle": "Major Star", "duration": 200000},
        ],
    )
    tth_html = _fake_embed_html(
        "Today's Top Hits",
        [
            {"title": "the cure", "subtitle": "Olivia Rodrigo", "duration": 297000},
            {"title": "stupid song", "subtitle": "Olivia Rodrigo", "duration": 209000},
            {"title": "Go Easy", "subtitle": "Dua Lipa", "duration": 191000},
        ],
    )

    sc_api = MagicMock()

    async def fake_sc_search(query: str, limit: int = 25) -> list[dict]:
        q = query.lower()
        if "juice wrld" in q:
            return [_sc_entry("sc_j1", title="Juice WRLD - K Like A Russian", artist="Juice WRLD", duration=253, view_count=500_000)]
        if "major star" in q:
            return [_sc_entry("sc_drm", title="Major Star - Blocked Track", artist="Major Star", duration=200, is_drm=True)]
        if "the cure" in q:
            return [_sc_entry("sc_o1", title="Olivia Rodrigo - the cure", artist="Olivia Rodrigo", duration=298, view_count=300_000)]
        if "stupid song" in q:
            return [_sc_entry("sc_o2", title="Olivia Rodrigo - stupid song", artist="Olivia Rodrigo", duration=210, view_count=150_000)]
        if "dua lipa" in q:
            return [_sc_entry("sc_d1", title="Dua Lipa - Go Easy", artist="Dua Lipa", duration=191, view_count=200_000)]
        return []

    sc_api.search_tracks = AsyncMock(side_effect=fake_sc_search)

    curated = CuratedChartsService(http_client=MagicMock(), sc_api=sc_api)

    async def fake_fetch_html(pid: str) -> str:
        if pid == PLAYLIST_NEW_MUSIC_FRIDAY.playlist_id:
            return nmf_html
        if pid == PLAYLIST_TODAYS_TOP_HITS.playlist_id:
            return tth_html
        return ""

    curated._fetch_embed_html = AsyncMock(side_effect=fake_fetch_html)  # type: ignore[method-assign]

    ms = SimpleNamespace(
        curated_charts=curated,
        get_charts=AsyncMock(return_value=[]),
        build_mood_mix=AsyncMock(side_effect=AssertionError("build_mood_mix must NOT be called")),
        find_non_drm_alternative=AsyncMock(return_value=None),
    )

    # Pre-cache Telegram file_ids so _publish_audio_post doesn't invoke real yt-dlp/HTTP
    for rid, art, ttl, dur in (
        ("sc_j1", "Juice WRLD", "K Like A Russian", 253),
        ("sc_o1", "Olivia Rodrigo", "the cure", 298),
        ("sc_o2", "Olivia Rodrigo", "stupid song", 210),
        ("sc_d1", "Dua Lipa", "Go Easy", 191),
    ):
        tr = Track(
            key=make_track_key("soundcloud", rid),
            raw_id=rid,
            provider="soundcloud",
            title=ttl,
            artist=art,
            duration=dur,
            url=f"https://soundcloud.com/u/{rid}",
        )
        await storage.save_tracks([tr])
        await storage.save_cached_audio(tr.key, TARGET_QUALITY, f"fid_{rid}", 4000, track=tr)

    bot_mock = SimpleNamespace(send_audio=AsyncMock(), send_message=AsyncMock())
    pub = AutoChannelPublisher(
        bot=bot_mock,
        storage=storage,
        music_service=ms,  # type: ignore[arg-type]
        downloader=MagicMock(),
        settings=settings,
        bot_username="MusicMawinaBot",
    )

    try:
        # 1. Morning slot -> MUST pick New Music Friday first (Juice WRLD)!
        assert await pub.publish_once("trending") is True
        first_kwargs = bot_mock.send_audio.await_args.kwargs
        assert first_kwargs["performer"] == "Juice WRLD"
        assert first_kwargs["title"] == "K Like A Russian"
        assert "New Music Friday" in first_kwargs["caption"]

        # 2. Evening slot -> MUST NOT call build_mood_mix; cascades to Today's Top Hits (Olivia Rodrigo)
        assert await pub.publish_once("evening") is True
        second_kwargs = bot_mock.send_audio.await_args.kwargs
        assert second_kwargs["performer"] == "Olivia Rodrigo"
        assert second_kwargs["title"] == "the cure"
        assert "Вечерний хит" in second_kwargs["caption"]

        # 3. Next morning slot -> NMF is exhausted, cascades to TTH; artist cooldown skips
        #    Olivia Rodrigo's second track ("stupid song") in favor of Dua Lipa!
        assert await pub.publish_once("trending") is True
        third_kwargs = bot_mock.send_audio.await_args.kwargs
        assert third_kwargs["performer"] == "Dua Lipa"
        assert third_kwargs["title"] == "Go Easy"
        assert "Today's Top Hits" in third_kwargs["caption"]
    finally:
        await storage.close()


# ------------------------------------------------------------ 4. In-Bot /charts Integration & Safe Fallback


@pytest.mark.asyncio
async def test_music_service_get_charts_uses_curated_spotify_and_falls_back_cleanly(
    tmp_path: Path,
) -> None:
    storage = Storage(tmp_path / "charts.db")
    await storage.init()
    ms = MusicService(storage=storage)

    verified_tr = Track(
        key=make_track_key("soundcloud", "sp_ok_1"),
        raw_id="sp_ok_1",
        provider="soundcloud",
        title="Burn This Shit Down",
        artist="Travis Scott",
        duration=260,
        url="https://soundcloud.com/u/sp_ok_1",
        play_count=206_578,
    )
    ms.curated_charts.get_chart_tracks = AsyncMock(return_value=[verified_tr])  # type: ignore[method-assign]
    ms.sc_api.get_charts = AsyncMock(return_value=[])  # type: ignore[method-assign]

    try:
        top_tracks = await ms.get_charts(kind="top", genre_slug="all", limit=10)
        assert [t.display_name for t in top_tracks] == ["Travis Scott — Burn This Shit Down"]
        ms.sc_api.get_charts.assert_not_awaited()

        # When curated charts fail/empty, safely falls back to quality-filtered SoundCloud charts
        ms.curated_charts.get_chart_tracks = AsyncMock(return_value=[])  # type: ignore[method-assign]
        ms.sc_api.get_charts = AsyncMock(  # type: ignore[method-assign]
            return_value=[
                _sc_entry("sc_rem", title="Song (Slowed + Reverb)", artist="Remixer", duration=180, view_count=500_000),
                _sc_entry("sc_good", title="Clean Hit", artist="Good Artist", duration=200, view_count=100_000),
            ]
        )
        fallback = await ms.get_charts(kind="trending", genre_slug="hiphop", limit=10)
        assert len(fallback) == 1
        assert fallback[0].title == "Clean Hit"
    finally:
        await storage.close()

    # Direct unit test of filter_quality_sc_tracks
    bad_tr = Track(key="a", raw_id="1", provider="soundcloud", title="Track (Slowed)", artist="DJ", duration=180, url="u")
    short_tr = Track(key="b", raw_id="2", provider="soundcloud", title="Clip", artist="A", duration=25, url="u")
    good_tr = Track(key="c", raw_id="3", provider="soundcloud", title="Real Song", artist="Star", duration=200, url="u", play_count=50_000)
    assert [t.key for t in filter_quality_sc_tracks([bad_tr, short_tr, good_tr])] == ["c"]


# ------------------------------------------------------------ 5. Admin Channel Control Center (Preview / Skip / Playlists)


@pytest.mark.asyncio
async def test_admin_autopost_preview_skip_publish_and_playlist_management(
    tmp_path: Path,
) -> None:
    storage = Storage(tmp_path / "adm_ap.db")
    await storage.init()
    settings = _make_settings(tmp_path / "adm_ap.db", autopost_channel_id="@MawinaMusic")

    tr1 = Track(
        key=make_track_key("soundcloud", "p1"),
        raw_id="p1",
        provider="soundcloud",
        title="Track One",
        artist="Artist A",
        duration=200,
        url="https://soundcloud.com/u/p1",
        play_count=120_000,
    )
    tr2 = Track(
        key=make_track_key("soundcloud", "p2"),
        raw_id="p2",
        provider="soundcloud",
        title="Track Two",
        artist="Artist B",
        duration=190,
        url="https://soundcloud.com/u/p2",
        play_count=90_000,
    )
    await storage.save_tracks([tr1, tr2])
    await storage.save_cached_audio(tr1.key, TARGET_QUALITY, "fid_p1", 3000, track=tr1)
    await storage.save_cached_audio(tr2.key, TARGET_QUALITY, "fid_p2", 3000, track=tr2)

    bot_mock = SimpleNamespace(send_audio=AsyncMock(), send_message=AsyncMock())
    curated = CuratedChartsService(http_client=MagicMock(), sc_api=MagicMock())
    curated.validate_spotify_playlist = AsyncMock(  # type: ignore[method-assign]
        return_value=(CuratedPlaylistSpec("37i9dQZF1DX4dyzvuaRJ0n", "mint", "🎹 Электроника · mint"), 75)
    )

    async def fake_pick(playlists, *, recent_keys, recent_fps, skipped_keys, **kwargs):
        for tr in (tr1, tr2):
            fp = canonical_song_fingerprint(tr.artist, tr.title)
            if tr.key not in recent_keys and tr.key not in skipped_keys and fp not in recent_fps and fp not in skipped_keys:
                return tr, playlists[0]
        return None

    curated.pick_autopost_candidate = AsyncMock(side_effect=fake_pick)  # type: ignore[method-assign]

    ms = SimpleNamespace(curated_charts=curated, get_charts=AsyncMock(return_value=[]))
    pub = AutoChannelPublisher(
        bot=bot_mock,
        storage=storage,
        music_service=ms,  # type: ignore[arg-type]
        downloader=MagicMock(),
        settings=settings,
        bot_username="MusicMawinaBot",
    )

    def _mk_cb(data: str) -> SimpleNamespace:
        return SimpleNamespace(
            data=data,
            from_user=SimpleNamespace(id=DEFAULT_ADMIN_ID),
            message=SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock()),
            answer=AsyncMock(),
        )

    try:
        # 1. Open autopost control panel
        cb_panel = _mk_cb("adm:ap")
        await cb_admin_autopost_panel(cb_panel, settings, autoposter=pub)
        panel_txt = cb_panel.message.edit_text.await_args.args[0]
        assert "@MawinaMusic" in panel_txt
        assert "New Music Friday" in panel_txt

        # 2. Preview next candidate -> shows tr1
        cb_prev = _mk_cb("adm:ap_prev")
        await cb_admin_autopost_preview(cb_prev, settings, autoposter=pub)
        prev_txt = cb_prev.message.edit_text.await_args.args[0]
        assert "Artist A — Track One" in prev_txt

        # 3. Skip tr1 -> immediately previews tr2
        cb_skip = _mk_cb("adm:ap_skip")
        await cb_admin_autopost_skip(cb_skip, settings, autoposter=pub)
        skip_txt = cb_skip.message.edit_text.await_args.args[0]
        assert "Artist B — Track Two" in skip_txt

        # 4. Publish previewed tr2 -> sends EXACTLY fid_p2 to @MawinaMusic!
        cb_pub = _mk_cb("adm:ap_pub")
        await cb_admin_autopost_publish_preview(cb_pub, settings, autoposter=pub)
        assert bot_mock.send_audio.await_args.kwargs["audio"] == "fid_p2"
        assert "Artist B — Track Two" in cb_pub.message.edit_text.await_args.args[0]

        # 5. Clear skipped list
        cb_clr = _mk_cb("adm:ap_clrskip")
        await cb_admin_autopost_clear_skipped(cb_clr, settings, autoposter=pub)
        assert "Сброшено пропусков" in cb_clr.answer.await_args.args[0]

        # 6. Playlist management: add custom Spotify playlist, inspect, remove, reset
        pending = PendingInputStore()
        pending.set(DEFAULT_ADMIN_ID, "admin_ap_playlist")
        status_msg = SimpleNamespace(edit_text=AsyncMock())
        add_msg = SimpleNamespace(
            text="https://open.spotify.com/playlist/37i9dQZF1DX4dyzvuaRJ0n",
            from_user=SimpleNamespace(id=DEFAULT_ADMIN_ID),
            answer=AsyncMock(return_value=status_msg),
        )
        await on_admin_autopost_playlist_input(add_msg, settings, pending, autoposter=pub)
        assert "mint" in status_msg.edit_text.await_args.args[0]
        active, is_custom = await pub.get_active_playlists()
        assert is_custom is True
        assert active[0].playlist_id == "37i9dQZF1DX4dyzvuaRJ0n"

        # Open playlists list
        cb_pls = _mk_cb("adm:ap_pls")
        await cb_admin_autopost_playlists(cb_pls, settings, autoposter=pub)
        assert "mint" in cb_pls.message.edit_text.await_args.args[0]

        # Remove index 0 ("mint")
        cb_rm = _mk_cb("adm:ap_rm:0")
        await cb_admin_autopost_remove_playlist(cb_rm, settings, autoposter=pub)
        active_after_rm, _ = await pub.get_active_playlists()
        assert all(p.playlist_id != "37i9dQZF1DX4dyzvuaRJ0n" for p in active_after_rm)

        # Reset back to default 4-playlist pack
        cb_rst = _mk_cb("adm:ap_rst")
        await cb_admin_autopost_reset_playlists(cb_rst, settings, autoposter=pub)
        active_default, is_custom_after = await pub.get_active_playlists()
        assert is_custom_after is False
        assert [p.playlist_id for p in active_default] == [
            p.playlist_id for p in DEFAULT_AUTOPOST_PLAYLISTS
        ]
    finally:
        await storage.close()

    # Verify all new admin keyboards respect <=64-byte callback_data and zero banned jargon
    for kb in (
        build_admin_keyboard(show_back=True, show_autopost_btn=True),
        build_admin_autopost_keyboard(skipped_count=3),
        build_admin_autopost_preview_keyboard(),
        build_admin_playlists_keyboard(list(DEFAULT_AUTOPOST_PLAYLISTS), is_custom=True),
        build_admin_playlists_keyboard([PLAYLIST_RAP_CAVIAR], is_custom=False),
    ):
        for row in kb.inline_keyboard:
            for btn in row:
                assert BANNED_USER_UI_RE.search(btn.text) is None, btn.text
                if btn.callback_data is not None:
                    assert len(btn.callback_data.encode("utf-8")) <= 64, btn.callback_data
