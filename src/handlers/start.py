"""Start, help, quality, and auto-clean settings handlers."""

from __future__ import annotations

import html

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, Message

from src.config import Settings
from src.downloader import Downloader
from src.keyboards import (
    build_quality_settings_keyboard,
    build_track_quality_keyboard,
)
from src.models import ALLOWED_QUALITIES, PROVIDER_LABELS, format_duration
from src.storage import Storage

router = Router(name="start")


def format_track_card(track, default_quality: int, cached_qualities: set[int]) -> str:
    provider_name = PROVIDER_LABELS.get(track.provider, track.provider)
    lines = [
        f"🎵 <b>{html.escape(track.title)}</b>",
        f"👤 {html.escape(track.artist)}",
        f"⏱ {format_duration(track.duration)} · 📡 {html.escape(provider_name)}",
    ]
    if track.album:
        lines.append(f"💿 {html.escape(track.album)}")
    lines.append("")
    lines.append(
        f"Выберите качество (по умолчанию: <b>{default_quality} kbps ★</b>"
        + (", <b>✓</b> — уже в кэше, мгновенно" if cached_qualities else "")
        + "):"
    )
    return "\n".join(lines)


def _format_settings_text(quality: int, auto_clean: bool) -> str:
    clean_state = "ВКЛ (остаётся только музыка)" if auto_clean else "ВЫКЛ"
    return (
        f"🎛 <b>Качество по умолчанию:</b> {quality} kbps\n"
        f"🧹 <b>Чистый чат:</b> {clean_state}\n\n"
        "Выберите битрейт по умолчанию или переключите автоудаление лишних сообщений:"
    )


@router.message(CommandStart())
async def cmd_start(
    message: Message,
    command: CommandObject,
    storage: Storage,
    settings: Settings,
    downloader: Downloader | None = None,
    bot_username: str | None = None,
) -> None:
    user_id = message.from_user.id if message.from_user else 0
    payload = (command.args or "").strip()

    if payload.startswith("dl_"):
        track_key = payload[3:].strip()
        track = await storage.get_track(track_key)
        if track:
            default_q = await storage.get_user_quality(
                user_id, settings.default_quality
            )
            auto_clean = await storage.get_user_auto_clean(user_id)
            cached = await storage.get_cached_qualities_for_track(track)
            if downloader is not None:
                downloader.prefetch_thumbnail(track)
            sent = await message.answer(
                format_track_card(track, default_q, cached),
                reply_markup=build_track_quality_keyboard(
                    track_key=track.key,
                    default_quality=default_q,
                    cached_qualities=cached,
                    auto_clean=auto_clean,
                ),
            )
            await storage.track_cleanup_messages(
                message.chat.id, [message.message_id, sent.message_id]
            )
            return

    if not bot_username:
        me = await message.bot.get_me()
        bot_username = me.username or "music_bot"
    bot_username = html.escape(bot_username)
    default_q = await storage.get_user_quality(user_id, settings.default_quality)
    auto_clean = await storage.get_user_auto_clean(user_id)
    clean_text = "включён" if auto_clean else "выключен"

    text = (
        "🎧 <b>Привет! Я бот для поиска и скачивания музыки.</b>\n\n"
        "Просто напиши мне:\n"
        "• Название песни: <code>Кукушка</code>\n"
        "• Автора: <code>Кино</code>\n"
        "• Или сразу вместе: <code>Кукушка Кино</code>\n\n"
        f"🎛 Качество по умолчанию: <b>{default_q} kbps</b> (можно менять перед каждым скачиванием или в /settings).\n"
        f"🧹 Режим «Чистый чат» <b>{clean_text}</b> — после загрузки музыки лишние сообщения удаляются (/clean).\n\n"
        f"⚡ Также работает inline-режим в любом чате: набери <code>@{bot_username} название</code>."
    )
    sent = await message.answer(text)
    await storage.track_cleanup_messages(
        message.chat.id, [message.message_id, sent.message_id]
    )


