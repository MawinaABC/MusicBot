"""Clean inline mode (@bot query / @bot fav / @bot top) with privacy & 1-tap delivery."""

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
from src.models import TARGET_QUALITY, format_duration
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
    if not bot_username:
        me = await inline_query.bot.get_me()
        bot_username = me.username or ""

    q_lower = query.lower()

    # 1. Empty query -> privacy-safe personal Favorites + personal History
    if len(query) < 2:
        personal = await storage.get_user_personal_inline_cached(
            user_id, preferred_quality=TARGET_QUALITY, limit=12
        )
        if not personal:
            await inline_query.answer(
                results=[],
                cache_time=10,
                is_personal=True,
                button=InlineQueryResultsButton(
                    text="🎧 Открыть музыкального бота",
                    start_parameter="inline",
                ),
            )
            return

        results = [
            InlineQueryResultCachedAudio(
                id=f"c_{track.key}_{q}",
                audio_file_id=file_id,
            )
            for track, file_id, q in personal
        ]
        await inline_query.answer(results=results, cache_time=10, is_personal=True)
        return

    # 2. Shortcut: '@bot fav' -> user's Favorites
    if q_lower in {"fav", "favs", "избранное", "лайки"}:
        favs = await storage.get_favorites(user_id, limit=20)
        cached_map = await storage.get_any_cached_audio_batch(favs, TARGET_QUALITY)
        results: list[InlineQueryResultCachedAudio | InlineQueryResultArticle] = []
        for track in favs:
            hit = cached_map.get(track.key)
            if hit:
                fid, q = hit
                results.append(
                    InlineQueryResultCachedAudio(
                        id=f"c_{track.key}_{q}",
                        audio_file_id=fid,
                    )
                )
        await inline_query.answer(results=results[:20], cache_time=10, is_personal=True)
        return

    # 3. Shortcut: '@bot top' -> popular tracks
    if q_lower in {"top", "топ", "чарты"}:
        top_tracks = await storage.get_top_bot_tracks(limit=20)
        cached_map = await storage.get_any_cached_audio_batch(top_tracks, TARGET_QUALITY)
        results = []
        for track in top_tracks:
            hit = cached_map.get(track.key)
            if hit:
                fid, q = hit
                results.append(
                    InlineQueryResultCachedAudio(
                        id=f"c_{track.key}_{q}",
                        audio_file_id=fid,
                    )
                )
        await inline_query.answer(results=results[:20], cache_time=20, is_personal=False)
        return

    # 3b. Shortcut: '@bot pl' -> user's saved playlist tracks
    if q_lower in {"pl", "playlist", "playlists", "плейлист", "плейлисты"}:
        pl_tracks = await storage.get_user_playlists_tracks_sample(user_id, limit=20)
        cached_map = await storage.get_any_cached_audio_batch(pl_tracks, TARGET_QUALITY)
        results = []
        for track in pl_tracks:
            hit = cached_map.get(track.key)
            if hit:
                fid, q = hit
                results.append(
                    InlineQueryResultCachedAudio(
                        id=f"c_{track.key}_{q}",
                        audio_file_id=fid,
                    )
                )
        await inline_query.answer(results=results[:20], cache_time=10, is_personal=True)
        return

    # 3c. Shortcut: '@bot wave' -> personalized discovery mix
    if q_lower in {"wave", "волна", "моя волна"}:
        try:
            wave_tracks = await music_service.build_my_wave(user_id, limit=15)
        except Exception:  # noqa: BLE001
            wave_tracks = []
        cached_map = await storage.get_any_cached_audio_batch(wave_tracks, TARGET_QUALITY)
        results = []
        for track in wave_tracks:
            hit = cached_map.get(track.key)
            if hit:
                fid, q = hit
                results.append(
                    InlineQueryResultCachedAudio(
                        id=f"c_{track.key}_{q}",
                        audio_file_id=fid,
                    )
                )
        await inline_query.answer(results=results[:20], cache_time=15, is_personal=True)
        return

    # 4. Fast search
    try:
        search_res = await music_service.search_rich(query, limit=15)
        tracks = search_res.tracks
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Inline search failed for %r: %s", query, exc)
        await inline_query.answer(results=[], cache_time=5, is_personal=True)
        return

    cached_map = await storage.get_any_cached_audio_batch(tracks, TARGET_QUALITY)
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
                )
            )
            continue

        if direct_inline_enabled:
            results.append(
                InlineQueryResultArticle(
                    id=f"u_{track.key}",
                    title=track.title,
                    description=f"{track.artist} · {format_duration(track.duration)}",
                    thumbnail_url=track.thumbnail_url,
                    input_message_content=InputTextMessageContent(
                        message_text=(
                            f"⬇️ Загружаю <b>{html.escape(track.display_name)}</b>...\n"
                            "<i>Через пару секунд здесь появится аудио.</i>"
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
            deep_link = f"https://t.me/{bot_username}?start=dl_{track.key}_r{user_id}"
            reply_markup = (
                InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="⬇️ Скачать трек",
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
                    description=f"{track.artist} · {format_duration(track.duration)}",
                    thumbnail_url=track.thumbnail_url,
                    input_message_content=InputTextMessageContent(
                        message_text=(
                            f"🎵 <b>{html.escape(track.title)}</b>\n"
                            f"👤 {html.escape(track.artist)}\n"
                            f"⏱ {format_duration(track.duration)}"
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
    bot_username: str | None = None,
) -> None:
    """When CACHE_CHAT_ID is set, silently upload uncached track & swap message into audio."""
    if not settings.cache_chat_id or not chosen.inline_message_id:
        return
    if not chosen.result_id.startswith("u_"):
        return

    track_key = chosen.result_id[2:]
    track = await storage.get_track(track_key)
    if not track:
        return

    user_id = chosen.from_user.id
    quality = TARGET_QUALITY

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
                    if result.audio_bytes is not None:
                        audio_input = BufferedInputFile(
                            result.audio_bytes, filename=result.filename
                        )
                    else:
                        assert result.file_path is not None
                        audio_input = FSInputFile(
                            result.file_path, filename=result.filename
                        )
                    uploaded = await bot.send_audio(
                        chat_id=settings.cache_chat_id,
                        audio=audio_input,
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
            clean_bot = (bot_username or "").strip().lstrip("@")
            cta_kb = (
                InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="🔎 Найти трек",
                                url=f"https://t.me/{clean_bot}?start=inl",
                            )
                        ]
                    ]
                )
                if clean_bot
                else None
            )
            await bot.edit_message_media(
                inline_message_id=chosen.inline_message_id,
                media=InputMediaAudio(
                    media=file_id,
                    title=track.title,
                    performer=track.artist,
                    duration=track.duration or None,
                    caption=f"🎧 @{clean_bot}" if (settings.audio_caption_branding and clean_bot) else None,
                ),
                reply_markup=cta_kb,
            )
            await storage.record_download(user_id, track.key, quality)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Direct inline delivery failed for %s: %s", track_key, exc)
        try:
            await bot.edit_message_text(
                inline_message_id=chosen.inline_message_id,
                text=f"❌ Не удалось отправить <b>{html.escape(track.display_name)}</b> в этот чат.",
            )
        except Exception:  # noqa: BLE001
            pass
    finally:
        if result is not None and result.temp_dir is not None:
            shutil.rmtree(result.temp_dir, ignore_errors=True)
