"""Inline mode handler (@bot_username query) for searching from any chat."""

from __future__ import annotations

import html
import logging

from aiogram import Router
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultCachedAudio,
    InlineQueryResultsButton,
    InputTextMessageContent,
)

from src.config import Settings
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

    if len(query) < 2:
        recent = await storage.get_recent_cached_tracks(limit=10)
        if not recent:
            await inline_query.answer(
                results=[],
                cache_time=10,
                is_personal=True,
                button=InlineQueryResultsButton(
                    text="Открыть бота для поиска музыки",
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
            for track, file_id, q in recent
        ]
        await inline_query.answer(results=results, cache_time=10, is_personal=True)
        return

    try:
        tracks, _provider = await music_service.search(
            query, limit=15, provider="auto"
        )
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Inline search failed for %r: %s", query, exc)
        await inline_query.answer(results=[], cache_time=5, is_personal=True)
        return

    cached_map = await storage.get_any_cached_audio_batch(tracks, default_q)
    results: list[InlineQueryResultCachedAudio | InlineQueryResultArticle] = []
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
        else:
            provider_label = PROVIDER_LABELS.get(track.provider, track.provider)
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
                            "Нажмите кнопку ниже, чтобы выбрать качество и скачать MP3:"
                        )
                    ),
                    reply_markup=reply_markup,
                )
            )

    await inline_query.answer(results=results, cache_time=15, is_personal=True)