@router.message(Command("help"))
async def cmd_help(
    message: Message, storage: Storage, bot_username: str | None = None
) -> None:
    if not bot_username:
        me = await message.bot.get_me()
        bot_username = me.username or "music_bot"
    bot_username = html.escape(bot_username)
    text = (
        "📖 <b>Как пользоваться ботом:</b>\n\n"
        "1. Отправь текстом название трека, исполнителя или связку <code>[название] [автор]</code>.\n"
        "2. Выбери нужный трек из списка SoundCloud (можно листать страницы ⬅️/➡️).\n"
        "3. Выбери качество: <b>128</b>, <b>192</b> или <b>320 kbps</b>.\n\n"
        "<b>Команды:</b>\n"
        "• /search &lt;запрос&gt; — поиск трека\n"
        "• /quality или /settings — качество по умолчанию и «Чистый чат»\n"
        "• /clean — быстро включить/отключить автоудаление лишних сообщений\n"
        f"• <code>@{bot_username} запрос</code> — поиск прямо в любом чате (inline)"
    )
    sent = await message.answer(text)
    await storage.track_cleanup_messages(
        message.chat.id, [message.message_id, sent.message_id]
    )


@router.message(Command("quality", "settings"))
async def cmd_quality(
    message: Message, storage: Storage, settings: Settings
) -> None:
    user_id = message.from_user.id if message.from_user else 0
    current_q = await storage.get_user_quality(user_id, settings.default_quality)
    auto_clean = await storage.get_user_auto_clean(user_id)
    sent = await message.answer(
        _format_settings_text(current_q, auto_clean),
        reply_markup=build_quality_settings_keyboard(
            current_q, auto_clean=auto_clean
        ),
    )
    await storage.track_cleanup_messages(
        message.chat.id, [message.message_id, sent.message_id]
    )


@router.message(Command("clean"))
async def cmd_clean(
    message: Message, storage: Storage, settings: Settings
) -> None:
    user_id = message.from_user.id if message.from_user else 0
    current_q = await storage.get_user_quality(user_id, settings.default_quality)
    new_state = await storage.toggle_user_auto_clean(
        user_id, default_quality=settings.default_quality
    )
    sent = await message.answer(
        _format_settings_text(current_q, new_state),
        reply_markup=build_quality_settings_keyboard(
            current_q, auto_clean=new_state
        ),
    )
    await storage.track_cleanup_messages(
        message.chat.id, [message.message_id, sent.message_id]
    )


@router.callback_query(F.data.startswith("qmenu"))
async def cb_quality_menu(
    callback: CallbackQuery, storage: Storage, settings: Settings
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    parts = callback.data.split(":")
    sid = parts[1] if len(parts) >= 3 else None
    page = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 0

    user_id = callback.from_user.id
    current_q = await storage.get_user_quality(user_id, settings.default_quality)
    auto_clean = await storage.get_user_auto_clean(user_id)
    try:
        await callback.message.edit_text(
            _format_settings_text(current_q, auto_clean),
            reply_markup=build_quality_settings_keyboard(
                current_q, sid=sid, page=page, auto_clean=auto_clean
            ),
        )
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.callback_query(F.data.startswith("sq:"))
async def cb_set_quality(
    callback: CallbackQuery, storage: Storage
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) < 2 or not parts[1].isdigit():
        await callback.answer("Некорректное значение", show_alert=True)
        return

    quality = int(parts[1])
    if quality not in ALLOWED_QUALITIES:
        await callback.answer("Неподдерживаемое качество", show_alert=True)
        return

    sid = parts[2] if len(parts) >= 4 else None
    page = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0

    await storage.set_user_quality(callback.from_user.id, quality)
    auto_clean = await storage.get_user_auto_clean(callback.from_user.id)
    try:
        await callback.message.edit_text(
            _format_settings_text(quality, auto_clean),
            reply_markup=build_quality_settings_keyboard(
                quality, sid=sid, page=page, auto_clean=auto_clean
            ),
        )
    except TelegramBadRequest:
        pass
    await callback.answer(f"Установлено {quality} kbps")


@router.callback_query(F.data.startswith("tc:q"))
async def cb_toggle_clean_in_settings(
    callback: CallbackQuery, storage: Storage, settings: Settings
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    parts = callback.data.split(":")
    sid = parts[2] if len(parts) >= 4 else None
    page = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0

    user_id = callback.from_user.id
    current_q = await storage.get_user_quality(user_id, settings.default_quality)
    new_state = await storage.toggle_user_auto_clean(
        user_id, default_quality=settings.default_quality
    )
    try:
        await callback.message.edit_text(
            _format_settings_text(current_q, new_state),
            reply_markup=build_quality_settings_keyboard(
                current_q, sid=sid, page=page, auto_clean=new_state
            ),
        )
    except TelegramBadRequest:
        pass
    await callback.answer(
        "🧹 Чистый чат включён" if new_state else "🧹 Чистый чат отключён"
    )


@router.callback_query(F.data == "noop")
async def cb_noop(callback: CallbackQuery) -> None:
    await callback.answer()
