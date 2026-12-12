"""Comprehensive tests for the 6 Autonomous Viral Growth Engines."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from aiogram.enums import ChatMemberStatus
from aiohttp import web

from src.autopost import AutoChannelPublisher
from src.config import (
    DEFAULT_ADMIN_ID,
    DEFAULT_AUTOPOST_CHANNEL,
    DEFAULT_BOT_USERNAME,
    Settings,
    load_settings,
)
from src.handlers.admin import cb_admin_growth
from src.handlers.delivery import _format_audio_caption, deliver_track
from src.handlers.groups import cmd_group_auto_links, on_bot_added_to_group
from src.handlers.growth import (
    build_referral_keyboard,
    cb_share_stats_card,
    cb_share_track,
    compute_taste_compatibility,
    format_referral_text,
    on_match_onboard_input,
    run_taste_match_entry,
)
from src.handlers.search import on_text_search
from src.handlers.start import cb_toggle_extra_settings, cmd_start, parse_start_payload
from src.keyboards import (
    build_admin_keyboard,
    build_audio_action_keyboard,
    build_main_hub_keyboard,
    build_settings_keyboard,
)
from src.middlewares import PendingInputStore
from src.models import TARGET_QUALITY, Track, make_track_key
from src.storage import Storage
from src.web import create_health_app

BANNED_USER_UI_RE = re.compile(
    r"soundcloud|shazam|ffmpeg|lrclib|\bdrm\b|kbps|\bogg\b|\bjson\b|musicbot\s*2\.0|кэш|inline-поиск|inline-режим",
    re.IGNORECASE,
)


def _make_settings(
    db_path: Path,
    *,
    audio_caption_branding: bool = True,
    autopost_channel_id: str | None = None,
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
        audio_caption_branding=audio_caption_branding,
        autopost_channel_id=autopost_channel_id,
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


# ------------------------------------------------------------ 1. Deep-Link Payload Parser & Referral Attribution


def test_parse_start_payload_all_viral_sources() -> None:
    assert parse_start_payload("") == ("home", "", None, "direct")
    assert parse_start_payload("ref_555") == ("ref", "555", 555, "ref")
    assert parse_start_payload("match_777") == ("match", "777", 777, "match")
    assert parse_start_payload("dl_abcdef123456_r888") == ("dl", "abcdef123456", 888, "track")
    assert parse_start_payload("dl_abcdef123456") == ("dl", "abcdef123456", None, "track")
    assert parse_start_payload("pl_a1b2c3d4_r999") == ("pl", "a1b2c3d4", 999, "playlist")
    assert parse_start_payload("ch_post") == ("home", "ch_post", None, "channel")
    assert parse_start_payload("web") == ("home", "web", None, "web")
    assert parse_start_payload("grp") == ("home", "grp", None, "group")
    assert parse_start_payload("inl") == ("home", "inl", None, "inline")


def test_default_brand_channel_and_bot_username(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AUTOPOST_CHANNEL_ID", raising=False)
    cfg = load_settings(require_token=False)
    assert DEFAULT_BOT_USERNAME == "MusicMawinaBot"
    assert DEFAULT_AUTOPOST_CHANNEL == "@MawinaMusic"
    assert cfg.autopost_channel_id == "@MawinaMusic"

    monkeypatch.setenv("AUTOPOST_CHANNEL_ID", "off")
    cfg_off = load_settings(require_token=False)
    assert cfg_off.autopost_channel_id is None


@pytest.mark.asyncio
async def test_referral_attribution_self_ref_guard_and_vip_branding_unlock(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "ref.db")
    await storage.init()
    settings = _make_settings(tmp_path / "ref.db")
    try:
        # Self-referral MUST NOT be credited
        credited_self, _ = await storage.register_user_attribution(100, referred_by=100, source="ref")
        assert credited_self is False
        assert await storage.get_user_referrals_count(100) == 0

        # Credit 5 distinct new friends to unlock VIP branding toggle
        for friend_id in range(201, 206):
            ok, total = await storage.register_user_attribution(
                friend_id, referred_by=100, source="match" if friend_id == 201 else "ref"
            )
            assert ok is True
            assert total == friend_id - 200

        # Duplicate click from existing friend MUST NOT double-count
        dup_ok, _ = await storage.register_user_attribution(201, referred_by=100, source="ref")
        assert dup_ok is False
        assert await storage.get_user_referrals_count(100) == 5

        # User with <5 referrals cannot hide branding
        cb_locked = SimpleNamespace(
            data="set:br",
            from_user=SimpleNamespace(id=201),
            message=SimpleNamespace(edit_text=AsyncMock()),
            answer=AsyncMock(),
        )
        await cb_toggle_extra_settings(cb_locked, storage, settings)
        assert "5 друзей" in cb_locked.answer.await_args.args[0]

        # VIP user with 5 referrals CAN toggle hide_branding
        cb_vip = SimpleNamespace(
            data="set:br",
            from_user=SimpleNamespace(id=100),
            message=SimpleNamespace(edit_text=AsyncMock()),
            answer=AsyncMock(),
        )
        await cb_toggle_extra_settings(cb_vip, storage, settings)
        cfg = await storage.get_user_settings(100)
        assert cfg.hide_branding is True
    finally:
        await storage.close()


# ------------------------------------------------------------ 2. Viral Audio Attribution & Share Cards


@pytest.mark.asyncio
async def test_audio_caption_branding_and_vip_hide_toggle(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "brand.db")
    await storage.init()
    settings = _make_settings(tmp_path / "brand.db", audio_caption_branding=True)
    tr = _track("b1", "Группа крови", "Кино")
    await storage.save_tracks([tr])
    await storage.save_cached_audio(tr.key, 320, "fid_b1", 3000, track=tr)

    assert _format_audio_caption(tr, bot_username="supermusic_bot", show_branding=True) == "🎧 @supermusic_bot"
    assert _format_audio_caption(tr, bot_username="supermusic_bot", show_branding=False) is None

    msg = SimpleNamespace(
        message_id=1,
        chat=SimpleNamespace(id=50, type="private"),
        answer_audio=AsyncMock(),
        answer=AsyncMock(),
    )
    bot = SimpleNamespace(delete_message=AsyncMock())
    try:
        # Regular user gets sleek "🎧 @supermusic_bot" caption
        ok = await deliver_track(
            message=msg,
            bot=bot,
            user_id=50,
            track=tr,
            storage=storage,
            downloader=MagicMock(),
            settings=settings,
            bot_username="supermusic_bot",
        )
        assert ok is True
        assert msg.answer_audio.await_args.kwargs["caption"] == "🎧 @supermusic_bot"

        # User who toggled hide_branding gets clean caption=None
        await storage.toggle_hide_branding(50)
        msg.answer_audio.reset_mock()
        await deliver_track(
            message=msg,
            bot=bot,
            user_id=50,
            track=tr,
            storage=storage,
            downloader=MagicMock(),
            settings=settings,
            bot_username="supermusic_bot",
        )
        assert msg.answer_audio.await_args.kwargs["caption"] is None

        # Share track & share stats cards generate clean t.me/share/url buttons
        cb_shr = SimpleNamespace(
            data=f"shr:t:{tr.key}",
            from_user=SimpleNamespace(id=50),
            message=SimpleNamespace(chat=SimpleNamespace(id=50), answer=AsyncMock(return_value=SimpleNamespace(message_id=2))),
            bot=SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="supermusic_bot"))),
            answer=AsyncMock(),
        )
        await cb_share_track(cb_shr, storage, bot_username="supermusic_bot")
        shr_url = cb_shr.message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].url
        assert f"dl_{tr.key}_r50" in shr_url

        cb_st = SimpleNamespace(
            data="stats:share",
            from_user=SimpleNamespace(id=50),
            message=SimpleNamespace(chat=SimpleNamespace(id=50), answer=AsyncMock(return_value=SimpleNamespace(message_id=3))),
            bot=SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="supermusic_bot"))),
            answer=AsyncMock(),
        )
        await cb_share_stats_card(cb_st, storage, bot_username="supermusic_bot")
        st_url = cb_st.message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].url
        assert "match_50" in st_url
    finally:
        await storage.close()


# ------------------------------------------------------------ 3. Taste Match (Blend) & New-Friend Onboarding


@pytest.mark.asyncio
async def test_taste_match_blend_and_new_friend_onboarding(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "match.db")
    await storage.init()
    settings = _make_settings(tmp_path / "match.db")
    t1 = _track("m1", "Кукушка", "Кино", genre="Rock")
    t2 = _track("m2", "Blinding Lights", "The Weeknd", genre="Pop")
    await storage.save_tracks([t1, t2])
    await storage.touch_user(10, "alice", "Алиса")
    await storage.toggle_favorite(10, t1.key)

    score, verdict, shared, blend = compute_taste_compatibility(
        10, 20, {"Кино": 3}, {"Rock": 3}, [t1], {"Кино": 2, "The Weeknd": 1}, {"Rock": 2}, [t1, t2]
    )
    assert 60 <= score <= 99
    assert "Кино" in shared
    assert [t.key for t in blend] == [t1.key, t2.key]

    try:
        # New friend (20) arrives via /start match_10 with no history -> enters 1-step onboarding!
        pending = PendingInputStore()
        msg_start = SimpleNamespace(
            message_id=1,
            chat=SimpleNamespace(id=20),
            from_user=SimpleNamespace(id=20, username="bob", first_name="Боб"),
            bot=SimpleNamespace(send_message=AsyncMock()),
            answer=AsyncMock(return_value=SimpleNamespace(message_id=2)),
        )
        await cmd_start(
            msg_start,
            SimpleNamespace(args="match_10"),
            storage,
            settings,
            bot_username="mybot",
            pending_inputs=pending,
        )
        assert pending.peek(20) is not None
        assert pending.peek(20).kind == "match_onboard"  # type: ignore[union-attr]
        assert await storage.get_user_referrals_count(10) == 1

        # Friend replies with their favorite artist -> gets % compatibility + Blend Mix!
        ms = MagicMock()
        ms.search_rich = AsyncMock(return_value=SimpleNamespace(tracks=[t2]))
        msg_fav = SimpleNamespace(
            message_id=3,
            text="The Weeknd",
            chat=SimpleNamespace(id=20),
            from_user=SimpleNamespace(id=20),
            bot=SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="mybot"))),
            answer=AsyncMock(return_value=SimpleNamespace(message_id=4)),
        )
        await on_match_onboard_input(msg_fav, ms, storage, settings, pending, bot_username="mybot")
        match_text = msg_fav.answer.await_args.args[0]
        assert "Совместимость вкусов с Алиса" in match_text
        assert "Общий микс с Алиса" in match_text
    finally:
        await storage.close()


# ------------------------------------------------------------ 4. Group DJ (Welcome, Auto-Link MP3, /groupauto)


@pytest.mark.asyncio
async def test_group_dj_welcome_and_auto_link_toggle(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "group_dj.db")
    await storage.init()
    settings = _make_settings(tmp_path / "group_dj.db")

    # 1. Bot added to group -> sends ONE welcome card
    bot_mock = SimpleNamespace(send_message=AsyncMock())
    ev = SimpleNamespace(
        chat=SimpleNamespace(id=-100555, type="supergroup"),
        old_chat_member=SimpleNamespace(status=ChatMemberStatus.LEFT),
        new_chat_member=SimpleNamespace(status=ChatMemberStatus.MEMBER),
        bot=bot_mock,
    )
    await on_bot_added_to_group(ev, bot_username="mybot")
    bot_mock.send_message.assert_awaited_once()
    assert "музыкальный бот" in bot_mock.send_message.await_args.kwargs["text"]

    try:
        # 2. Group admin toggles /groupauto off -> music links ignored in group!
        admin_msg = SimpleNamespace(
            chat=SimpleNamespace(id=-100555, type="supergroup"),
            from_user=SimpleNamespace(id=999),
            bot=SimpleNamespace(
                get_chat_member=AsyncMock(return_value=SimpleNamespace(status=ChatMemberStatus.ADMINISTRATOR))
            ),
            answer=AsyncMock(),
        )
        await cmd_group_auto_links(admin_msg, storage)
        assert await storage.get_group_auto_links(-100555) is False

        ms = MagicMock()
        ms.search_rich = AsyncMock()
        link_msg = SimpleNamespace(
            message_id=10,
            text="https://open.spotify.com/track/0VjIjW4GlUZAMYd2vXMi3b",
            chat=SimpleNamespace(id=-100555, type="supergroup"),
            from_user=SimpleNamespace(id=55),
            reply_to_message=None,
            bot=SimpleNamespace(send_chat_action=AsyncMock()),
            answer=AsyncMock(),
        )
        await on_text_search(link_msg, ms, storage, settings, bot_username="mybot")
        ms.search_rich.assert_not_awaited()
    finally:
        await storage.close()


# ------------------------------------------------------------ 5. Autopilot Channel Publisher


@pytest.mark.asyncio
async def test_autopilot_channel_publisher_posts_deduped_hits_and_weekly_top(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "auto.db")
    await storage.init()
    settings = _make_settings(tmp_path / "auto.db", autopost_channel_id="@my_music_hits")

    t1 = _track("ap1", "Hit One", "Star A", duration=200)
    t2 = _track("ap2", "Hit Two", "Star B", duration=190)
    await storage.save_tracks([t1, t2])
    await storage.save_cached_audio(t1.key, 320, "fid_ap1", 2000, track=t1)
    await storage.save_cached_audio(t2.key, 320, "fid_ap2", 2000, track=t2)

    bot_mock = SimpleNamespace(send_audio=AsyncMock(), send_message=AsyncMock())
    ms = MagicMock()
    ms.get_charts = AsyncMock(return_value=[t1, t2])

    pub = AutoChannelPublisher(
        bot=bot_mock,
        storage=storage,
        music_service=ms,
        downloader=MagicMock(),
        settings=settings,
        bot_username="mybot",
    )
    try:
        assert pub.enabled is True
        # First trending post sends t1
        assert await pub.publish_once("trending") is True
        assert bot_mock.send_audio.await_args.kwargs["audio"] == "fid_ap1"
        assert bot_mock.send_audio.await_args.kwargs["chat_id"] == "@my_music_hits"

        # Second trending post skips t1 (already posted!) and sends t2!
        assert await pub.publish_once("trending") is True
        assert bot_mock.send_audio.await_args.kwargs["audio"] == "fid_ap2"

        # Weekly top post sends message with clickable deep-link buttons
        assert await pub.publish_once("weekly_top") is True
        bot_mock.send_message.assert_awaited_once()
        assert "Топ-5 треков недели" in bot_mock.send_message.await_args.kwargs["text"]
    finally:
        await storage.close()


# ------------------------------------------------------------ 6. SEO Landing Page (HTML for browsers, JSON for health probes)


@pytest.mark.asyncio
async def test_seo_landing_page_and_crawler_endpoints() -> None:
    async def fake_metrics() -> dict:
        return {"db_ok": True, "tracks_count": 12500, "users_count": 420}

    app = create_health_app(
        mode="webhook",
        metrics_provider=fake_metrics,
        bot_username="supermusic_bot",
        public_url="https://musicbot.example.com",
    )
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host="127.0.0.1", port=0)
    await site.start()

    try:
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        base = f"http://127.0.0.1:{port}"
        async with aiohttp.ClientSession() as session:
            # 1. Browser Accept: text/html -> gets SEO HTML landing page
            async with session.get(f"{base}/", headers={"Accept": "text/html"}) as resp:
                assert resp.status == 200
                assert "text/html" in resp.content_type
                body = await resp.text()
                assert "https://t.me/supermusic_bot?start=web" in body
                assert "12 500" in body
                assert "SoftwareApplication" in body

            # 2. Non-browser health check -> still gets pure JSON!
            async with session.get(f"{base}/health") as resp:
                assert resp.status == 200
                data = await resp.json()
                assert data["status"] == "ok"

            # 3. robots.txt and sitemap.xml
            async with session.get(f"{base}/robots.txt") as resp:
                assert resp.status == 200
                assert "Sitemap: https://musicbot.example.com/sitemap.xml" in await resp.text()

            async with session.get(f"{base}/sitemap.xml") as resp:
                assert resp.status == 200
                assert "<loc>https://musicbot.example.com/</loc>" in await resp.text()
    finally:
        await runner.cleanup()


# ------------------------------------------------------------ 7. Admin Growth Analytics & UI Hygiene


@pytest.mark.asyncio
async def test_admin_growth_analytics_and_ui_hygiene(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "adm_growth.db")
    await storage.init()
    settings = _make_settings(tmp_path / "adm_growth.db", autopost_channel_id="@hits_ch")
    await storage.touch_user(10, "alice", "Алиса")
    await storage.register_user_attribution(11, referred_by=10, source="match")
    await storage.register_user_attribution(12, referred_by=None, source="web")

    try:
        cb = SimpleNamespace(
            data="adm:growth",
            from_user=SimpleNamespace(id=DEFAULT_ADMIN_ID),
            message=SimpleNamespace(edit_text=AsyncMock()),
            answer=AsyncMock(),
        )
        await cb_admin_growth(cb, storage, settings)
        txt = cb.message.edit_text.await_args.args[0]
        assert "Совместимость вкусов" in txt
        assert "Веб-лендинг" in txt
        assert "Алиса" in txt
        assert "@hits_ch" in txt
    finally:
        await storage.close()

    # Zero geeky jargon & <=64 bytes on all new growth keyboards/texts
    ref_txt = format_referral_text("mybot", 1, 2)
    assert BANNED_USER_UI_RE.search(ref_txt) is None
    for kb in (
        build_main_hub_keyboard(is_admin=False),
        build_audio_action_keyboard("a1b2c3d4e5f6", is_fav=False),
        build_audio_action_keyboard("a1b2c3d4e5f6", bot_username="mybot"),
        build_settings_keyboard(hide_branding=False, can_hide_branding=True),
        build_settings_keyboard(hide_branding=False, can_hide_branding=False),
        build_referral_keyboard("mybot", 1),
        build_admin_keyboard(show_back=True),
    ):
        for row in kb.inline_keyboard:
            for btn in row:
                if btn.callback_data is not None:
                    assert len(btn.callback_data.encode("utf-8")) <= 64, btn.callback_data
