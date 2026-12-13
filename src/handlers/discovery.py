"""Discovery handlers: Live Charts, Moods Radio, My Wave 2.0, Track Radio, Artist Catalog & Smart Lyrics."""

from __future__ import annotations

import html
import logging

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message

from src.config import Settings
from src.downloader import Downloader
from src.handlers.search import (
    _format_search_header,
    _prefetch_top_thumbnails,
    run_search_and_reply,
)
from src.keyboards import (
    build_charts_keyboard,
    build_lyrics_keyboard,
    build_moods_keyboard,
    build_search_keyboard,
)
from src.lyrics import LyricsService, format_synced_lyrics
from src.middlewares import PendingInputStore
from src.models import CHART_GENRE_MAP, TARGET_QUALITY, WAVE_MODE_KEYS, WAVE_MODES
from src.music_service import MusicService
from src.storage import Storage

LOGGER = logging.getLogger(__name__)

router = Router(name="discovery")


def _is_waiting_lyrics_query(
    message: Message, pending_inputs: PendingInputStore | None = None
) -> bool:
    if (
        not message.from_user
        or not message.text
        or message.text.startswith("/")
        or pending_inputs is None
    ):
        return False
    act = pending_inputs.peek(message.from_user.id)
    return act is not None and act.kind == "lyrics_search"


def _paginate_lyrics_text(plain: str, chunk_size: int = 3400) -> list[str]:
    text = plain.strip()
    if len(text) <= chunk_size:
        return [text]
    pages: list[str] = []
    lines = text.splitlines()
    buf: list[str] = []
    cur_len = 0
    for line in lines:
        if cur_len + len(line) + 1 > chunk_size and buf:
            pages.append("\n".join(buf))
            buf = [line]
            cur_len = len(line)
        else:
            buf.append(line)
            cur_len += len(line) + 1
    if buf:
        pages.append("\n".join(buf))
    return pages or [text[:chunk_size]]


# ------------------------------------------------------------ Charts (/charts)


async def _render_charts(
    target: Message,
    user_id: int,
    music_service: MusicService,
    storage: Storage,
    settings: Settings,
    kind: str = "top",
    genre_slug: str = "all",
    page: int = 0,
    edit: bool = False,
    downloader: Downloader | None = None,
) -> Message | None:
    tracks = await music_service.get_charts(
        kind=kind, genre_slug=genre_slug, limit=settings.search_limit
    )
    start = page * settings.page_size
    _prefetch_top_thumbnails(downloader, tracks[start : start + settings.page_size])

    kind_title = {
        "top": "🔥 Популярное сейчас",
        "trending": "🚀 Новинки и тренды",
        "bot": "🏆 Выбор слушателей",
    }.get(kind, "🔥 Чарты")
    genre_label = CHART_GENRE_MAP.get(genre_slug, ("🌍 Все", ""))[0]
    subtitle = f" · {genre_label}" if kind != "bot" else ""

    if not tracks:
        text = f"<b>{kind_title}{subtitle}</b>\n\n😔 Пока нет треков в этом разделе."
    else:
        text = (
            f"<b>{kind_title}{subtitle}</b>\n"
            f"Треков: <b>{len(tracks)}</b> · Нажмите на трек, чтобы скачать:"
        )

    kb = build_charts_keyboard(
        tracks=tracks,
        kind=kind,
        genre_slug=genre_slug,
        page=page,
        page_size=settings.page_size,
    )
    if edit:
        try:
            await target.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass
        return target
    return await target.answer(text, reply_markup=kb)


@router.message(Command("charts", "top"))
async def cmd_charts(
    message: Message,
    music_service: MusicService,
    storage: Storage,
    settings: Settings,
    downloader: Downloader | None = None,
) -> None:
    user_id = message.from_user.id if message.from_user else 0
    loading = await message.answer("🔥 Загружаю актуальные чарты...")
    await storage.track_cleanup_messages(
        message.chat.id, [message.message_id, loading.message_id], user_id=user_id
    )
    await _render_charts(
        loading,
        user_id,
        music_service,
        storage,
        settings,
        kind="top",
        genre_slug="all",
        page=0,
        edit=True,
        downloader=downloader,
    )


