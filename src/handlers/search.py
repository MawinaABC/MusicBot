"""Search, URL resolution, Shazam recognition, filters, 1-click/card download, and batching."""

from __future__ import annotations

import html
import logging
import shutil
import tempfile
from pathlib import Path

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.config import Settings
from src.downloader import Downloader
from src.handlers.delivery import (
    cancel_batch_job,
    cleanup_chat_messages,
    deliver_batch,
    deliver_track,
)
from src.handlers.start import format_track_card
from src.keyboards import build_search_keyboard, build_track_quality_keyboard
from src.models import (
    ALLOWED_QUALITIES,
    PROVIDER_LABELS,
    SEARCH_FILTER_KEYS,
    SEARCH_FILTERS,
)
from src.music_service import MusicService
from src.query_intel import extract_first_url
from src.recognizer import AudioRecognizer
from src.storage import Storage

LOGGER = logging.getLogger(__name__)

router = Router(name="search")

# Preserve helper alias for any existing internal callers
_cleanup_chat_messages = cleanup_chat_messages


def _format_search_header(
    query: str,
    provider: str,
    total: int,
    page: int,
    page_size: int,
    *,
    corrected_from: str | None = None,
    source_label: str | None = None,
    filter_mode: str = "originals",
    quick_download: bool = False,
) -> str:
    provider_label = PROVIDER_LABELS.get(provider, provider)
    total_pages = max(1, (total + page_size - 1) // page_size)
    filter_map = dict(SEARCH_FILTERS)
    filter_lbl = filter_map.get(filter_mode, "🎵 Оригиналы")

    lines: list[str] = []
    if source_label:
        lines.append(f"<b>{html.escape(source_label)}</b>")
    else:
        lines.append(f"🔎 <b>Поиск:</b> <code>{html.escape(query)}</code>")
    if corrected_from:
        lines.append(
            f"💡 <i>Исправлена раскладка с «{html.escape(corrected_from)}»</i>"
        )
    lines.append(
        f"📡 {html.escape(provider_label)} · {filter_lbl} · Найдено: <b>{total}</b> "
        f"(стр. {page + 1}/{total_pages})"
    )
    lines.append("")
    if quick_download:
        lines.append("⚡ Нажмите на трек — скачается <b>сразу в 1 клик</b> (⚡ = из кэша):")
    else:
        lines.append("Нажмите на трек, чтобы выбрать качество (⚡ = мгновенно из кэша):")
    return "\n".join(lines)


async def run_search_and_reply(
    message: Message,
    query: str,
    user_id: int,
    music_service: MusicService,
    storage: Storage,
    settings: Settings,
    downloader: Downloader | None = None,
) -> None:
    clean_query = " ".join(query.strip().split())
    if len(clean_query) < 2:
        sent = await message.answer("Введите хотя бы 2 символа для поиска песни.")
        await storage.track_cleanup_messages(
            message.chat.id, [message.message_id, sent.message_id], user_id=user_id
        )
        return
    if len(clean_query) > 300:
        sent = await message.answer("Запрос слишком длинный (максимум 300 символов).")
        await storage.track_cleanup_messages(
            message.chat.id, [message.message_id, sent.message_id], user_id=user_id
        )
        return

    is_url = bool(extract_first_url(clean_query))
    status_text = (
        "🔗 Распознаю ссылку и ищу трек..."
        if is_url
        else f"🔎 Ищу: <code>{html.escape(clean_query)}</code>..."
    )
    status_msg = await message.answer(status_text)
    await storage.track_cleanup_messages(
        message.chat.id, [message.message_id, status_msg.message_id], user_id=user_id
    )

    try:
        res = await music_service.search_rich(
            clean_query, limit=settings.search_limit
        )
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Search failed for %r", clean_query)
        await status_msg.edit_text(
            f"❌ Не удалось выполнить поиск ({html.escape(str(exc))}). Попробуйте чуть позже."
        )
        return

    tracks = res.tracks
    if not tracks:
        kb = (
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="📝 Найти по тексту песни",
                            callback_data="lyr:hint",
                        )
                    ]
                ]
            )
            if not is_url
            else None
        )
        await status_msg.edit_text(
            f"😔 По запросу <code>{html.escape(clean_query)}</code> ничего не найдено.\n"
            "Попробуйте указать только название / автора или воспользуйтесь командой <code>/lyrics строчка из песни</code>.",
            reply_markup=kb,
        )
        return

    if not is_url and res.effective_query:
        await storage.record_search_query(user_id, res.effective_query)

    user_cfg = await storage.get_user_settings(user_id, settings.default_quality)

    # Single resolved track from a direct SoundCloud track URL -> instant card or 1-click download!
    if is_url and len(tracks) == 1 and not res.allow_batch:
        track = tracks[0]
        if user_cfg.quick_download and downloader is not None:
            await deliver_track(
                message=message,
                bot=message.bot,
                user_id=user_id,
                track=track,
                quality=user_cfg.quality,
                storage=storage,
                downloader=downloader,
                settings=settings,
                music_service=music_service,
                card_msg_id=status_msg.message_id,
            )
            return
        cached = await storage.get_cached_qualities_for_track(track)
        is_fav = await storage.is_favorite(user_id, track.key)
        if downloader is not None:
            downloader.prefetch_thumbnail(track)
        await status_msg.edit_text(
            format_track_card(track, user_cfg.quality, cached),
            reply_markup=build_track_quality_keyboard(
                track_key=track.key,
                default_quality=user_cfg.quality,
                cached_qualities=cached,
                auto_clean=user_cfg.auto_clean,
                is_fav=is_fav,
                has_artist=bool(track.artist),
            ),
        )
        return

    sid = await storage.create_search_session(
        user_id=user_id,
        query=res.effective_query or clean_query,
        provider=res.provider,
        track_keys=[t.key for t in tracks],
        filter_mode=res.filter_mode,
        allow_batch=res.allow_batch,
        source_label=res.source_label,
    )
    cached_map = await storage.get_any_cached_audio_batch(tracks, user_cfg.quality)

    await status_msg.edit_text(
        _format_search_header(
            res.effective_query or clean_query,
            res.provider,
            len(tracks),
            page=0,
            page_size=settings.page_size,
            corrected_from=res.corrected_from,
            source_label=res.source_label,
            filter_mode=res.filter_mode,
            quick_download=user_cfg.quick_download,
        ),
        reply_markup=build_search_keyboard(
            sid=sid,
            tracks=tracks,
            page=0,
            page_size=settings.page_size,
            provider=res.provider,
            default_quality=user_cfg.quality,
            auto_clean=user_cfg.auto_clean,
            cached_keys=set(cached_map.keys()),
            filter_mode=res.filter_mode,
            show_filters=not res.allow_batch,
            allow_batch=res.allow_batch,
            quick_download=user_cfg.quick_download,
        ),
    )


