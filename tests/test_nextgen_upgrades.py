"""Comprehensive tests for MusicBot Next-Gen upgrades: links, tracklists, moods, wave 2.0, pro FX, video notes, library, group guard & admin."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import wave
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendAudio

from src.audio_fx import AudioFxProcessor
from src.config import DEFAULT_ADMIN_ID, Settings
from src.handlers.admin import (
    cb_admin_broadcast_execute,
    cb_admin_top,
    on_admin_broadcast_text,
    wait_active_broadcasts,
)
from src.handlers.delivery import deliver_batch
from src.handlers.discovery import _render_lyrics_page, cb_select_mood, cb_wave_mode
from src.handlers.inline import on_inline_query
from src.handlers.library import (
    _format_stats,
    cb_save_session_as_playlist,
    on_playlist_rename_input,
)
from src.handlers.search import on_text_search, run_search_and_reply
from src.keyboards import (
    build_admin_keyboard,
    build_fx_studio_keyboard,
    build_lyrics_keyboard,
    build_main_hub_keyboard,
    build_media_extract_keyboard,
    build_moods_keyboard,
    build_playlist_detail_keyboard,
    build_playlist_share_keyboard,
    build_search_keyboard,
)
from src.link_resolver import (
    LinkResolver,
    detect_music_platform,
    parse_spotify_embed_tracklist,
)
from src.lyrics import LyricsService, format_synced_lyrics
from src.middlewares import PendingInputStore
from src.models import TARGET_QUALITY, Playlist, Track, UserStats, make_track_key
from src.music_service import MusicService
from src.query_intel import (
    extract_tracklist_lines,
    suggest_alias_or_translit,
    transliterate_ru_to_latin,
)
from src.storage import Storage

BANNED_USER_UI_RE = re.compile(
    r"soundcloud|shazam|ffmpeg|lrclib|\bdrm\b|kbps|\bogg\b|\bjson\b|musicbot\s*2\.0|кэш|inline-поиск|inline-режим",
    re.IGNORECASE,
)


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
    )


def _track(
    raw_id: str,
    title: str = "Кукушка",
    artist: str = "Кино",
    duration: int = 210,
    genre: str | None = "Rock",
) -> Track:
    return Track(
        key=make_track_key("soundcloud", raw_id),
        raw_id=raw_id,
        provider="soundcloud",
        title=title,
        artist=artist,
        duration=duration,
        url=f"https://soundcloud.com/a/{raw_id}",
        genre=genre,
    )


def _make_stereo_wav(path: Path, seconds: int = 4) -> Path:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(44100)
        wf.writeframes(b"\x01\x00\xff\xff" * (44100 * seconds))
    return path


# ------------------------------------------------------------ 1. Query Intel: Tracklists & Phonetic Aliases


def test_tracklist_detection_and_phonetic_aliases() -> None:
    pasted = (
        "1. Кино - Кукушка\n"
        "2) The Weeknd - Blinding Lights\n"
        "- Билли Айлиш bad guy\n"
        "2) The Weeknd - Blinding Lights\n"  # duplicate stripped
    )
    lines = extract_tracklist_lines(pasted)
    assert lines == [
        "Кино - Кукушка",
        "The Weeknd - Blinding Lights",
        "Билли Айлиш bad guy",
    ]
    assert extract_tracklist_lines("Кино Кукушка") == []
    assert extract_tracklist_lines("https://open.spotify.com/track/abc\nsecond") == []

    assert suggest_alias_or_translit("билли айлиш bad guy") == "Billie Eilish bad guy"
    assert suggest_alias_or_translit("викенд") == "The Weeknd"
    assert suggest_alias_or_translit("эд ширан shape of you") == "Ed Sheeran shape of you"
    assert suggest_alias_or_translit("kino кукушка") is None or "Кино" in str(suggest_alias_or_translit("kino кукушка"))
    assert transliterate_ru_to_latin("нирвана") == "nirvana"


# ------------------------------------------------------------ 2. Universal Link Resolver (Spotify Playlist, Deezer, Shazam, TikTok)


def test_universal_platform_detection_and_spotify_embed_parser() -> None:
    assert detect_music_platform("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M") == "spotify"
    assert detect_music_platform("https://www.deezer.com/album/302127") == "deezer"
    assert detect_music_platform("https://www.shazam.com/song/12345/blinding-lights") == "shazam"
    assert detect_music_platform("https://vm.tiktok.com/ZM8xxxxxx/") == "tiktok"
    assert detect_music_platform("https://youtube.com/shorts/abc123") == "youtube"

    fake_next = {
        "props": {
            "pageProps": {
                "state": {
                    "data": {
                        "entity": {
                            "name": "Night Drive Hits",
                            "trackList": [
                                {"title": "Blinding Lights", "subtitle": "The Weeknd"},
                                {"title": "Nightcall", "subtitle": "Kavinsky, Guy-Manuel"},
                            ],
                        }
                    }
                }
            }
        }
    }
    embed_html = f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(fake_next)}</script></html>'
    title, queries = parse_spotify_embed_tracklist(embed_html)
    assert title == "Night Drive Hits"
    assert queries == ["The Weeknd Blinding Lights", "Kavinsky Nightcall"]


@pytest.mark.asyncio
async def test_deezer_album_and_canonical_spellcheck_resolver() -> None:
    resolver = LinkResolver(http_client=MagicMock())
    resolver._fetch_json = AsyncMock(  # type: ignore[method-assign]
        side_effect=[
            {
                "title": "Discovery",
                "tracks": {
                    "data": [
                        {"title": "One More Time", "artist": {"name": "Daft Punk"}},
                        {"title": "Aerodynamic", "artist": {"name": "Daft Punk"}},
                    ]
                },
            },
            {
                "data": [
                    {"title_short": "Blinding Lights", "artist": {"name": "The Weeknd"}}
                ]
            },
        ]
    )

    resolved = await resolver.resolve("https://www.deezer.com/album/302127")
    assert resolved is not None
    assert resolved.platform == "deezer"
    assert resolved.kind == "album"
    assert resolved.label == "Discovery"
    assert resolved.track_queries == ("Daft Punk One More Time", "Daft Punk Aerodynamic")

    corrected = await resolver.resolve_canonical_query("blinding lites")
    assert corrected == "The Weeknd Blinding Lights"


# ------------------------------------------------------------ 3. MusicService: Tracklists, Spell-Check, Moods & My Wave 2.0


@pytest.mark.asyncio
async def test_music_service_tracklist_moods_and_wave_discover(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "ms.db")
    await storage.init()
    ms = MusicService(storage=storage)

    t1 = _track("101", "Blinding Lights", "The Weeknd")
    t2 = _track("102", "Nightcall", "Kavinsky")
    t3 = _track("103", "Midnight City", "M83")

    async def fake_sc_search(query: str, limit: int = 24, filter_mode: str = "originals") -> list[Track]:
        q = query.lower()
        if "weeknd" in q or "blinding" in q:
            return [t1]
        if "kavinsky" in q or "nightcall" in q:
            return [t2]
        if "drive" in q or "phonk" in q or "house" in q:
            return [t2, t3]
        return []

    ms.soundcloud.search = AsyncMock(side_effect=fake_sc_search)  # type: ignore[method-assign]
    ms.link_resolver.resolve_canonical_query = AsyncMock(return_value="The Weeknd Blinding Lights")  # type: ignore[method-assign]

    try:
        # 1. Multi-line tracklist resolution
        tl_res = await ms.search_tracklist(["The Weeknd Blinding Lights", "Kavinsky Nightcall"])
        assert [t.key for t in tl_res.tracks] == [t1.key, t2.key]
        assert tl_res.allow_batch is True

        # 2. Spell-correction fallback when primary search misses
        spell_res = await ms.search_rich("blndng lts")
        assert len(spell_res.tracks) == 1
        assert spell_res.tracks[0].key == t1.key
        assert spell_res.corrected_from == "blndng lts"

        # 3. Moods radio mix
        mood_label, mood_tracks = await ms.build_mood_mix("drive", limit=10)
        assert "В машину" in mood_label
        assert len(mood_tracks) == 2

        # 4. My Wave 2.0 'discover' mode excludes known artists!
        await storage.save_tracks([t1, t2, t3])
        await storage.toggle_favorite(50, t1.key)
        t_same_artist = _track("104", "Starboy", "The Weeknd")
        ms.get_similar_tracks = AsyncMock(return_value=[t_same_artist, t3])  # type: ignore[method-assign]
        ms.get_charts = AsyncMock(return_value=[t2])  # type: ignore[method-assign]

        discover_wave = await ms.build_my_wave(50, limit=10, mode="discover")
        assert all(t.artist != "The Weeknd" for t in discover_wave)
        assert any(t.key == t3.key for t in discover_wave)
    finally:
        await storage.close()


# ------------------------------------------------------------ 4. Pro Audio FX Studio (Karaoke, Concert, Lo-Fi, Car, Circle Video Note & Extraction)


@pytest.mark.asyncio
async def test_pro_audio_fx_presets_video_note_and_extraction(tmp_path: Path) -> None:
    wav_path = _make_stereo_wav(tmp_path / "stereo_sample.wav", seconds=4)
    track = _track("fx_pro", "Midnight Drive", "Synth Artist", duration=4)
    fx = AudioFxProcessor(downloader=MagicMock())

    for preset in ("vocal_remove", "concert", "lofi", "car"):
        out_dir = tmp_path / f"out_{preset}"
        out_dir.mkdir()
        res = await fx.process_file(wav_path, out_dir, track, preset)
        assert res.file_path.exists()
        assert res.file_size > 1000
        assert res.is_voice is False
        assert res.is_video_note is False

    # Video note (360x360 round MP4 with generated fallback background)
    circle_dir = tmp_path / "out_circle"
    circle_dir.mkdir()
    circle_res = await fx.process_file(wav_path, circle_dir, track, "circle")
    assert circle_res.file_path.exists()
    assert circle_res.file_path.suffix == ".mp4"
    assert circle_res.is_video_note is True
    assert circle_res.file_size > 2000

    # Extract MP3 audio straight back out of that generated MP4 video!
    extracted = await fx.extract_audio_from_media(circle_res.file_path, title="My Clip")
    try:
        assert extracted.file_path.exists()
        assert extracted.file_path.suffix == ".mp3"
        assert extracted.file_size > 1000
        assert extracted.title == "My Clip"
    finally:
        shutil.rmtree(extracted.temp_dir, ignore_errors=True)


# ------------------------------------------------------------ 5. Lyrics Synced Formatting & Toggle


def test_format_synced_lyrics_clean_timestamps() -> None:
    raw_lrc = "[00:12.45] First line\n[01:05.00] Second line\n[01:10.99]   \n[02:30.12] Chorus"
    formatted = format_synced_lyrics(raw_lrc)
    assert formatted == "[00:12] First line\n[01:05] Second line\n[02:30] Chorus"


@pytest.mark.asyncio
async def test_lyrics_page_renders_synced_toggle() -> None:
    msg = SimpleNamespace(answer=AsyncMock(return_value=SimpleNamespace(message_id=9)))
    await _render_lyrics_page(
        msg,
        "tk1",
        "Кукушка",
        "Кино",
        "Песен еще ненаписанных...",
        synced_lyrics="[00:15.20] Песен еще ненаписанных...",
        synced_mode=True,
    )
    text = msg.answer.await_args.args[0]
    kb = msg.answer.await_args.kwargs["reply_markup"]
    assert "[00:15]" in text
    assert "Таймкоды" in text
    all_cbs = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert "lyr:p:tk1:0:0" in all_cbs


# ------------------------------------------------------------ 6. Power Playlists, Rich Stats, Group Guard & Batch RetryAfter


@pytest.mark.asyncio
async def test_playlist_save_session_rename_and_rich_stats(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "lib.db")
    await storage.init()
    settings = _make_settings(tmp_path / "lib.db")
    t1 = _track("p1", "Песня 1", "Артист А", duration=240, genre="Electronic")
    t2 = _track("p2", "Песня 2", "Артист Б", duration=180, genre="Electronic")
    await storage.save_tracks([t1, t2])
    sid = await storage.create_search_session(
        10, "Микс", "soundcloud", [t1.key, t2.key], allow_batch=True, source_label="🎭 Настроение: В машину"
    )

    try:
        # 1-tap save session as playlist
        cb = SimpleNamespace(
            data=f"pl:save:{sid}",
            from_user=SimpleNamespace(id=10),
            message=SimpleNamespace(chat=SimpleNamespace(id=10), answer=AsyncMock(return_value=SimpleNamespace(message_id=1))),
            answer=AsyncMock(),
        )
        await cb_save_session_as_playlist(cb, storage, settings)
        pls = await storage.get_user_playlists(10)
        assert len(pls) == 1
        assert pls[0].track_count == 2

        # Rename playlist via PendingInputStore
        pending = PendingInputStore()
        pending.set(10, "rename_playlist", payload=str(pls[0].id))
        ren_msg = SimpleNamespace(
            message_id=2,
            text="Ночная трасса",
            from_user=SimpleNamespace(id=10),
            chat=SimpleNamespace(id=10),
            answer=AsyncMock(return_value=SimpleNamespace(message_id=3)),
        )
        await on_playlist_rename_input(ren_msg, storage, settings, pending)
        updated = await storage.get_playlist_by_id(pls[0].id)
        assert updated is not None and updated.name == "Ночная трасса"

        # Rich stats (total duration, top tracks, genre, badge)
        await storage.record_download(10, t1.key, 320)
        await storage.record_download(10, t1.key, 320)
        await storage.record_download(10, t2.key, 320)
        stats = await storage.get_user_stats(10)
        assert stats.total_duration_sec == 660
        assert stats.top_genre == "Electronic"
        assert stats.top_tracks[0][1] == 2
        formatted_stats = _format_stats(stats)
        assert "11 мин" in formatted_stats
        assert "Electronic" in formatted_stats
        assert BANNED_USER_UI_RE.search(formatted_stats) is None
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_group_chat_guard_ignores_random_messages_but_answers_mentions_and_links(
    tmp_path: Path,
) -> None:
    storage = Storage(tmp_path / "grp.db")
    await storage.init()
    settings = _make_settings(tmp_path / "grp.db")
    ms = MagicMock()
    ms.get_cached_search_if_ready.return_value = None
    ms.search_rich = AsyncMock(return_value=SimpleNamespace(tracks=[], effective_query="", provider="soundcloud", corrected_from=None, filter_mode="originals", source_label=None, allow_batch=False))

    try:
        # Random casual text in a group -> MUST be ignored!
        casual = SimpleNamespace(
            message_id=1,
            text="привет ребята как дела",
            chat=SimpleNamespace(id=-1001, type="supergroup"),
            from_user=SimpleNamespace(id=77),
            reply_to_message=None,
            bot=SimpleNamespace(send_chat_action=AsyncMock()),
            answer=AsyncMock(),
        )
        await on_text_search(casual, ms, storage, settings, bot_username="mybot")
        casual.answer.assert_not_awaited()
        ms.search_rich.assert_not_awaited()

        # Mention @mybot in group -> MUST trigger search (stripping mention)!
        mention_msg = SimpleNamespace(
            message_id=2,
            text="@mybot Кино Кукушка",
            chat=SimpleNamespace(id=-1001, type="supergroup"),
            from_user=SimpleNamespace(id=77),
            reply_to_message=None,
            bot=SimpleNamespace(send_chat_action=AsyncMock()),
            answer=AsyncMock(return_value=SimpleNamespace(message_id=3, edit_text=AsyncMock())),
        )
        await on_text_search(mention_msg, ms, storage, settings, bot_username="mybot")
        ms.search_rich.assert_awaited_once()
        assert ms.search_rich.await_args.args[0] == "Кино Кукушка"
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_deliver_batch_retries_on_flood_wait_instead_of_dropping_track(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = Storage(tmp_path / "retry.db")
    await storage.init()
    settings = _make_settings(tmp_path / "retry.db")
    tr = _track("r1", "Retry Song", "Artist")
    await storage.save_tracks([tr])
    await storage.save_cached_audio(tr.key, 320, "fid_r1", 1000, track=tr)
    await storage.set_user_auto_clean(42, False, 320)

    calls = 0

    async def flaky_answer_audio(**_kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TelegramRetryAfter(
                method=SendAudio(chat_id=1, audio="fid_r1"),
                message="Flood control",
                retry_after=0,
            )
        return SimpleNamespace(audio=SimpleNamespace(file_id="fid_r1"))

    prog = SimpleNamespace(message_id=10, edit_text=AsyncMock())
    msg = SimpleNamespace(
        chat=SimpleNamespace(id=42),
        answer=AsyncMock(return_value=prog),
        answer_audio=AsyncMock(side_effect=flaky_answer_audio),
    )
    bot = SimpleNamespace(delete_message=AsyncMock())
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    try:
        await deliver_batch(
            message=msg,
            bot=bot,
            user_id=42,
            tracks=[tr],
            title="Test Batch",
            storage=storage,
            downloader=MagicMock(),
            settings=settings,
        )
        assert calls == 2
        final_call = prog.edit_text.await_args_list[-1].args[0]
        assert "1/1" in final_call
    finally:
        await storage.close()


# ------------------------------------------------------------ 7. Inline @bot pl & Admin Top + Broadcast


@pytest.mark.asyncio
async def test_inline_playlist_shortcut_and_admin_top_broadcast(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "adm2.db")
    await storage.init()
    settings = _make_settings(tmp_path / "adm2.db")
    tr = _track("il1", "Playlist Song", "Band")
    await storage.save_tracks([tr])
    await storage.save_cached_audio(tr.key, 320, "fid_pl_1", 2000, track=tr)
    await storage.touch_user(101, "u1", "User1")
    await storage.touch_user(DEFAULT_ADMIN_ID, "boss", "Boss")
    await storage.record_download(101, tr.key, 320)
    await storage.record_search_query(101, "Playlist Song")
    await storage.create_playlist_with_tracks(101, "My Mix", [tr.key])

    try:
        # Inline '@bot pl' returns cached playlist track
        iq = SimpleNamespace(
            query="pl",
            from_user=SimpleNamespace(id=101),
            bot=SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="bot"))),
            answer=AsyncMock(),
        )
        await on_inline_query(iq, MagicMock(), storage, settings, bot_username="bot")
        res = iq.answer.await_args.kwargs["results"]
        assert len(res) == 1
        assert res[0].audio_file_id == "fid_pl_1"

        # Admin top analytics
        cb_top = SimpleNamespace(
            data="adm:top",
            from_user=SimpleNamespace(id=DEFAULT_ADMIN_ID),
            message=SimpleNamespace(edit_text=AsyncMock()),
            answer=AsyncMock(),
        )
        await cb_admin_top(cb_top, storage, settings)
        top_txt = cb_top.message.edit_text.await_args.args[0]
        assert "Playlist Song" in top_txt

        # Admin broadcast preview -> confirm -> sends to all users
        pending = PendingInputStore()
        pending.set(DEFAULT_ADMIN_ID, "admin_broadcast")
        bc_msg = SimpleNamespace(
            text="Привет! Вышло обновление бота!",
            from_user=SimpleNamespace(id=DEFAULT_ADMIN_ID),
            answer=AsyncMock(),
        )
        await on_admin_broadcast_text(bc_msg, storage, settings, pending)
        assert "Предпросмотр" in bc_msg.answer.await_args.args[0]

        bot_mock = SimpleNamespace(send_message=AsyncMock())
        cb_send = SimpleNamespace(
            data="adm:bc_send",
            from_user=SimpleNamespace(id=DEFAULT_ADMIN_ID),
            bot=bot_mock,
            message=SimpleNamespace(edit_text=AsyncMock()),
            answer=AsyncMock(),
        )
        await cb_admin_broadcast_execute(cb_send, storage, settings)
        await wait_active_broadcasts(timeout=5.0)
        assert bot_mock.send_message.await_count == 2
    finally:
        await storage.close()


# ------------------------------------------------------------ 8. All New Keyboards: <=64 bytes & Zero Geeky Jargon


def test_all_nextgen_keyboards_clean_and_under_64_bytes() -> None:
    tr = _track("k1", "Песня", "Исполнитель")
    pl = Playlist(id=777, share_code="abcd1234", user_id=1, name="В дорогу", track_count=5)

    kbs = [
        build_main_hub_keyboard(is_admin=False),
        build_main_hub_keyboard(is_admin=True),
        build_moods_keyboard(),
        build_search_keyboard("sid1", [tr, tr], 0, 6, allow_batch=True, wave_mode="discover"),
        build_search_keyboard("sid2", [tr, tr], 0, 6, allow_batch=True, mood_slug="drive"),
        build_fx_studio_keyboard(tr.key),
        build_playlist_detail_keyboard(pl, [tr], 0, is_owner=True),
        build_playlist_share_keyboard("https://t.me/mybot?start=pl_abcd1234", pl.name),
        build_lyrics_keyboard(tr.key, 0, 2, has_synced=True, synced_mode=False),
        build_lyrics_keyboard(tr.key, 0, 2, has_synced=True, synced_mode=True),
        build_media_extract_keyboard("a1b2c3d4"),
        build_admin_keyboard(show_back=True),
    ]
    for kb in kbs:
        for row in kb.inline_keyboard:
            for btn in row:
                if btn.callback_data is not None:
                    assert len(btn.callback_data.encode("utf-8")) <= 64, btn.callback_data
                    assert not btn.callback_data.startswith("sw:")
                # Check zero geeky terms on consumer keyboards
                if kb is not kbs[-1]:
                    assert BANNED_USER_UI_RE.search(btn.text) is None, btn.text
                    assert "⚡" not in btn.text or "Ускорить" in btn.text