@router.callback_query(F.data == "hub:ch")
async def cb_hub_charts(
    callback: CallbackQuery,
    music_service: MusicService,
    storage: Storage,
    settings: Settings,
    downloader: Downloader | None = None,
) -> None:
    if not callback.message:
        await callback.answer()
        return
    await callback.answer("🔥 Загружаю чарты...")
    await _render_charts(
        callback.message,
        callback.from_user.id,
        music_service,
        storage,
        settings,
        kind="top",
        genre_slug="all",
        page=0,
        edit=True,
        downloader=downloader,
    )


@router.callback_query(F.data.startswith("ch:"))
async def cb_charts_nav(
    callback: CallbackQuery,
    music_service: MusicService,
    storage: Storage,
    settings: Settings,
    downloader: Downloader | None = None,
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) != 4 or not parts[3].isdigit():
        await callback.answer()
        return
    kind, genre_slug, page = parts[1], parts[2], int(parts[3])
    await callback.answer()
    await _render_charts(
        callback.message,
        callback.from_user.id,
        music_service,
        storage,
        settings,
        kind=kind,
        genre_slug=genre_slug,
        page=page,
        edit=True,
        downloader=downloader,
    )


# ------------------------------------------------------------ Shared Collection Renderer


async def _open_track_collection_session(
    target: Message,
    user_id: int,
    title: str,
    tracks: list,
    storage: Storage,
    settings: Settings,
    *,
    edit: bool = False,
    wave_mode: str | None = None,
    mood_slug: str | None = None,
    downloader: Downloader | None = None,
) -> Message | None:
    if not tracks:
        msg = "😔 Не удалось подобрать треки. Попробуйте позже."
        if edit:
            try:
                await target.edit_text(msg)
            except TelegramBadRequest:
                pass
            return target
        return await target.answer(msg)

    _prefetch_top_thumbnails(downloader, tracks)
    user_cfg = await storage.get_user_settings(user_id, TARGET_QUALITY)
    sid = await storage.create_search_session(
        user_id=user_id,
        query=title,
        provider="soundcloud",
        track_keys=[t.key for t in tracks],
        allow_batch=True,
        source_label=title,
    )
    text = _format_search_header(
        title,
        "soundcloud",
        len(tracks),
        page=0,
        page_size=settings.page_size,
        source_label=title,
    )
    kb = build_search_keyboard(
        sid=sid,
        tracks=tracks,
        page=0,
        page_size=settings.page_size,
        auto_clean=user_cfg.auto_clean,
        show_filters=False,
        allow_batch=True,
        wave_mode=wave_mode,
        mood_slug=mood_slug,
    )
    if edit:
        try:
            await target.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass
        return target
    return await target.answer(text, reply_markup=kb)


# ------------------------------------------------------------ Moods & Vibes (/mood)


@router.message(Command("mood", "moods"))
async def cmd_moods(message: Message, storage: Storage) -> None:
    user_id = message.from_user.id if message.from_user else 0
    sent = await message.answer(
        "🎭 <b>Музыка под настроение</b>\n\nВыберите атмосферу — соберу свежую подборку:",
        reply_markup=build_moods_keyboard(),
    )
    await storage.track_cleanup_messages(
        message.chat.id, [message.message_id, sent.message_id], user_id=user_id
    )


@router.callback_query(F.data == "hub:mood")
async def cb_hub_moods(callback: CallbackQuery) -> None:
    if not callback.message:
        await callback.answer()
        return
    try:
        await callback.message.edit_text(
            "🎭 <b>Музыка под настроение</b>\n\nВыберите атмосферу — соберу свежую подборку:",
            reply_markup=build_moods_keyboard(),
        )
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.callback_query(F.data.startswith("mood:"))
async def cb_select_mood(
    callback: CallbackQuery,
    music_service: MusicService,
    storage: Storage,
    settings: Settings,
    downloader: Downloader | None = None,
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) != 3:
        await callback.answer()
        return
    action, mood_slug = parts[1], parts[2]
    refresh = action == "ref"
    await callback.answer("🎭 Собираю микс...")
    label, tracks = await music_service.build_mood_mix(
        mood_slug, limit=settings.search_limit, refresh=refresh
    )
    await _open_track_collection_session(
        callback.message,
        callback.from_user.id,
        f"🎭 Настроение: {label}",
        tracks,
        storage,
        settings,
        edit=True,
        mood_slug=mood_slug,
        downloader=downloader,
    )


# ------------------------------------------------------------ My Wave 2.0 (/wave)


def _wave_title(mode: str) -> str:
    label = dict(WAVE_MODES).get(mode, "🌊 По вкусу")
    return f"🌊 Моя Волна · {label}"