@router.message(Command("search"))
async def cmd_search(
    message: Message,
    command: CommandObject,
    music_service: MusicService,
    storage: Storage,
    settings: Settings,
    downloader: Downloader | None = None,
) -> None:
    query = (command.args or "").strip()
    user_id = message.from_user.id if message.from_user else 0
    if not query:
        sent = await message.answer("Использование: <code>/search Кукушка Кино</code>")
        await storage.track_cleanup_messages(
            message.chat.id, [message.message_id, sent.message_id], user_id=user_id
        )
        return
    await run_search_and_reply(
        message, query, user_id, music_service, storage, settings, downloader=downloader
    )


@router.message(F.voice | F.video_note | F.audio)
async def on_audio_recognize(
    message: Message,
    music_service: MusicService,
    storage: Storage,
    settings: Settings,
    downloader: Downloader,
    recognizer: AudioRecognizer | None = None,
) -> None:
    """Shazam-style recognition for incoming voice messages, video notes, or short audio clips."""
    user_id = message.from_user.id if message.from_user else 0
    if recognizer is None or not recognizer.enabled:
        return

    media = message.voice or message.video_note or message.audio
    if media is None:
        return

    # Skip giant full songs forwarded as audio unless reasonably sized (<= 15 MB)
    if (getattr(media, "file_size", 0) or 0) > 15 * 1024 * 1024:
        sent = await message.answer("⚠️ Для распознавания (Shazam) отправьте фрагмент до 15 МБ.")
        await storage.track_cleanup_messages(
            message.chat.id, [message.message_id, sent.message_id], user_id=user_id
        )
        return

    status_msg = await message.answer("🎙 Слушаю фрагмент и распознаю песню (Shazam)...")
    await storage.track_cleanup_messages(
        message.chat.id, [message.message_id, status_msg.message_id], user_id=user_id
    )

    temp_dir = Path(tempfile.mkdtemp(prefix="musicbot_voice_"))
    try:
        file_obj = await message.bot.get_file(media.file_id)
        local_path = temp_dir / "input_media"
        await message.bot.download_file(file_obj.file_path, destination=local_path)  # type: ignore[arg-type]

        recognized = await recognizer.recognize_file(local_path)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Failed downloading/recognizing voice media: %s", exc)
        recognized = None
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

    if recognized is None:
        await status_msg.edit_text(
            "🤷 Не удалось распознать песню по этому фрагменту.\n"
            "Попробуйте записать 5–10 секунд ближе к источнику звука без лишнего шума."
        )
        return

    await status_msg.edit_text(
        f"🎯 <b>Распознано (Shazam):</b>\n"
        f"🎵 <b>{html.escape(recognized.title)}</b>\n"
        f"👤 {html.escape(recognized.artist)}\n\n"
        "🔎 Ищу полную версию в SoundCloud..."
    )

    tracks, provider = await music_service.search(
        recognized.search_query, limit=min(settings.search_limit, 12)
    )
    if not tracks:
        await status_msg.edit_text(
            f"🎯 Распознано: <b>{html.escape(recognized.artist)} — {html.escape(recognized.title)}</b>\n"
            "😔 Но в SoundCloud этот трек найти не удалось."
        )
        return

    user_cfg = await storage.get_user_settings(user_id, settings.default_quality)
    sid = await storage.create_search_session(
        user_id=user_id,
        query=recognized.search_query,
        provider=provider,
        track_keys=[t.key for t in tracks],
        source_label=f"🎙 Shazam · {recognized.artist} — {recognized.title}",
    )
    cached_map = await storage.get_any_cached_audio_batch(tracks, user_cfg.quality)
    await status_msg.edit_text(
        _format_search_header(
            recognized.search_query,
            provider,
            len(tracks),
            page=0,
            page_size=settings.page_size,
            source_label=f"🎙 Shazam · {recognized.artist} — {recognized.title}",
            quick_download=user_cfg.quick_download,
        ),
        reply_markup=build_search_keyboard(
            sid=sid,
            tracks=tracks,
            page=0,
            page_size=settings.page_size,
            provider=provider,
            default_quality=user_cfg.quality,
            auto_clean=user_cfg.auto_clean,
            cached_keys=set(cached_map.keys()),
            quick_download=user_cfg.quick_download,
        ),
    )


