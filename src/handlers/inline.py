"""Pro Inline mode (@bot query / @bot fav / @bot top) with privacy fix & direct delivery."""

from __future__ import annotations

import html
import logging
import shutil

from aiogram import Bot, Router
from aiogram.types import (
    BufferedInputFile,
    ChosenInlineResult,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultCachedAudio,
    InlineQueryResultsButton,
    InputMediaAudio,
    InputTextMessageContent,
)

from src.config import Settings
from src.downloader import Downloader
from src.models import PROVIDER_LABELS, format_duration
from src.music_service import MusicService
from src.storage import Storage

LOGGER = logging.getLogger(__name__)

router = Router(name="inline")


@router.inline_query()
async def on_inline_query(
    inline_query: InlineQuery,
    music_service: MusicService,
    storage: Storage,
    settings: Settings,
    bot_username: str | None = None,
) -> None:
    query = " ".join((inline_query.query or "").strip().split())
    user_id = inline_query.from_user.id
    default_q = await storage.get_user_quality(user_id, settings.default_quality)
    if not bot_username:
        me = await inline_query.bot.get_me()
        bot_username = me.username or ""

    q_lower = query.lower()

    # 1. Empty query -> PRIVACY-SAFE personal Favorites + personal History (never leaks other users!)
    if len(query) < 2:
        personal = await storage.get_user_personal_inline_cached(
            user_id, preferred_quality=default_q, limit=12
        )
        if not personal:
            await inline_query.answer(
                results=[],
                cache_time=10,
                is_personal=True,
                button=InlineQueryResultsButton(
                    text="🎧 Открыть MusicBot 2.0",
                    start_parameter="inline",
                ),
            )
            return

        results = [
            InlineQueryResultCachedAudio(
                id=f"c_{track.key}_{q}",
                audio_file_id=file_id,
                caption=f"🎧 {html.escape(track.display_name)} · <b>{q} kbps</b>",
            )
            for track, file_id, q in personal
        ]
        await inline_query.answer(results=results, cache_time=10, is_personal=True)
        return

    # 2. Inline shortcut: '@bot fav' -> user's Favorites
    if q_lower in {"fav", "favs", "избранное", "лайки"}:
        favs = await storage.get_favorites(user_id, limit=20)
        cached_map = await storage.get_any_cached_audio_batch(favs, default_q)
        results: list[InlineQueryResultCachedAudio | InlineQueryResultArticle] = []
        for track in favs:
            hit = cached_map.get(track.key)
            if hit:
                fid, q = hit
                results.append(
                    InlineQueryResultCachedAudio(
                        id=f"c_{track.key}_{q}",
                        audio_file_id=fid,
                        caption=f"❤️ {html.escape(track.display_name)} · <b>{q} kbps</b>",
                    )
                )
        await inline_query.answer(results=results[:20], cache_time=10, is_personal=True)
        return

    # 3. Inline shortcut: '@bot top' -> top bot cached tracks
    if q_lower in {"top", "топ", "чарты"}:
        top_tracks = await storage.get_top_bot_tracks(limit=20)
        cached_map = await storage.get_any_cached_audio_batch(top_tracks, default_q)
        results = []
        for track in top_tracks:
            hit = cached_map.get(track.key)
            if hit:
                fid, q = hit
                results.append(
                    InlineQueryResultCachedAudio(
                        id=f"c_{track.key}_{q}",
                        audio_file_id=fid,
                        caption=f"🔥 {html.escape(track.display_name)} · <b>{q} kbps</b>",
                    )
                )
        await inline_query.answer(results=results[:20], cache_time=20, is_personal=False)
        return

    # 4. Fast SoundCloud API v2 search (~200ms)
    try:
        search_res = await music_service.search_rich(query, limit=15)
        tracks = search_res.tracks
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Inline search failed for %r: %s", query, exc)
        await inline_query.answer(results=[], cache_time=5, is_personal=True)
        return

    cached_map = await storage.get_any_cached_audio_batch(tracks, default_q)
    results = []
    direct_inline_enabled = settings.cache_chat_id is not None

    for track in tracks:
        cached = cached_map.get(track.key)
        if cached:
            file_id, q = cached
            results.append(
                InlineQueryResultCachedAudio(
                    id=f"c_{track.key}_{q}",
                    audio_file_id=file_id,
                    caption=f"🎧 {html.escape(track.display_name)} · <b>{q} kbps</b>",
                )
            )
            continue

        provider_label = PROVIDER_LABELS.get(track.provider, track.provider)
        if direct_inline_enabled:
            # Telegram fires chosen_inline_result when reply_markup is attached, allowing
            # background download + edit_message_media directly in the friend's chat!
            results.append(
                InlineQueryResultArticle(
                    id=f"u_{track.key}",
                    title=track.title,
                    description=f"⬇️ {track.artist} · {format_duration(track.duration)} · {provider_label}",
                    thumbnail_url=track.thumbnail_url,
                    input_message_content=InputTextMessageContent(
                        message_text=(
                            f"⏳ Загружаю <b>{html.escape(track.display_name)}</b>...\n"
                            "<i>Через пару секунд сообщение автоматически превратится в аудио.</i>"
                        )
                    ),
                    reply_markup=InlineKeyboardMarkup(
                        inline_keyboard=[
                            [InlineKeyboardButton(text="⏳ Загружается...", callback_data="noop")]
                        ]
                    ),
                )
            )
        else:
            deep_link = f"https://t.me/{bot_username}?start=dl_{track.key}"
            reply_markup = (
                InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="⬇️ Скачать (128 / 192 / 320 kbps)",
                                url=deep_link,
                            )
                        ]
                    ]
                )
                if bot_username
                else None
            )
            results.append(
                InlineQueryResultArticle(
                    id=f"a_{track.key}",
                    title=track.title,
                    description=f"{track.artist} · {format_duration(track.duration)} · {provider_label}",
                    thumbnail_url=track.thumbnail_url,
                    input_message_content=InputTextMessageContent(
                        message_text=(
                            f"🎵 <b>{html.escape(track.title)}</b>\n"
                            f"👤 {html.escape(track.artist)}\n"
                            f"⏱ {format_duration(track.duration)} · 📡 {html.escape(provider_label)}\n\n"
                            "Нажмите кнопку ниже, чтобы выбрать качество и скачать трек:"
                        )
                    ),
                    reply_markup=reply_markup,
                )
            )

    await inline_query.answer(results=results, cache_time=15, is_personal=True)