@router.message(Command("wave"))
async def cmd_my_wave(
    message: Message,
    music_service: MusicService,
    storage: Storage,
    settings: Settings,
    downloader: Downloader | None = None,
) -> None:
    user_id = message.from_user.id if message.from_user else 0
    status = await message.answer("🌊 Собираю «Мою Волну» по вашему вкусу...")
    await storage.track_cleanup_messages(
        message.chat.id, [message.message_id, status.message_id], user_id=user_id
    )
    tracks = await music_service.build_my_wave(
        user_id, limit=settings.search_limit, mode="taste"
    )
    await _open_track_collection_session(
        status,
        user_id,
        _wave_title("taste"),
        tracks,
        storage,
        settings,
        edit=True,
        wave_mode="taste",
        downloader=downloader,
    )


@router.callback_query(F.data == "hub:wave")
async def cb_hub_wave(
    callback: CallbackQuery,
    music_service: MusicService,
    storage: Storage,
    settings: Settings,
    downloader: Downloader | None = None,
) -> None:
    if not callback.message:
        await callback.answer()
        return
    await callback.answer("🌊 Настраиваю Мою Волну...")
    tracks = await music_service.build_my_wave(
        callback.from_user.id, limit=settings.search_limit, mode="taste"
    )
    await _open_track_collection_session(
        callback.message,
        callback.from_user.id,
        _wave_title("taste"),
        tracks,
        storage,
        settings,
        edit=True,
        wave_mode="taste",
        downloader=downloader,
    )