@router.message(F.text & ~F.text.startswith("/"))
async def on_text_search(
    message: Message,
    music_service: MusicService,
    storage: Storage,
    settings: Settings,
    downloader: Downloader | None = None,
) -> None:
    if not message.text:
        return
    user_id = message.from_user.id if message.from_user else 0
    await run_search_and_reply(
        message,
        message.text,
        user_id,
        music_service,
        storage,
        settings,
        downloader=downloader,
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
    session = await storage.get_search_session_full(sid)
    if not session:
        await callback.answer(
            "Результаты поиска устарели. Отправьте запрос заново.", show_alert=True
        )
        return

    tracks = await storage.get_tracks_by_keys(session.track_keys)
    if not tracks:
        await callback.answer("Треки не найдены.", show_alert=True)
        return

    user_cfg = await storage.get_user_settings(
        callback.from_user.id, settings.default_quality
    )
    cached_map = await storage.get_any_cached_audio_batch(tracks, user_cfg.quality)
    try:
        await callback.message.edit_text(
            _format_search_header(
                session.query,
                session.provider,
                len(tracks),
                page=page,
                page_size=settings.page_size,
                source_label=session.source_label,
                filter_mode=session.filter_mode,
                quick_download=user_cfg.quick_download,
            ),
            reply_markup=build_search_keyboard(
                sid=sid,
                tracks=tracks,
                page=page,
                page_size=settings.page_size,
                provider=session.provider,
                default_quality=user_cfg.quality,
                auto_clean=user_cfg.auto_clean,
                cached_keys=set(cached_map.keys()),
                filter_mode=session.filter_mode,
                show_filters=not session.allow_batch,
                allow_batch=session.allow_batch,
                quick_download=user_cfg.quick_download,
            ),
        )
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.callback_query(F.data.startswith("flt:"))
async def cb_filter_search(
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

    sid, mode = parts[1], parts[2]
    if mode not in SEARCH_FILTER_KEYS:
        await callback.answer()
        return

    session = await storage.get_search_session_full(sid)
    if not session:
        await callback.answer("Сессия поиска устарела.", show_alert=True)
        return

    if mode == session.filter_mode:
        await callback.answer()
        return

    await callback.answer("🔄 Применяю фильтр...")
    tracks, provider = await music_service.search(
        session.query, limit=settings.search_limit, filter_mode=mode
    )
    if not tracks:
        await callback.answer("По этому фильтру треков не найдено.", show_alert=True)
        return

    await storage.update_search_session(sid, [t.key for t in tracks], mode)
    user_cfg = await storage.get_user_settings(
        callback.from_user.id, settings.default_quality
    )
    cached_map = await storage.get_any_cached_audio_batch(tracks, user_cfg.quality)
    try:
        await callback.message.edit_text(
            _format_search_header(
                session.query,
                provider,
                len(tracks),
                page=0,
                page_size=settings.page_size,
                source_label=session.source_label,
                filter_mode=mode,
                quick_download=user_cfg.quick_download,
            ),
            reply_markup=build_search_keyboard(
                sid=sid,
                tracks=tracks,
                page=0,
                page_size=settings.page_size,
                provider=provider,
                default_quality=user_cfg.quality,
                auto_clean=user_cfg.auto_clean,
                cached_keys=set(cached_map.keys()),
                filter_mode=mode,
                show_filters=not session.allow_batch,
                allow_batch=session.allow_batch,
                quick_download=user_cfg.quick_download,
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
    music_service: MusicService | None = None,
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

    user_id = callback.from_user.id
    user_cfg = await storage.get_user_settings(user_id, settings.default_quality)

    # Turbo 1-Click Mode: download immediately in default quality!
    if user_cfg.quick_download:
        if track.duration and track.duration > settings.max_duration_sec:
            await callback.answer(
                f"Трек длиннее лимита ({settings.max_duration_sec // 60} мин).",
                show_alert=True,
            )
            return
        await callback.answer(f"⚡ Загружаю ({user_cfg.quality} kbps)...")
        await deliver_track(
            message=callback.message,
            bot=callback.bot,
            user_id=user_id,
            track=track,
            quality=user_cfg.quality,
            storage=storage,
            downloader=downloader,
            settings=settings,
            music_service=music_service,
            card_msg_id=getattr(callback.message, "message_id", None),
        )
        return

    page = idx // settings.page_size
    cached = await storage.get_cached_qualities_for_track(track)
    is_fav = await storage.is_favorite(user_id, track.key)
    downloader.prefetch_thumbnail(track)

    try:
        await callback.message.edit_text(
            format_track_card(track, user_cfg.quality, cached),
            reply_markup=build_track_quality_keyboard(
                track_key=track.key,
                default_quality=user_cfg.quality,
                cached_qualities=cached,
                sid=sid,
                page=page,
                auto_clean=user_cfg.auto_clean,
                is_fav=is_fav,
                has_artist=bool(track.artist),
            ),
        )
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.callback_query(F.data.startswith("tc:s:") | F.data.startswith("tc:t:"))
async def cb_toggle_auto_clean(
    callback: CallbackQuery, storage: Storage, settings: Settings
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return

    parts = callback.data.split(":")
    kind = parts[1]
    user_id = callback.from_user.id
    new_state = await storage.toggle_user_auto_clean(
        user_id, default_quality=settings.default_quality
    )
    user_cfg = await storage.get_user_settings(user_id, settings.default_quality)

    if kind == "s" and len(parts) == 4 and parts[3].isdigit():
        sid, page = parts[2], int(parts[3])
        session = await storage.get_search_session_full(sid)
        if session:
            tracks = await storage.get_tracks_by_keys(session.track_keys)
            if tracks:
                cached_map = await storage.get_any_cached_audio_batch(
                    tracks, user_cfg.quality
                )
                try:
                    await callback.message.edit_reply_markup(
                        reply_markup=build_search_keyboard(
                            sid=sid,
                            tracks=tracks,
                            page=page,
                            page_size=settings.page_size,
                            provider=session.provider,
                            default_quality=user_cfg.quality,
                            auto_clean=new_state,
                            cached_keys=set(cached_map.keys()),
                            filter_mode=session.filter_mode,
                            show_filters=not session.allow_batch,
                            allow_batch=session.allow_batch,
                            quick_download=user_cfg.quick_download,
                        )
                    )
                except TelegramBadRequest:
                    pass
    elif kind == "t" and len(parts) >= 3:
        track_key = parts[2]
        sid = parts[3] if len(parts) >= 5 else None
        page = int(parts[4]) if len(parts) >= 5 and parts[4].isdigit() else 0
        track = await storage.get_track(track_key)
        cached = (
            await storage.get_cached_qualities_for_track(track)
            if track
            else set()
        )
        is_fav = await storage.is_favorite(user_id, track_key)
        try:
            await callback.message.edit_reply_markup(
                reply_markup=build_track_quality_keyboard(
                    track_key=track_key,
                    default_quality=user_cfg.quality,
                    cached_qualities=cached,
                    sid=sid,
                    page=page,
                    auto_clean=new_state,
                    is_fav=is_fav,
                    has_artist=bool(track and track.artist),
                )
            )
        except TelegramBadRequest:
            pass

    await callback.answer(
        "🧹 Чистый чат включён" if new_state else "🧹 Чистый чат отключён"
    )


@router.callback_query(F.data.startswith("dlall:"))
async def cb_batch_download_page(
    callback: CallbackQuery,
    storage: Storage,
    downloader: Downloader,
    settings: Settings,
    music_service: MusicService | None = None,
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        await callback.answer()
        return
    sid, page = parts[1], int(parts[2])
    session = await storage.get_search_session_full(sid)
    if not session:
        await callback.answer("Сессия устарела.", show_alert=True)
        return
    tracks = await storage.get_tracks_by_keys(session.track_keys)
    start = page * settings.page_size
    page_tracks = tracks[start : start + settings.page_size]
    if not page_tracks:
        await callback.answer("На странице нет треков.", show_alert=True)
        return

    await callback.answer(f"📦 Запускаю загрузку {len(page_tracks)} треков...")
    await deliver_batch(
        message=callback.message,
        bot=callback.bot,
        user_id=callback.from_user.id,
        tracks=page_tracks,
        title=session.source_label or session.query,
        storage=storage,
        downloader=downloader,
        settings=settings,
        music_service=music_service,
    )


@router.callback_query(F.data.startswith("stop:"))
async def cb_stop_batch(callback: CallbackQuery) -> None:
    if not callback.data:
        await callback.answer()
        return
    job_id = callback.data.split(":", 1)[1]
    stopped = cancel_batch_job(job_id)
    await callback.answer("⏹ Останавливаю..." if stopped else "Уже завершено.")


@router.callback_query(F.data.startswith("dl:"))
async def cb_download_track(
    callback: CallbackQuery,
    storage: Storage,
    downloader: Downloader,
    settings: Settings,
    music_service: MusicService | None = None,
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

    cached_file_id = await storage.get_cached_audio_for_track(track, quality)
    if cached_file_id:
        await callback.answer("⚡ Отправляю из кэша...")
    else:
        await callback.answer(f"⏳ Скачиваю в {quality} kbps...")

    await deliver_track(
        message=callback.message,
        bot=callback.bot,
        user_id=callback.from_user.id,
        track=track,
        quality=quality,
        storage=storage,
        downloader=downloader,
        settings=settings,
        music_service=music_service,
        card_msg_id=getattr(callback.message, "message_id", None),
    )
