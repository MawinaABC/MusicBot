"""Start hub, deep links, help, settings, library export/import, and utility callbacks."""

from __future__ import annotations

import html
import json
import logging

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from src.config import Settings
from src.downloader import Downloader
from src.handlers.delivery import cleanup_chat_messages
from src.keyboards import (
    build_main_hub_keyboard,
    build_playlist_detail_keyboard,
    build_quality_settings_keyboard,
    build_track_quality_keyboard,
)
from src.middlewares import PendingInputStore
from src.models import (
    ALLOWED_QUALITIES,
    PROVIDER_LABELS,
    Track,
    UserSettings,
    format_compact_count,
    format_duration,
)
from src.storage import Storage

LOGGER = logging.getLogger(__name__)

router = Router(name="start")


def format_track_card(
    track: Track, default_quality: int, cached_qualities: set[int]
) -> str:
    provider_name = PROVIDER_LABELS.get(track.provider, track.provider)
    meta_parts = [f"⏱ {format_duration(track.duration)}", f"📡 {html.escape(provider_name)}"]
    if track.play_count > 0:
        meta_parts.append(f"▶️ {format_compact_count(track.play_count)}")
    if track.genre:
        meta_parts.append(f"🏷 {html.escape(track.genre)}")

    lines = [
        f"🎵 <b>{html.escape(track.title)}</b>",
        f"👤 {html.escape(track.artist)}",
        " · ".join(meta_parts),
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


def format_settings_text(user_cfg: UserSettings) -> str:
    clean_state = "ВКЛ (в чате остаётся только музыка)" if user_cfg.auto_clean else "ВЫКЛ"
    qd_state = "ВКЛ (тап по треку = сразу загрузка)" if user_cfg.quick_download else "ВЫКЛ (карточка выбора качества)"
    ab_state = "ВКЛ (❤️ · Плейлист · Похожие · Текст · FX)" if user_cfg.show_track_actions else "ВЫКЛ"
    return (
        "⚙️ <b>Настройки MusicBot 2.0</b>\n\n"
        f"🎛 <b>Качество по умолчанию:</b> {user_cfg.quality} kbps\n"
        f"⚡ <b>Скачивание в 1 клик:</b> {qd_state}\n"
        f"🎛 <b>Кнопки под треками:</b> {ab_state}\n"
        f"🧹 <b>Чистый чат:</b> {clean_state}\n\n"
        "Настройте параметры кнопками ниже:"
    )


def format_hub_text(bot_username: str, user_cfg: UserSettings) -> str:
    safe_user = html.escape(bot_username or "music_bot")
    mode_txt = "⚡ В 1 клик" if user_cfg.quick_download else "🎛 Выбор качества"
    clean_txt = "ВКЛ" if user_cfg.auto_clean else "ВЫКЛ"
    return (
        "🎧 <b>MusicBot 2.0 — твой музыкальный центр в Telegram</b>\n\n"
        "Просто отправь мне:\n"
        "• 🔎 <b>Название или артиста</b> (исправлю даже раскладку `rbyj` → `Кино`)\n"
        "• 🔗 <b>Ссылку</b> из SoundCloud (включая плейлисты), Spotify, YouTube, Apple или Яндекс Музыки\n"
        "• 🎙 <b>Голосовое или видеокружочек</b> — распознаю песню (Shazam)\n"
        "• 📝 <b>/lyrics &lt;строчка&gt;</b> — найду песню по строчке текста\n\n"
        f"⚙️ Сейчас: <b>{user_cfg.quality} kbps</b> · {mode_txt} · 🧹 Чистый чат: <b>{clean_txt}</b>\n"
        f"⚡ В любом чате: <code>@{safe_user} название</code> или <code>@{safe_user} fav</code>"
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

    # Deep-link: single track card (?start=dl_<track_key>)
    if payload.startswith("dl_"):
        track_key = payload[3:].strip()
        track = await storage.get_track(track_key)
        if track:
            user_cfg = await storage.get_user_settings(user_id, settings.default_quality)
            cached = await storage.get_cached_qualities_for_track(track)
            is_fav = await storage.is_favorite(user_id, track.key)
            if downloader is not None:
                downloader.prefetch_thumbnail(track)
            sent = await message.answer(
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
            await storage.track_cleanup_messages(
                message.chat.id, [message.message_id, sent.message_id], user_id=user_id
            )
            return

    # Deep-link: shared playlist (?start=pl_<share_code>)
    if payload.startswith("pl_"):
        share_code = payload[3:].strip()
        pl = await storage.get_playlist_by_share_code(share_code)
        if pl:
            tracks = await storage.get_playlist_tracks(pl.id)
            user_cfg = await storage.get_user_settings(user_id, settings.default_quality)
            cached_map = await storage.get_any_cached_audio_batch(tracks, user_cfg.quality)
            is_owner = pl.user_id == user_id
            header = (
                f"📂 <b>Плейлист: {html.escape(pl.name)}</b>\n"
                f"Треков: <b>{len(tracks)}</b>"
                + ("" if is_owner else "\n<i>Нажмите «💾 Сохранить себе», чтобы скопировать в свою библиотеку.</i>")
            )
            sent = await message.answer(
                header,
                reply_markup=build_playlist_detail_keyboard(
                    playlist=pl,
                    tracks=tracks,
                    page=0,
                    is_owner=is_owner,
                    page_size=settings.page_size,
                    cached_keys=set(cached_map.keys()),
                ),
            )
            await storage.track_cleanup_messages(
                message.chat.id, [message.message_id, sent.message_id], user_id=user_id
            )
            return

    if not bot_username:
        me = await message.bot.get_me()
        bot_username = me.username or "music_bot"
    user_cfg = await storage.get_user_settings(user_id, settings.default_quality)

    sent = await message.answer(
        format_hub_text(bot_username, user_cfg),
        reply_markup=build_main_hub_keyboard(),
    )
    await storage.track_cleanup_messages(
        message.chat.id, [message.message_id, sent.message_id], user_id=user_id
    )


@router.message(Command("menu"))
async def cmd_menu(
    message: Message,
    storage: Storage,
    settings: Settings,
    bot_username: str | None = None,
) -> None:
    user_id = message.from_user.id if message.from_user else 0
    if not bot_username:
        me = await message.bot.get_me()
        bot_username = me.username or "music_bot"
    user_cfg = await storage.get_user_settings(user_id, settings.default_quality)
    sent = await message.answer(
        format_hub_text(bot_username, user_cfg),
        reply_markup=build_main_hub_keyboard(),
    )
    await storage.track_cleanup_messages(
        message.chat.id, [message.message_id, sent.message_id], user_id=user_id
    )


@router.message(Command("help"))
async def cmd_help(
    message: Message, storage: Storage, bot_username: str | None = None
) -> None:
    user_id = message.from_user.id if message.from_user else 0
    if not bot_username:
        me = await message.bot.get_me()
        bot_username = me.username or "music_bot"
    bot_username = html.escape(bot_username)
    text = (
        "📖 <b>Возможности MusicBot 2.0:</b>\n\n"
        "<b>🔎 Поиск и ссылки:</b>\n"
        "• Пишите название, автора или оба вместе — бот автоматически чистит ремиксы, петли и DRM.\n"
        "• Автоисправление раскладки (<code>rbyj</code> → <code>Кино</code>) и фильтры (Оригиналы / Ремиксы / Slowed / Сеты).\n"
        "• Вставьте ссылку SoundCloud (трек, плейлист, артист), Spotify, YouTube, Apple Music или Яндекс Музыки.\n"
        "• Отправьте <b>голосовое / видеокружочек</b> — встроенный Shazam найдёт песню.\n\n"
        "<b>🎚 Под каждым отправленным треком:</b>\n"
        "<code>❤️</code> Избранное · <code>➕ Плейлист</code> · <code>📻 Похожие</code> · <code>📝 Текст</code> · <code>🎚 FX</code> (Slowed+Reverb, Nightcore, Bass Boost, 8D, Голосовое, Обрезка рингтона)\n\n"
        "<b>Команды:</b>\n"
        "• /menu — главное меню\n"
        "• /search &lt;запрос&gt; — поиск треков\n"
        "• /lyrics &lt;строчка&gt; — найти песню по тексту\n"
        "• /fav — ❤️ Избранное\n"
        "• /playlists — 📂 Плейлисты (с шарингом по ссылке)\n"
        "• /charts — 🔥 Чарты и тренды\n"
        "• /wave — 🌊 Моя Волна (рекомендации по вкусу)\n"
        "• /history — 🕘 История треков и запросов\n"
        "• /stats — 📊 Личная статистика\n"
        "• /settings (/quality) — качество, режим «В 1 клик» и «Чистый чат»\n"
        "• /clean — быстро переключить «Чистый чат»\n"
        "• /export и /import — JSON-бэкап библиотеки\n"
        f"• <code>@{bot_username} запрос</code> / <code>@{bot_username} fav</code> — inline в любом чате"
    )
    sent = await message.answer(text)
    await storage.track_cleanup_messages(
        message.chat.id, [message.message_id, sent.message_id], user_id=user_id
    )


@router.message(Command("cancel"))
async def cmd_cancel(
    message: Message,
    pending_inputs: PendingInputStore | None = None,
) -> None:
    user_id = message.from_user.id if message.from_user else 0
    if pending_inputs is not None:
        pending_inputs.clear(user_id)
    await message.answer("✅ Действие отменено.")


@router.message(Command("quality", "settings"))
async def cmd_quality(
    message: Message, storage: Storage, settings: Settings
) -> None:
    user_id = message.from_user.id if message.from_user else 0
    user_cfg = await storage.get_user_settings(user_id, settings.default_quality)
    sent = await message.answer(
        format_settings_text(user_cfg),
        reply_markup=build_quality_settings_keyboard(
            user_cfg.quality,
            auto_clean=user_cfg.auto_clean,
            quick_download=user_cfg.quick_download,
            show_track_actions=user_cfg.show_track_actions,
        ),
    )
    await storage.track_cleanup_messages(
        message.chat.id, [message.message_id, sent.message_id], user_id=user_id
    )


@router.message(Command("clean"))
async def cmd_clean(
    message: Message, storage: Storage, settings: Settings
) -> None:
    user_id = message.from_user.id if message.from_user else 0
    await storage.toggle_user_auto_clean(
        user_id, default_quality=settings.default_quality
    )
    user_cfg = await storage.get_user_settings(user_id, settings.default_quality)
    sent = await message.answer(
        format_settings_text(user_cfg),
        reply_markup=build_quality_settings_keyboard(
            user_cfg.quality,
            auto_clean=user_cfg.auto_clean,
            quick_download=user_cfg.quick_download,
            show_track_actions=user_cfg.show_track_actions,
        ),
    )
    await storage.track_cleanup_messages(
        message.chat.id, [message.message_id, sent.message_id], user_id=user_id
    )


async def _send_export_document(message: Message, user_id: int, storage: Storage) -> None:
    payload = await storage.export_user_library(user_id)
    fav_cnt = len(payload.get("favorites") or [])
    pl_cnt = len(payload.get("playlists") or [])
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    doc = BufferedInputFile(raw, filename="musicbot_library_backup.json")
    await message.answer_document(
        document=doc,
        caption=(
            f"💾 <b>Бэкап библиотеки готов</b>\n"
            f"❤️ Избранных: <b>{fav_cnt}</b> · 📂 Плейлистов: <b>{pl_cnt}</b>\n\n"
            "Чтобы восстановить позже, ответьте на этот файл командой <code>/import</code>."
        ),
    )


@router.message(Command("export"))
async def cmd_export(message: Message, storage: Storage) -> None:
    user_id = message.from_user.id if message.from_user else 0
    await _send_export_document(message, user_id, storage)


@router.message(Command("import"))
async def cmd_import(message: Message, storage: Storage) -> None:
    user_id = message.from_user.id if message.from_user else 0
    doc = message.document or (
        message.reply_to_message.document if message.reply_to_message else None
    )
    if doc is None:
        await message.answer(
            "📥 Чтобы восстановить библиотеку, отправьте JSON-файл бэкапа и ответьте на него командой <code>/import</code>."
        )
        return
    if (doc.file_size or 0) > 2 * 1024 * 1024:
        await message.answer("⚠️ Файл бэкапа слишком большой (максимум 2 МБ).")
        return

    try:
        file_obj = await message.bot.get_file(doc.file_id)
        buf = await message.bot.download_file(file_obj.file_path)  # type: ignore[arg-type]
        raw = buf.read() if buf is not None else b""
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Invalid JSON root")
        fav_cnt, pl_cnt = await storage.import_user_library(user_id, payload)
        await message.answer(
            f"✅ <b>Библиотека восстановлена!</b>\n"
            f"❤️ Импортировано в избранное: <b>{fav_cnt}</b>\n"
            f"📂 Импортировано плейлистов: <b>{pl_cnt}</b>"
        )
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Library import failed for user %s: %s", user_id, exc)
        await message.answer("❌ Не удалось прочитать файл бэкапа. Убедитесь, что это JSON из /export.")


# ------------------------------------------------------------ Settings & Hub Callbacks


@router.callback_query(F.data == "hub:home")
async def cb_hub_home(
    callback: CallbackQuery,
    storage: Storage,
    settings: Settings,
    bot_username: str | None = None,
) -> None:
    if not callback.message:
        await callback.answer()
        return
    user_cfg = await storage.get_user_settings(
        callback.from_user.id, settings.default_quality
    )
    try:
        await callback.message.edit_text(
            format_hub_text(bot_username or "music_bot", user_cfg),
            reply_markup=build_main_hub_keyboard(),
        )
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.callback_query(F.data == "hub:set")
async def cb_hub_settings(
    callback: CallbackQuery, storage: Storage, settings: Settings
) -> None:
    if not callback.message:
        await callback.answer()
        return
    user_cfg = await storage.get_user_settings(
        callback.from_user.id, settings.default_quality
    )
    try:
        await callback.message.edit_text(
            format_settings_text(user_cfg),
            reply_markup=build_quality_settings_keyboard(
                user_cfg.quality,
                auto_clean=user_cfg.auto_clean,
                quick_download=user_cfg.quick_download,
                show_track_actions=user_cfg.show_track_actions,
            ),
        )
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.callback_query(F.data == "hub:export")
async def cb_hub_export(callback: CallbackQuery, storage: Storage) -> None:
    if not callback.message:
        await callback.answer()
        return
    await callback.answer("💾 Формирую бэкап...")
    await _send_export_document(callback.message, callback.from_user.id, storage)


@router.callback_query(F.data == "clean:now")
async def cb_clean_now(callback: CallbackQuery, storage: Storage) -> None:
    if not callback.message:
        await callback.answer()
        return
    chat_id = callback.message.chat.id
    msg_id = getattr(callback.message, "message_id", None)
    await callback.answer("🧹 Чат очищен!")
    await cleanup_chat_messages(
        callback.bot, storage, chat_id, [msg_id], user_id=callback.from_user.id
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

    user_cfg = await storage.get_user_settings(
        callback.from_user.id, settings.default_quality
    )
    try:
        await callback.message.edit_text(
            format_settings_text(user_cfg),
            reply_markup=build_quality_settings_keyboard(
                user_cfg.quality,
                sid=sid,
                page=page,
                auto_clean=user_cfg.auto_clean,
                quick_download=user_cfg.quick_download,
                show_track_actions=user_cfg.show_track_actions,
            ),
        )
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.callback_query(F.data.startswith("sq:"))
async def cb_set_quality(
    callback: CallbackQuery, storage: Storage, settings: Settings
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
    user_cfg = await storage.get_user_settings(
        callback.from_user.id, settings.default_quality
    )
    try:
        await callback.message.edit_text(
            format_settings_text(user_cfg),
            reply_markup=build_quality_settings_keyboard(
                user_cfg.quality,
                sid=sid,
                page=page,
                auto_clean=user_cfg.auto_clean,
                quick_download=user_cfg.quick_download,
                show_track_actions=user_cfg.show_track_actions,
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
    new_state = await storage.toggle_user_auto_clean(
        user_id, default_quality=settings.default_quality
    )
    user_cfg = await storage.get_user_settings(user_id, settings.default_quality)
    try:
        await callback.message.edit_text(
            format_settings_text(user_cfg),
            reply_markup=build_quality_settings_keyboard(
                user_cfg.quality,
                sid=sid,
                page=page,
                auto_clean=user_cfg.auto_clean,
                quick_download=user_cfg.quick_download,
                show_track_actions=user_cfg.show_track_actions,
            ),
        )
    except TelegramBadRequest:
        pass
    await callback.answer(
        "🧹 Чистый чат включён" if new_state else "🧹 Чистый чат отключён"
    )


@router.callback_query(F.data.startswith("set:qd") | F.data.startswith("set:ab"))
async def cb_toggle_extra_settings(
    callback: CallbackQuery, storage: Storage, settings: Settings
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    parts = callback.data.split(":")
    setting_kind = parts[1]
    sid = parts[2] if len(parts) >= 4 else None
    page = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0

    user_id = callback.from_user.id
    if setting_kind == "qd":
        new_val = await storage.toggle_quick_download(
            user_id, default_quality=settings.default_quality
        )
        toast = "⚡ Скачивание в 1 клик ВКЛ" if new_val else "🎛 Выбор качества ВКЛ"
    else:
        new_val = await storage.toggle_track_actions(
            user_id, default_quality=settings.default_quality
        )
        toast = "🎛 Кнопки под треками ВКЛ" if new_val else "🎛 Кнопки под треками ВЫКЛ"

    user_cfg = await storage.get_user_settings(user_id, settings.default_quality)
    try:
        await callback.message.edit_text(
            format_settings_text(user_cfg),
            reply_markup=build_quality_settings_keyboard(
                user_cfg.quality,
                sid=sid,
                page=page,
                auto_clean=user_cfg.auto_clean,
                quick_download=user_cfg.quick_download,
                show_track_actions=user_cfg.show_track_actions,
            ),
        )
    except TelegramBadRequest:
        pass
    await callback.answer(toast)


@router.callback_query(F.data == "close")
async def cb_close(callback: CallbackQuery) -> None:
    if callback.message:
        try:
            await callback.message.delete()
        except TelegramBadRequest:
            pass
    await callback.answer()


@router.callback_query(F.data == "noop")
async def cb_noop(callback: CallbackQuery) -> None:
    await callback.answer()