@router.callback_query(F.data.startswith("wav:"))
async def cb_wave_mode(
    callback: CallbackQuery,
    music_service: MusicService,
    storage: Storage,
    settings: Settings,
    downloader: Downloader | None = None,
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    mode = callback.data.split(":", 1)[1]
    if mode not in WAVE_MODE_KEYS:
        mode = "taste"
    await callback.answer("🌊 Обновляю волну...")
    tracks = await music_service.build_my_wave(
        callback.from_user.id, limit=settings.search_limit, mode=mode
    )
    await _open_track_collection_session(
        callback.message,
        callback.from_user.id,
        _wave_title(mode),
        tracks,
        storage,
        settings,
        edit=True,
        wave_mode=mode,
        downloader=downloader,
    )


# ------------------------------------------------------------ Track Radio & Artist


@router.callback_query(F.data.startswith("sim:"))
async def cb_similar_tracks(
    callback: CallbackQuery,
    music_service: MusicService,
    storage: Storage,
    settings: Settings,
    downloader: Downloader | None = None,
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    track_key = callback.data.split(":", 1)[1]
    track = await storage.get_track(track_key)
    if not track:
        await callback.answer("Трек не найден.", show_alert=True)
        return
    await callback.answer("📻 Подбираю похожие треки...")
    status = await callback.message.answer(
        f"📻 Ищу похожие на <b>{html.escape(track.display_name)}</b>..."
    )
    await storage.track_cleanup_messages(
        callback.message.chat.id, [status.message_id], user_id=callback.from_user.id
    )
    similar = await music_service.get_similar_tracks(track, limit=settings.search_limit)
    await _open_track_collection_session(
        status,
        callback.from_user.id,
        f"📻 Похожие на: {track.display_name}",
        similar,
        storage,
        settings,
        edit=True,
        downloader=downloader,
    )


@router.callback_query(F.data.startswith("art:"))
async def cb_artist_tracks(
    callback: CallbackQuery,
    music_service: MusicService,
    storage: Storage,
    settings: Settings,
    downloader: Downloader | None = None,
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    track_key = callback.data.split(":", 1)[1]
    track = await storage.get_track(track_key)
    if not track:
        await callback.answer("Трек не найден.", show_alert=True)
        return
    await callback.answer(f"👤 Треки: {track.artist}")
    status = await callback.message.answer(
        f"👤 Загружаю треки исполнителя <b>{html.escape(track.artist)}</b>..."
    )
    await storage.track_cleanup_messages(
        callback.message.chat.id, [status.message_id], user_id=callback.from_user.id
    )
    artist_tracks = await music_service.get_artist_tracks(
        track, limit=settings.search_limit
    )
    await _open_track_collection_session(
        status,
        callback.from_user.id,
        f"👤 Исполнитель: {track.artist}",
        artist_tracks,
        storage,
        settings,
        edit=True,
        downloader=downloader,
    )


# ------------------------------------------------------------ Lyrics & Search-by-Lyrics


async def _render_lyrics_page(
    target: Message,
    track_key: str,
    title: str,
    artist: str,
    plain_lyrics: str,
    page: int = 0,
    edit: bool = False,
    synced_lyrics: str | None = None,
    synced_mode: bool = False,
) -> Message | None:
    has_synced = bool(synced_lyrics)
    use_synced = synced_mode and has_synced and synced_lyrics is not None
    text_body = format_synced_lyrics(synced_lyrics) if use_synced else plain_lyrics
    if not text_body:
        text_body = plain_lyrics
        use_synced = False

    pages = _paginate_lyrics_text(text_body)
    safe_page = max(0, min(page, len(pages) - 1))
    mode_tag = " · ⏱ Таймкоды" if use_synced else ""
    header = f"📝 <b>{html.escape(artist)} — {html.escape(title)}</b>{mode_tag}"
    if len(pages) > 1:
        header += f" <i>(стр. {safe_page + 1}/{len(pages)})</i>"
    body = f"{header}\n\n{html.escape(pages[safe_page])}"
    kb = build_lyrics_keyboard(
        track_key,
        safe_page,
        len(pages),
        has_synced=has_synced,
        synced_mode=use_synced,
    )
    if edit:
        try:
            await target.edit_text(body, reply_markup=kb)
        except TelegramBadRequest:
            pass
        return target
    return await target.answer(body, reply_markup=kb)


@router.callback_query(F.data == "lyr:ask")
async def cb_lyrics_ask(
    callback: CallbackQuery,
    storage: Storage,
    pending_inputs: PendingInputStore,
) -> None:
    if not callback.message:
        await callback.answer()
        return
    pending_inputs.set(callback.from_user.id, "lyrics_search")
    sent = await callback.message.answer(
        "📝 <b>Поиск песни по словам</b>\n\n"
        "Напишите строчку из песни, которую помните — я найду её название и варианты для скачивания.\n"
        "<i>Для отмены отправьте /cancel.</i>"
    )
    await storage.track_cleanup_messages(
        callback.message.chat.id, [sent.message_id], user_id=callback.from_user.id
    )
    await callback.answer()


@router.callback_query(F.data == "lyr:hint")
async def cb_lyrics_hint(callback: CallbackQuery) -> None:
    await callback.answer(
        "Напишите: /lyrics строчка из песни — и я найду её название!",
        show_alert=True,
    )


@router.callback_query(F.data.startswith("lyr:p:"))
async def cb_lyrics_paginate(
    callback: CallbackQuery,
    storage: Storage,
    lyrics_service: LyricsService,
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) not in (4, 5) or not parts[3].isdigit():
        await callback.answer()
        return
    track_key, page = parts[2], int(parts[3])
    synced_mode = len(parts) == 5 and parts[4] == "1"
    track = await storage.get_track(track_key)
    if not track:
        await callback.answer("Трек не найден.", show_alert=True)
        return
    lyr = await lyrics_service.get_lyrics(track.artist, track.title, track.duration)
    if not lyr:
        await callback.answer("Текст не найден.", show_alert=True)
        return
    await _render_lyrics_page(
        callback.message,
        track_key,
        lyr.track_name or track.title,
        lyr.artist_name or track.artist,
        lyr.plain_lyrics,
        page=page,
        edit=True,
        synced_lyrics=lyr.synced_lyrics,
        synced_mode=synced_mode,
    )
    await callback.answer()


@router.callback_query(F.data.startswith("lyr:"))
async def cb_show_lyrics(
    callback: CallbackQuery,
    storage: Storage,
    lyrics_service: LyricsService,
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    track_key = callback.data.split(":", 1)[1]
    if track_key in {"hint", "ask"} or track_key.startswith("p:"):
        return
    track = await storage.get_track(track_key)
    if not track:
        await callback.answer("Трек не найден.", show_alert=True)
        return
    await callback.answer("📝 Ищу текст песни...")
    lyr = await lyrics_service.get_lyrics(track.artist, track.title, track.duration)
    if not lyr:
        await callback.message.answer(
            f"😔 Текст для <b>{html.escape(track.display_name)}</b> пока не найден.",
            reply_markup=build_lyrics_keyboard(track_key, 0, 1),
        )
        return
    sent = await _render_lyrics_page(
        callback.message,
        track_key,
        lyr.track_name or track.title,
        lyr.artist_name or track.artist,
        lyr.plain_lyrics,
        page=0,
        edit=False,
        synced_lyrics=lyr.synced_lyrics,
        synced_mode=False,
    )
    if sent:
        await storage.track_cleanup_messages(
            callback.message.chat.id, [sent.message_id], user_id=callback.from_user.id
        )


async def _run_lyrics_snippet_search(
    message: Message,
    snippet: str,
    user_id: int,
    lyrics_service: LyricsService,
    music_service: MusicService,
    storage: Storage,
    settings: Settings,
    downloader: Downloader | None = None,
) -> None:
    status = await message.answer(
        f"📝 Ищу песню по строчке: <i>«{html.escape(snippet)}»</i>..."
    )
    await storage.track_cleanup_messages(
        message.chat.id, [message.message_id, status.message_id], user_id=user_id
    )

    matches = await lyrics_service.find_songs_by_lyrics(snippet, limit=3)
    if not matches:
        await status.edit_text(
            "😔 Не удалось определить песню по этой строчке. Пробую обычный поиск..."
        )
        await run_search_and_reply(
            message,
            snippet,
            user_id,
            music_service,
            storage,
            settings,
            downloader=downloader,
        )
        return

    best_artist, best_title = matches[0]
    found_query = f"{best_artist} {best_title}"
    tracks, provider = await music_service.search(
        found_query, limit=min(settings.search_limit, 12)
    )
    if not tracks:
        await status.edit_text(
            f"🎯 Найдена песня: <b>{html.escape(best_artist)} — {html.escape(best_title)}</b>,\n"
            "но сам трек пока недоступен для скачивания."
        )
        return

    _prefetch_top_thumbnails(downloader, tracks)
    user_cfg = await storage.get_user_settings(user_id, TARGET_QUALITY)
    sid = await storage.create_search_session(
        user_id=user_id,
        query=found_query,
        provider=provider,
        track_keys=[t.key for t in tracks],
        source_label=f"📝 По словам: {best_artist} — {best_title}",
    )
    await status.edit_text(
        _format_search_header(
            found_query,
            provider,
            len(tracks),
            page=0,
            page_size=settings.page_size,
            source_label=f"📝 По словам: {best_artist} — {best_title}",
        ),
        reply_markup=build_search_keyboard(
            sid=sid,
            tracks=tracks,
            page=0,
            page_size=settings.page_size,
            auto_clean=user_cfg.auto_clean,
        ),
    )


@router.message(_is_waiting_lyrics_query)
async def on_lyrics_query_input(
    message: Message,
    lyrics_service: LyricsService,
    music_service: MusicService,
    storage: Storage,
    settings: Settings,
    pending_inputs: PendingInputStore,
    downloader: Downloader | None = None,
) -> None:
    user_id = message.from_user.id if message.from_user else 0
    act = pending_inputs.pop(user_id)
    if act is None or not message.text:
        return
    snippet = " ".join(message.text.strip().split())
    if len(snippet) < 3:
        pending_inputs.set(user_id, "lyrics_search")
        sent = await message.answer("⚠️ Введите хотя бы 3 символа строчки из песни (или /cancel).")
        await storage.track_cleanup_messages(
            message.chat.id, [message.message_id, sent.message_id], user_id=user_id
        )
        return
    await _run_lyrics_snippet_search(
        message,
        snippet,
        user_id,
        lyrics_service,
        music_service,
        storage,
        settings,
        downloader=downloader,
    )


@router.message(Command("lyrics"))
async def cmd_search_by_lyrics(
    message: Message,
    command: CommandObject,
    lyrics_service: LyricsService,
    music_service: MusicService,
    storage: Storage,
    settings: Settings,
    pending_inputs: PendingInputStore | None = None,
    downloader: Downloader | None = None,
) -> None:
    user_id = message.from_user.id if message.from_user else 0
    snippet = (command.args or "").strip()
    if len(snippet) < 3:
        if pending_inputs is not None and user_id:
            pending_inputs.set(user_id, "lyrics_search")
        sent = await message.answer(
            "📝 <b>Поиск песни по строчке из текста</b>\n"
            "Просто отправьте строчку в следующем сообщении, например:\n"
            "<code>кто пойдет по следу одинокому</code>"
        )
        await storage.track_cleanup_messages(
            message.chat.id, [message.message_id, sent.message_id], user_id=user_id
        )
        return

    await _run_lyrics_snippet_search(
        message,
        snippet,
        user_id,
        lyrics_service,
        music_service,
        storage,
        settings,
        downloader=downloader,
    )
