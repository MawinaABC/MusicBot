"""Zero-flicker search, link handling, song recognition, filters, and 1-tap instant downloads."""

from __future__ import annotations

import asyncio
import html
import logging
import shutil
import tempfile
from pathlib import Path

from aiogram import F, Router
from aiogram.enums import ChatAction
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
from src.keyboards import build_search_keyboard
from src.models import (
    SEARCH_FILTER_KEYS,
    SEARCH_FILTERS,
    TARGET_QUALITY,
)
from src.music_service import MusicService
from src.query_intel import extract_first_url
from src.recognizer import AudioRecognizer
from src.storage import Storage

LOGGER = logging.getLogger(__name__)

router = Router(name="search")

_cleanup_chat_messages = cleanup_chat_messages


def _format_search_header(
    query: str,
    provider: str = "",
    total: int = 0,
    page: int = 0,
    page_size: int = 6,
    *,
    corrected_from: str | None = None,
    source_label: str | None = None,
    filter_mode: str = "originals",
    quick_download: bool = True,
) -> str:
    _ = (provider, quick_download)
    total_pages = max(1, (total + page_size - 1) // page_size)
    filter_map = dict(SEARCH_FILTERS)
    filter_lbl = filter_map.get(filter_mode, "🎵 Оригиналы")

    lines: list[str] = []
    if source_label:
        lines.append(f"<b>{html.escape(source_label)}</b>")
    else:
        lines.append(f"🔎 <b>{html.escape(query)}</b>")
    if corrected_from:
        lines.append(
            f"💡 <i>Показаны результаты для «{html.escape(query)}»</i>"
        )
    lines.append(
        f"{filter_lbl} · Найдено: <b>{total}</b> (стр. {page + 1}/{total_pages})"
    )
    lines.append("")
    lines.append("Нажмите на трек, чтобы скачать:")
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
    status_msg: Message | None = None

    # Fast-path 1: RAM cache hit -> zero flicker, 1 single Telegram call!
    cached_res = (
        music_service.get_cached_search_if_ready(
            clean_query, limit=settings.search_limit
        )
        if not is_url
        else None
    )

    if cached_res is not None:
        res = cached_res
    else:
        # Fire typing indicator & start search immediately in parallel
        try:
            await message.bot.send_chat_action(
                chat_id=message.chat.id, action=ChatAction.TYPING
            )
        except Exception:  # noqa: BLE001
            pass

        search_task = asyncio.create_task(
            music_service.search_rich(clean_query, limit=settings.search_limit)
        )
        if is_url:
            status_msg = await message.answer("🔗 Открываю ссылку и ищу трек...")
            await storage.track_cleanup_messages(
                message.chat.id, [message.message_id, status_msg.message_id], user_id=user_id
            )
        else:
            # Wait briefly (650ms): fast API searches reply in 1 message without status flicker!
            done, _pending = await asyncio.wait({search_task}, timeout=0.65)
            if not done:
                status_msg = await message.answer(
                    f"🔎 Ищу: <b>{html.escape(clean_query)}</b>..."
                )
                await storage.track_cleanup_messages(
                    message.chat.id,
                    [message.message_id, status_msg.message_id],
                    user_id=user_id,
                )

        try:
            res = await search_task
        except Exception:  # noqa: BLE001
            LOGGER.exception("Search failed for %r", clean_query)
            err_text = "❌ Не удалось выполнить поиск. Попробуйте ещё раз чуть позже."
            if status_msg is not None:
                await status_msg.edit_text(err_text)
            else:
                sent = await message.answer(err_text)
                await storage.track_cleanup_messages(
                    message.chat.id, [message.message_id, sent.message_id], user_id=user_id
                )
            return

    tracks = res.tracks
    if not tracks:
        kb = (
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="📝 Найти по словам песни",
                            callback_data="lyr:hint",
                        )
                    ]
                ]
            )
            if not is_url
            else None
        )
        empty_text = (
            f"😔 По запросу <b>{html.escape(clean_query)}</b> ничего не найдено.\n"
            "Попробуйте написать иначе или найдите песню по строчке: <code>/lyrics строчка из песни</code>."
        )
        if status_msg is not None:
            await status_msg.edit_text(empty_text, reply_markup=kb)
        else:
            sent = await message.answer(empty_text, reply_markup=kb)
            await storage.track_cleanup_messages(
                message.chat.id, [message.message_id, sent.message_id], user_id=user_id
            )
        return

    # Run history recording + user settings lookup concurrently
    history_coro = (
        storage.record_search_query(user_id, res.effective_query)
        if (not is_url and res.effective_query)
        else asyncio.sleep(0)
    )
    _, user_cfg = await asyncio.gather(
        history_coro,
        storage.get_user_settings(user_id, TARGET_QUALITY),
    )

    # Single resolved track from a direct URL -> instant 1-tap delivery!
    if is_url and len(tracks) == 1 and not res.allow_batch and downloader is not None:
        track = tracks[0]
        await deliver_track(
            message=message,
            bot=message.bot,
            user_id=user_id,
            track=track,
            quality=TARGET_QUALITY,
            storage=storage,
            downloader=downloader,
            settings=settings,
            music_service=music_service,
            card_msg_id=status_msg.message_id if status_msg else None,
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

    header = _format_search_header(
        res.effective_query or clean_query,
        res.provider,
        len(tracks),
        page=0,
        page_size=settings.page_size,
        corrected_from=res.corrected_from,
        source_label=res.source_label,
        filter_mode=res.filter_mode,
    )
    kb = build_search_keyboard(
        sid=sid,
        tracks=tracks,
        page=0,
        page_size=settings.page_size,
        auto_clean=user_cfg.auto_clean,
        filter_mode=res.filter_mode,
        show_filters=not res.allow_batch,
        allow_batch=res.allow_batch,
    )

    if status_msg is not None:
        await status_msg.edit_text(header, reply_markup=kb)
    else:
        sent = await message.answer(header, reply_markup=kb)
        await storage.track_cleanup_messages(
            message.chat.id, [message.message_id, sent.message_id], user_id=user_id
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
        sent = await message.answer("Напишите название песни или исполнителя, например: <code>Кино Кукушка</code>")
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
    """Song recognition for incoming voice messages, video notes, or short audio clips."""
    user_id = message.from_user.id if message.from_user else 0
    if recognizer is None or not recognizer.enabled:
        return

    media = message.voice or message.video_note or message.audio
    if media is None:
        return

    if (getattr(media, "file_size", 0) or 0) > 15 * 1024 * 1024:
        sent = await message.answer("⚠️ Отправьте фрагмент до 15 МБ, чтобы я мог узнать песню.")
        await storage.track_cleanup_messages(
            message.chat.id, [message.message_id, sent.message_id], user_id=user_id
        )
        return

    status_msg = await message.answer("🎙 Слушаю фрагмент...")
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
            "🤷 Не удалось узнать песню по этому фрагменту.\n"
            "Попробуйте записать 5–10 секунд ближе к источнику звука без лишнего шума."
        )
        return

    # Start searching right away while updating the status card!
    search_task = asyncio.create_task(
        music_service.search(
            recognized.search_query, limit=min(settings.search_limit, 12)
        )
    )
    await status_msg.edit_text(
        f"🎯 <b>Песня найдена:</b>\n"
        f"🎵 <b>{html.escape(recognized.title)}</b>\n"
        f"👤 {html.escape(recognized.artist)}\n\n"
        "🔎 Загружаю варианты..."
    )

    tracks, provider = await search_task
    if not tracks:
        await status_msg.edit_text(
            f"🎯 Узнал песню: <b>{html.escape(recognized.artist)} — {html.escape(recognized.title)}</b>\n"
            "😔 К сожалению, этот трек сейчас недоступен для скачивания."
        )
        return

    user_cfg = await storage.get_user_settings(user_id, TARGET_QUALITY)
    sid = await storage.create_search_session(
        user_id=user_id,
        query=recognized.search_query,
        provider=provider,
        track_keys=[t.key for t in tracks],
        source_label=f"🎙 {recognized.artist} — {recognized.title}",
    )
    await status_msg.edit_text(
        _format_search_header(
            recognized.search_query,
            provider,
            len(tracks),
            page=0,
            page_size=settings.page_size,
            source_label=f"🎙 {recognized.artist} — {recognized.title}",
        ),
        reply_markup=build_search_keyboard(
            sid=sid,
            tracks=tracks,
            page=0,
            page_size=settings.page_size,
            auto_clean=user_cfg.auto_clean,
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

    tracks, user_cfg = await asyncio.gather(
        storage.get_tracks_by_keys(session.track_keys),
        storage.get_user_settings(callback.from_user.id, TARGET_QUALITY),
    )
    if not tracks:
        await callback.answer("Треки не найдены.", show_alert=True)
        return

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
            ),
            reply_markup=build_search_keyboard(
                sid=sid,
                tracks=tracks,
                page=page,
                page_size=settings.page_size,
                auto_clean=user_cfg.auto_clean,
                filter_mode=session.filter_mode,
                show_filters=not session.allow_batch,
                allow_batch=session.allow_batch,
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
        await callback.answer("Результаты поиска устарели.", show_alert=True)
        return

    if mode == session.filter_mode:
        await callback.answer()
        return

    await callback.answer("🔄 Обновляю список...")
    tracks, provider = await music_service.search(
        session.query, limit=settings.search_limit, filter_mode=mode
    )
    if not tracks:
        await callback.answer("По этому фильтру ничего не найдено.", show_alert=True)
        return

    _, user_cfg = await asyncio.gather(
        storage.update_search_session(sid, [t.key for t in tracks], mode),
        storage.get_user_settings(callback.from_user.id, TARGET_QUALITY),
    )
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
            ),
            reply_markup=build_search_keyboard(
                sid=sid,
                tracks=tracks,
                page=0,
                page_size=settings.page_size,
                auto_clean=user_cfg.auto_clean,
                filter_mode=mode,
                show_filters=not session.allow_batch,
                allow_batch=session.allow_batch,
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
    """Instant 1-tap track delivery at maximum available quality (no quality picker)."""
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
            "Результаты поиска устарели. Отправьте запрос заново.", show_alert=True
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

    if track.duration and track.duration > settings.max_duration_sec:
        await callback.answer(
            f"Трек слишком длинный (лимит {settings.max_duration_sec // 60} мин).",
            show_alert=True,
        )
        return

    await callback.answer("⬇️ Загружаю трек...")
    await deliver_track(
        message=callback.message,
        bot=callback.bot,
        user_id=callback.from_user.id,
        track=track,
        quality=TARGET_QUALITY,
        storage=storage,
        downloader=downloader,
        settings=settings,
        music_service=music_service,
        card_msg_id=getattr(callback.message, "message_id", None),
    )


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
        user_id, default_quality=TARGET_QUALITY
    )

    if kind == "s" and len(parts) == 4 and parts[3].isdigit():
        sid, page = parts[2], int(parts[3])
        session = await storage.get_search_session_full(sid)
        if session:
            tracks = await storage.get_tracks_by_keys(session.track_keys)
            if tracks:
                try:
                    await callback.message.edit_reply_markup(
                        reply_markup=build_search_keyboard(
                            sid=sid,
                            tracks=tracks,
                            page=page,
                            page_size=settings.page_size,
                            auto_clean=new_state,
                            filter_mode=session.filter_mode,
                            show_filters=not session.allow_batch,
                            allow_batch=session.allow_batch,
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
        await callback.answer("Результаты поиска устарели.", show_alert=True)
        return
    tracks = await storage.get_tracks_by_keys(session.track_keys)
    start = page * settings.page_size
    page_tracks = tracks[start : start + settings.page_size]
    if not page_tracks:
        await callback.answer("На странице нет треков.", show_alert=True)
        return

    await callback.answer(f"📦 Загружаю {len(page_tracks)} треков...")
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
    """Handle direct & legacy dl:<track_key>:<quality> callbacks in max available quality."""
    if not callback.message or not callback.data:
        await callback.answer()
        return

    parts = callback.data.split(":")
    if len(parts) < 2:
        await callback.answer("Некорректный запрос.", show_alert=True)
        return

    track_key = parts[1]
    track = await storage.get_track(track_key)
    if not track:
        await callback.answer(
            "Информация о треке устарела. Найдите его заново.", show_alert=True
        )
        return

    if track.duration and track.duration > settings.max_duration_sec:
        await callback.answer(
            f"Трек слишком длинный (лимит {settings.max_duration_sec // 60} мин).",
            show_alert=True,
        )
        return

    await callback.answer("⬇️ Загружаю трек...")

    await deliver_track(
        message=callback.message,
        bot=callback.bot,
        user_id=callback.from_user.id,
        track=track,
        quality=TARGET_QUALITY,
        storage=storage,
        downloader=downloader,
        settings=settings,
        music_service=music_service,
        card_msg_id=getattr(callback.message, "message_id", None),
    )