@router.chosen_inline_result()
async def on_chosen_inline_result(
    chosen: ChosenInlineResult,
    bot: Bot,
    storage: Storage,
    downloader: Downloader,
    settings: Settings,
    music_service: MusicService | None = None,
) -> None:
    """When CACHE_CHAT_ID is set, silently upload uncached track & swap inline message into audio."""
    if not settings.cache_chat_id or not chosen.inline_message_id:
        return
    if not chosen.result_id.startswith("u_"):
        return

    track_key = chosen.result_id[2:]
    track = await storage.get_track(track_key)
    if not track:
        return

    user_id = chosen.from_user.id
    quality = await storage.get_user_quality(user_id, settings.default_quality)

    file_id = await storage.get_cached_audio_for_track(track, quality)
    result = None
    try:
        if not file_id:
            lock = downloader.get_track_lock(track.key, quality)
            async with lock:
                file_id = await storage.get_cached_audio_for_track(track, quality)
                if not file_id:
                    fallback_finder = (
                        music_service.find_non_drm_alternative
                        if music_service is not None
                        else None
                    )
                    result = await downloader.download(
                        track, quality, fallback_finder=fallback_finder
                    )
                    thumb = (
                        BufferedInputFile(result.thumbnail_bytes, filename="cover.jpg")
                        if result.thumbnail_bytes
                        else None
                    )
                    assert result.file_path is not None
                    uploaded = await bot.send_audio(
                        chat_id=settings.cache_chat_id,
                        audio=FSInputFile(result.file_path, filename=result.filename),
                        title=track.title,
                        performer=track.artist,
                        duration=result.duration or None,
                        thumbnail=thumb,
                        disable_notification=True,
                    )
                    if uploaded.audio:
                        file_id = uploaded.audio.file_id
                        await storage.save_cached_audio(
                            track_key=track.key,
                            quality=quality,
                            file_id=file_id,
                            file_size=result.file_size,
                            track=track,
                        )

        if file_id:
            await bot.edit_message_media(
                inline_message_id=chosen.inline_message_id,
                media=InputMediaAudio(
                    media=file_id,
                    title=track.title,
                    performer=track.artist,
                    duration=track.duration or None,
                    caption=f"🎧 {html.escape(track.display_name)} · <b>{quality} kbps</b>",
                ),
            )
            await storage.record_download(user_id, track.key, quality)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Direct inline delivery failed for %s: %s", track_key, exc)
        try:
            await bot.edit_message_text(
                inline_message_id=chosen.inline_message_id,
                text=f"❌ Не удалось загрузить <b>{html.escape(track.display_name)}</b> в inline-режиме.",
            )
        except Exception:  # noqa: BLE001
            pass
    finally:
        if result is not None and result.temp_dir is not None:
            shutil.rmtree(result.temp_dir, ignore_errors=True)
