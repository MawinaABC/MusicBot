"""Search, pagination, quality selection, and audio download handlers."""

from __future__ import annotations

import html
import logging
import shutil

from aiogram import F, Router
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    FSInputFile,
    Message,
    URLInputFile,
)

from src.config import Settings
from src.downloader import (
    DownloadError,
    Downloader,
    TrackTooLargeError,
    TrackTooLongError,
)
from src.handlers.start import format_track_card
from src.keyboards import build_search_keyboard, build_track_quality_keyboard
from src.models import ALLOWED_QUALITIES, PROVIDER_LABELS, Track, format_duration
from src.music_service import MusicService
from src.storage import Storage

LOGGER = logging.getLogger(__name__)

router = Router(name="search")


def _format_search_header(
    query: str, provider: str, total: int, page: int, page_size: int
) -> str:
    provider_label = PROVIDER_LABELS.get(provider, provider)
    total_pages = max(1, (total + page_size - 1) // page_size)
    return (
        f"🔎 <b>Поиск:</b> <code>{html.escape(query)}</code>\n"
        f"📡 Источник: <b>{html.escape(provider_label)}</b> · Найдено: <b>{total}</b> "
        f"(стр. {page + 1}/{total_pages})\n\n"
        "Нажмите на трек, чтобы выбрать качество (128 / 192 / 320 kbps):"
    )


async def _run_search_and_reply(
    message: Message,
    query: str,
    user_id: int,
    music_service: MusicService,
    storage: Storage,
    settings: Settings,
) -> None:
    clean_query = " ".join(query.strip().split())
    if len(clean_query) < 2:
        await message.answer("Введите хотя бы 2 символа для поиска песни.")
        return
    if len(clean_query) > 200:
        await message.answer("Запрос слишком длинный (максимум 200 символов).")
        return

    status_msg = await message.answer(
        f"🔎 Ищу: <code>{html.escape(clean_query)}</code>..."
    )
    try:
        tracks, provider = await music_service.search(
            clean_query, limit=settings.search_limit, provider="auto"
        )
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Search failed for %r", clean_query)
        await status_msg.edit_text(
            f"❌ Не удалось выполнить поиск ({html.escape(str(exc))}). Попробуйте чуть позже."
        )
        return

    if not tracks:
        await status_msg.edit_text(
            f"😔 По запросу <code>{html.escape(clean_query)}</code> ничего не найдено.\n"
            "Попробуйте изменить написание или указать только название / автора."
        )
        return

    sid = await storage.create_search_session(
        user_id=user_id,
        query=clean_query,
        provider=provider,
        track_keys=[t.key for t in tracks],
    )
    default_q = await storage.get_user_quality(user_id, settings.default_quality)

    await status_msg.edit_text(
        _format_search_header(
            clean_query, provider, len(tracks), page=0, page_size=settings.page_size
        ),
        reply_markup=build_search_keyboard(
            sid=sid,
            tracks=tracks,
            page=0,
            page_size=settings.page_size,
            provider=provider,
            default_quality=default_q,
        ),
    )


@router.message(Command("search"))
async def cmd_search(
    message: Message,
    command: CommandObject,
    music_service: MusicService,
    storage: Storage,
    settings: Settings,
) -> None:
    query = (command.args or "").strip()
    if not query:
        await message.answer("Использование: <code>/search Кукушка Кино</code>")
        return
    user_id = message.from_user.id if message.from_user else 0
    await _run_search_and_reply(
        message, query, user_id, music_service, storage, settings
    )


@router.message(F.text & ~F.text.startswith("/"))
async def on_text_search(
    message: Message,
    music_service: MusicService,
    storage: Storage,
    settings: Settings,
) -> None:
    if not message.text:
        return
    user_id = message.from_user.id if message.from_user else 0
    await _run_search_and_reply(
        message, message.text, user_id, music_service, storage, settings
    )


@router.callback_query(F.data.startswith("pg:"))
async def cb_paginate(
    callback: CallbackQuery, storage: Storage, settings: Settings
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return

    parts = callback.data.split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        await callback.answer()
        return

    sid, page = parts[1], int(parts[2])
    session = await storage.get_search_session(sid)
    if not session:
        await callback.answer(
            "Результаты поиска устарели. Отправьте запрос заново.", show_alert=True
        )
        return

    _owner_id, query, provider, track_keys = session
    tracks = await storage.get_tracks_by_keys(track_keys)
    if not tracks:
        await callback.answer("Треки не найдены.", show_alert=True)
        return

    default_q = await storage.get_user_quality(
        callback.from_user.id, settings.default_quality
    )
    try:
        await callback.message.edit_text(
            _format_search_header(
                query, provider, len(tracks), page=page, page_size=settings.page_size
            ),
            reply_markup=build_search_keyboard(
                sid=sid,
                tracks=tracks,
                page=page,
                page_size=settings.page_size,
                provider=provider,
                default_quality=default_q,
            ),
        )
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.callback_query(F.data.startswith("sw:"))
async def cb_switch_provider(
    callback: CallbackQuery,
    music_service: MusicService,
    storage: Storage,
    settings: Settings,
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return

    parts = callback.data.split(":")
    if len(parts) != 3:
        await callback.answer()
        return

    sid, target_short = parts[1], parts[2]
    provider_map = {
        "hm": "hitmo",
        "mz": "muzofond",
        "ytm": "ytmusic",
        "sc": "soundcloud",
        "au": "audius",
    }
    target_provider = provider_map.get(target_short, "hitmo")

    session = await storage.get_search_session(sid)
    if not session:
        await callback.answer(
            "Результаты поиска устарели. Отправьте запрос заново.", show_alert=True
        )
        return

    _owner_id, query, _old_provider, _keys = session
    await callback.answer(f"Ищу в {PROVIDER_LABELS[target_provider]}...")

    try:
        tracks, actual_provider = await music_service.search(
            query, limit=settings.search_limit, provider=target_provider
        )
    except Exception as exc:  # noqa: BLE001
        await callback.message.answer(
            f"❌ Ошибка поиска в {PROVIDER_LABELS[target_provider]}: {html.escape(str(exc))}"
        )
        return

    if not tracks:
        await callback.message.answer(
            f"😔 В {PROVIDER_LABELS[target_provider]} ничего не найдено."
        )
        return

    new_sid = await storage.create_search_session(
        user_id=callback.from_user.id,
        query=query,
        provider=actual_provider,
        track_keys=[t.key for t in tracks],
    )
    default_q = await storage.get_user_quality(
        callback.from_user.id, settings.default_quality
    )
    try:
        await callback.message.edit_text(
            _format_search_header(
                query,
                actual_provider,
                len(tracks),
                page=0,
                page_size=settings.page_size,
            ),
            reply_markup=build_search_keyboard(
                sid=new_sid,
                tracks=tracks,
                page=0,
                page_size=settings.page_size,
                provider=actual_provider,
                default_quality=default_q,
            ),
        )
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.startswith("tr:"))
async def cb_select_track(
    callback: CallbackQuery,
    storage: Storage,
    downloader: Downloader,
    settings: Settings,
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return

    parts = callback.data.split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        await callback.answer()
        return

    sid, idx = parts[1], int(parts[2])
    session = await storage.get_search_session(sid)
    if not session:
        await callback.answer(
            "Сессия поиска устарела. Отправьте запрос заново.", show_alert=True
        )
        return

    _owner_id, _query, _provider, track_keys = session
    if idx < 0 or idx >= len(track_keys):
        await callback.answer("Трек не найден.", show_alert=True)
        return

    track = await storage.get_track(track_keys[idx])
    if not track:
        await callback.answer("Трек не найден.", show_alert=True)
        return

    page = idx // settings.page_size
    default_q = await storage.get_user_quality(
        callback.from_user.id, settings.default_quality
    )
    cached = await storage.get_cached_qualities_for_track(track)
    # Speculatively prefetch audio + cover art while user picks 128/192/320 kbps.
    downloader.prefetch(track)

    try:
        await callback.message.edit_text(
            format_track_card(track, default_q, cached),
            reply_markup=build_track_quality_keyboard(
                track_key=track.key,
                default_quality=default_q,
                cached_qualities=cached,
                sid=sid,
                page=page,
            ),
        )
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.callback_query(F.data.startswith("dl:"))
async def cb_download_track(
    callback: CallbackQuery,
    storage: Storage,
    downloader: Downloader,
    settings: Settings,
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return

    parts = callback.data.split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        await callback.answer("Некорректный запрос.", show_alert=True)
        return

    track_key, quality = parts[1], int(parts[2])
    if quality not in ALLOWED_QUALITIES:
        quality = settings.default_quality

    track = await storage.get_track(track_key)
    if not track:
        await callback.answer(
            "Информация о треке устарела. Найдите его заново.", show_alert=True
        )
        return

    if track.duration and track.duration > settings.max_duration_sec:
        await callback.answer(
            f"Трек длиннее лимита ({settings.max_duration_sec // 60} мин).",
            show_alert=True,
        )
        return

    # 1. Instant cross-provider cache hit check
    cached_file_id = await storage.get_cached_audio_for_track(track, quality)
    if cached_file_id:
        await callback.answer("⚡ Отправляю из кэша...")
        await callback.message.answer_audio(
            audio=cached_file_id,
            title=track.title,
            performer=track.artist,
            duration=track.duration or None,
            caption=f"🎧 {html.escape(track.display_name)} · <b>{quality} kbps</b>",
        )
        return

    await callback.answer(f"⏳ Скачиваю в {quality} kbps...")

    lock = downloader.get_track_lock(track.key, quality)
    status_msg: Message | None = None

    async with lock:
        # Double-check cache after acquiring lock (deduplicates concurrent clicks)
        cached_file_id = await storage.get_cached_audio_for_track(track, quality)
        if cached_file_id:
            await callback.message.answer_audio(
                audio=cached_file_id,
                title=track.title,
                performer=track.artist,
                duration=track.duration or None,
                caption=f"🎧 {html.escape(track.display_name)} · <b>{quality} kbps</b>",
            )
            return

        status_msg = await callback.message.answer(
            f"⏳ Загружаю <b>{html.escape(track.display_name)}</b> ({quality} kbps)..."
        )

        result = None
        try:
            try:
                await callback.bot.send_chat_action(
                    chat_id=callback.message.chat.id, action=ChatAction.UPLOAD_VOICE
                )
            except Exception:  # noqa: BLE001
                pass

            result = await downloader.download(track, quality)
            thumb = (
                BufferedInputFile(result.thumbnail_bytes, filename="cover.jpg")
                if result.thumbnail_bytes
                else None
            )
            caption = f"🎧 {html.escape(track.display_name)} · <b>{quality} kbps</b>"
            if result.used_fallback:
                fb_label = PROVIDER_LABELS.get(
                    result.fallback_provider or "soundcloud", "fallback"
                )
                caption += f" ({fb_label})"

            if result.direct_url:
                try:
                    sent = await callback.message.answer_audio(
                        audio=URLInputFile(result.direct_url, filename=result.filename),
                        title=track.title,
                        performer=track.artist,
                        duration=result.duration or None,
                        thumbnail=thumb,
                        caption=caption,
                    )
                except (TelegramBadRequest, TelegramNetworkError) as url_exc:
                    LOGGER.info(
                        "Telegram URLInputFile failed (%s), falling back to RAM upload",
                        url_exc,
                    )
                    result = await downloader.download(
                        track, quality, allow_direct_url=False
                    )
                    thumb = (
                        BufferedInputFile(result.thumbnail_bytes, filename="cover.jpg")
                        if result.thumbnail_bytes
                        else None
                    )
                    sent = await callback.message.answer_audio(
                        audio=(
                            BufferedInputFile(result.audio_bytes, filename=result.filename)
                            if result.audio_bytes is not None
                            else FSInputFile(result.file_path)
                        ),
                        title=track.title,
                        performer=track.artist,
                        duration=result.duration or None,
                        thumbnail=thumb,
                        caption=caption,
                    )
            elif result.audio_bytes is not None:
                sent = await callback.message.answer_audio(
                    audio=BufferedInputFile(result.audio_bytes, filename=result.filename),
                    title=track.title,
                    performer=track.artist,
                    duration=result.duration or None,
                    thumbnail=thumb,
                    caption=caption,
                )
            else:
                assert result.file_path is not None
                sent = await callback.message.answer_audio(
                    audio=FSInputFile(result.file_path),
                    title=track.title,
                    performer=track.artist,
                    duration=result.duration or None,
                    thumbnail=thumb,
                    caption=caption,
                )

            if sent.audio:
                await storage.save_cached_audio(
                    track_key=track.key,
                    quality=quality,
                    file_id=sent.audio.file_id,
                    file_size=result.file_size,
                    track=track,
                )
            if status_msg:
                try:
                    await status_msg.delete()
                except TelegramBadRequest:
                    pass
        except (TrackTooLongError, TrackTooLargeError) as exc:
            if status_msg:
                await status_msg.edit_text(f"⚠️ {html.escape(str(exc))}")
        except DownloadError as exc:
            LOGGER.warning("Download failed for %s: %s", track.key, exc)
            if status_msg:
                await status_msg.edit_text(
                    "❌ Не удалось скачать этот трек из выбранного источника (ограничение или DRM). "
                    "Попробуйте переключить источник кнопкой под списком результатов."
                )
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Unexpected error sending track %s", track.key)
            if status_msg:
                await status_msg.edit_text(
                    f"❌ Ошибка при отправке трека: {html.escape(str(exc))}"
                )
        finally:
            if result is not None and result.temp_dir is not None:
                shutil.rmtree(result.temp_dir, ignore_errors=True)
