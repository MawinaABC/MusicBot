"""Consumer-friendly start hub, deep links, help, settings, library backup, and utility callbacks."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from src.config import DEFAULT_BOT_USERNAME, Settings
from src.downloader import Downloader
from src.handlers.delivery import cleanup_chat_messages, deliver_track
from src.handlers.growth import notify_referrer_joined, run_taste_match_entry
from src.keyboards import (
    build_main_hub_keyboard,
    build_playlist_detail_keyboard,
    build_settings_keyboard,
)
from src.middlewares import PendingInputStore
from src.models import TARGET_QUALITY, UserSettings
from src.music_service import MusicService
from src.storage import Storage

LOGGER = logging.getLogger(__name__)

router = Router(name="start")

_REF_SUFFIX_RE = re.compile(r"^(.+)_r(\d+)$")


def parse_start_payload(payload: str) -> tuple[str, str, int | None, str]:
    """Parse /start deep-link payload into (kind, value, referred_by, source)."""
    raw = (payload or "").strip()
    if not raw:
        return "home", "", None, "direct"
    if raw.startswith("ref_"):
        uid_s = raw[4:].strip()
        ref_id = int(uid_s) if uid_s.isdigit() else None
        return "ref", uid_s, ref_id, "ref"
    if raw.startswith("match_"):
        uid_s = raw[6:].strip()
        ref_id = int(uid_s) if uid_s.isdigit() else None
        return "match", uid_s, ref_id, "match"
    if raw.startswith("dl_"):
        rest = raw[3:].strip()
        m = _REF_SUFFIX_RE.match(rest)
        if m:
            return "dl", m.group(1), int(m.group(2)), "track"
        return "dl", rest, None, "track"
    if raw.startswith("pl_"):
        rest = raw[3:].strip()
        m = _REF_SUFFIX_RE.match(rest)
        if m:
            return "pl", m.group(1), int(m.group(2)), "playlist"
        return "pl", rest, None, "playlist"
    if raw.startswith("ch_"):
        return "home", raw, None, "channel"
    if raw == "web":
        return "home", raw, None, "web"
    if raw == "grp":
        return "home", raw, None, "group"
    if raw in {"inl", "inline"}:
        return "home", raw, None, "inline"
    return "home", raw, None, "direct"


def format_settings_text(user_cfg: UserSettings) -> str:
    clean_state = "ВКЛ (в чате остаётся только музыка)" if user_cfg.auto_clean else "ВЫКЛ"
    ab_state = "ВКЛ (избранное, плейлист, автор, текст, эффекты)" if user_cfg.show_track_actions else "ВЫКЛ"
    return (
        "⚙️ <b>Настройки</b>\n\n"
        f"🧹 <b>Чистый чат:</b> {clean_state}\n"
        f"🎛 <b>Кнопки под треками:</b> {ab_state}\n\n"
        "Измените нужный параметр кнопками ниже:"
    )


def format_hub_text(bot_username: str, user_cfg: UserSettings | None = None) -> str:
    _ = user_cfg
    safe_user = html.escape(bot_username or DEFAULT_BOT_USERNAME)
    return (
        "🎧 <b>Привет! Я помогу найти, скачать и обработать любую музыку.</b>\n\n"
        "Просто отправь мне:\n"
        "• 🔎 <b>Название песни или целый список треков</b> (по строчке)\n"
        "• 🔗 <b>Ссылку</b> на трек, альбом или плейлист\n"
        "• 🎙 <b>Голосовое, кружочек или видео</b> — узнаю песню или извлеку звук\n"
        "• 📝 <b>Строчку из текста</b> — нажми «По словам» или <code>/lyrics</code>\n\n"
        f"💬 В любом чате с друзьями: <code>@{safe_user} название</code>"
    )


@router.message(CommandStart())
async def cmd_start(
    message: Message,
    command: CommandObject,
    storage: Storage,
    settings: Settings,
    downloader: Downloader | None = None,
    music_service: MusicService | None = None,
    bot_username: str | None = None,
    pending_inputs: PendingInputStore | None = None,
) -> None:
    user_id = message.from_user.id if message.from_user else 0
    payload = (command.args or "").strip()
    kind, value, referred_by, source = parse_start_payload(payload)

    if user_id:
        uname = getattr(message.from_user, "username", None)
        fname = getattr(message.from_user, "first_name", None)
        credited, total_refs = await storage.register_user_attribution(
            user_id=user_id,
            referred_by=referred_by,
            source=source,
            username=uname,
            first_name=fname,
        )
        if credited and referred_by:
            friend_label = fname or (f"@{uname}" if uname else "Новый друг")
            asyncio.create_task(
                notify_referrer_joined(message.bot, referred_by, friend_label, total_refs)
            )

    # Deep-link: Taste Match (?start=match_<friend_id>)
    if kind == "match" and value.isdigit():
        if not bot_username:
            me = await message.bot.get_me()
            bot_username = me.username or DEFAULT_BOT_USERNAME
        await run_taste_match_entry(
            message=message,
            user_id=user_id,
            friend_id=int(value),
            storage=storage,
            settings=settings,
            bot_username=bot_username,
            pending_inputs=pending_inputs,
        )
        return

    # Deep-link: single track (?start=dl_<track_key> or ?start=dl_<track_key>_r<uid>) -> instant 1-tap delivery!
    if kind == "dl":
        track_key = value
        track = await storage.get_track(track_key)
        if track and downloader is not None:
            await storage.track_cleanup_messages(
                message.chat.id, [message.message_id], user_id=user_id
            )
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
                bot_username=bot_username,
            )
            return

    # Deep-link: shared playlist (?start=pl_<share_code> or ?start=pl_<share_code>_r<uid>)
    if kind == "pl":
        share_code = value
        pl = await storage.get_playlist_by_share_code(share_code)
        if pl:
            tracks = await storage.get_playlist_tracks(pl.id)
            is_owner = pl.user_id == user_id
            header = (
                f"📂 <b>Плейлист: {html.escape(pl.name)}</b>\n"
                f"Треков: <b>{len(tracks)}</b>"
                + (
                    ""
                    if is_owner
                    else "\n<i>Нажмите «💾 Сохранить себе», чтобы добавить к своим плейлистам.</i>"
                )
            )
            sent = await message.answer(
                header,
                reply_markup=build_playlist_detail_keyboard(
                    playlist=pl,
                    tracks=tracks,
                    page=0,
                    is_owner=is_owner,
                    page_size=settings.page_size,
                ),
            )
            await storage.track_cleanup_messages(
                message.chat.id, [message.message_id, sent.message_id], user_id=user_id
            )
            return

    if not bot_username:
        me = await message.bot.get_me()
        bot_username = me.username or DEFAULT_BOT_USERNAME

    is_admin = user_id in settings.admin_ids
    sent = await message.answer(
        format_hub_text(bot_username),
        reply_markup=build_main_hub_keyboard(is_admin=is_admin),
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
        bot_username = me.username or DEFAULT_BOT_USERNAME
    is_admin = user_id in settings.admin_ids
    sent = await message.answer(
        format_hub_text(bot_username),
        reply_markup=build_main_hub_keyboard(is_admin=is_admin),
    )
    await storage.track_cleanup_messages(
        message.chat.id, [message.message_id, sent.message_id], user_id=user_id
    )


def format_help_text(bot_username: str) -> str:
    safe_user = html.escape(bot_username or DEFAULT_BOT_USERNAME)
    return (
        "📖 <b>Как пользоваться ботом</b>\n\n"
        "<b>🔎 Поиск музыки:</b>\n"
        "• Просто напишите название песни — покажу лучшие варианты.\n"
        "• Отправьте <b>список песен</b> (каждую с новой строки) — соберу всё в одну подборку.\n"
        "• Напишите <code>/play название</code> — сразу пришлю лучший трек без лишних шагов.\n"
        "• Вставьте ссылку на трек, альбом или плейлист — найду и пришлю музыку.\n"
        "• Отправьте <b>голосовое, кружочек или видео</b> — узнаю песню или извлеку звуковую дорожку.\n"
        "• Помните только слова? Напишите <code>/lyrics строчка из песни</code>.\n\n"
        "<b>🎛 Под каждой песней:</b>\n"
        "❤️ Избранное · ➕ Плейлист · 👤 Автор · 📻 Похожие · 📝 Текст (с таймкодами) · 🎚 Студия эффектов (Slowed, ускорение, бас, 8D, минусовка, концерт, Lo-Fi, в машину, голосовое, кружочек, рингтон)\n\n"
        "<b>Основные команды:</b>\n"
        "• /menu — главное меню\n"
        "• /play — мгновенно скачать первый трек\n"
        "• /charts — 🔥 Чарты и тренды\n"
        "• /wave — 🌊 Моя Волна с настройкой атмосферы\n"
        "• /mood — 🎭 Музыка под настроение\n"
        "• /fav — ❤️ Избранное\n"
        "• /playlists — 📂 Мои плейлисты\n"
        "• /history — 🕘 Недавние треки\n"
        "• /stats — 📊 Мой музыкальный профиль\n"
        "• /settings — ⚙️ Настройки\n"
        f"• <code>@{safe_user} название</code> — отправить трек в любой чат"
    )


@router.message(Command("help"))
async def cmd_help(
    message: Message, storage: Storage, bot_username: str | None = None
) -> None:
    user_id = message.from_user.id if message.from_user else 0
    if not bot_username:
        me = await message.bot.get_me()
        bot_username = me.username or DEFAULT_BOT_USERNAME
    sent = await message.answer(format_help_text(bot_username))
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
    user_cfg, refs = await asyncio.gather(
        storage.get_user_settings(user_id, TARGET_QUALITY),
        storage.get_user_referrals_count(user_id),
    )
    sent = await message.answer(
        format_settings_text(user_cfg),
        reply_markup=build_settings_keyboard(
            auto_clean=user_cfg.auto_clean,
            show_track_actions=user_cfg.show_track_actions,
            hide_branding=user_cfg.hide_branding,
            can_hide_branding=refs >= 5,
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
    await storage.toggle_user_auto_clean(user_id, default_quality=TARGET_QUALITY)
    user_cfg = await storage.get_user_settings(user_id, TARGET_QUALITY)
    sent = await message.answer(
        format_settings_text(user_cfg),
        reply_markup=build_settings_keyboard(
            auto_clean=user_cfg.auto_clean,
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
    doc = BufferedInputFile(raw, filename="my_music_backup.json")
    await message.answer_document(
        document=doc,
        caption=(
            f"💾 <b>Резервная копия готова</b>\n"
            f"❤️ Избранных: <b>{fav_cnt}</b> · 📂 Плейлистов: <b>{pl_cnt}</b>\n\n"
            "Чтобы восстановить музыку позже, ответьте на этот файл командой <code>/import</code>."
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
            "📥 Чтобы восстановить музыку, отправьте сохранённый файл копии и ответьте на него командой <code>/import</code>."
        )
        return
    if (doc.file_size or 0) > 2 * 1024 * 1024:
        await message.answer("⚠️ Файл копии слишком большой (максимум 2 МБ).")
        return

    try:
        file_obj = await message.bot.get_file(doc.file_id)
        buf = await message.bot.download_file(file_obj.file_path)  # type: ignore[arg-type]
        raw = buf.read() if buf is not None else b""
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Invalid backup root")
        fav_cnt, pl_cnt = await storage.import_user_library(user_id, payload)
        await message.answer(
            f"✅ <b>Музыка восстановлена!</b>\n"
            f"❤️ Добавлено в избранное: <b>{fav_cnt}</b>\n"
            f"📂 Восстановлено плейлистов: <b>{pl_cnt}</b>"
        )
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Library import failed for user %s: %s", user_id, exc)
        await message.answer("❌ Не удалось прочитать файл. Используйте файл из «💾 Сохранить музыку».")


# ------------------------------------------------------------ Settings & Hub Callbacks


@router.callback_query(F.data == "hub:home")
async def cb_hub_home(
    callback: CallbackQuery,
    storage: Storage,
    settings: Settings,
    bot_username: str | None = None,
) -> None:
    _ = storage
    if not callback.message:
        await callback.answer()
        return
    is_admin = callback.from_user.id in settings.admin_ids
    try:
        await callback.message.edit_text(
            format_hub_text(bot_username or DEFAULT_BOT_USERNAME),
            reply_markup=build_main_hub_keyboard(is_admin=is_admin),
        )
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.callback_query(F.data == "hub:set")
async def cb_hub_settings(
    callback: CallbackQuery, storage: Storage, settings: Settings
) -> None:
    _ = settings
    if not callback.message:
        await callback.answer()
        return
    uid = callback.from_user.id
    user_cfg, refs = await asyncio.gather(
        storage.get_user_settings(uid, TARGET_QUALITY),
        storage.get_user_referrals_count(uid),
    )
    try:
        await callback.message.edit_text(
            format_settings_text(user_cfg),
            reply_markup=build_settings_keyboard(
                auto_clean=user_cfg.auto_clean,
                show_track_actions=user_cfg.show_track_actions,
                hide_branding=user_cfg.hide_branding,
                can_hide_branding=refs >= 5,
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
    await callback.answer("💾 Готовлю файл...")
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
    _ = settings
    if not callback.message or not callback.data:
        await callback.answer()
        return
    parts = callback.data.split(":")
    sid = parts[1] if len(parts) >= 3 else None
    page = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 0

    user_cfg = await storage.get_user_settings(callback.from_user.id, TARGET_QUALITY)
    try:
        await callback.message.edit_text(
            format_settings_text(user_cfg),
            reply_markup=build_settings_keyboard(
                sid=sid,
                page=page,
                auto_clean=user_cfg.auto_clean,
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
    """Gracefully handle stale quality buttons from old messages."""
    _ = settings
    if not callback.message or not callback.data:
        await callback.answer()
        return
    parts = callback.data.split(":")
    sid = parts[2] if len(parts) >= 4 else None
    page = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0

    user_cfg = await storage.get_user_settings(callback.from_user.id, TARGET_QUALITY)
    try:
        await callback.message.edit_text(
            format_settings_text(user_cfg),
            reply_markup=build_settings_keyboard(
                sid=sid,
                page=page,
                auto_clean=user_cfg.auto_clean,
                show_track_actions=user_cfg.show_track_actions,
            ),
        )
    except TelegramBadRequest:
        pass
    await callback.answer("✨ Музыка теперь всегда в лучшем качестве")


@router.callback_query(F.data.startswith("tc:q"))
async def cb_toggle_clean_in_settings(
    callback: CallbackQuery, storage: Storage, settings: Settings
) -> None:
    _ = settings
    if not callback.message or not callback.data:
        await callback.answer()
        return
    parts = callback.data.split(":")
    sid = parts[2] if len(parts) >= 4 else None
    page = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0

    user_id = callback.from_user.id
    new_state = await storage.toggle_user_auto_clean(
        user_id, default_quality=TARGET_QUALITY
    )
    user_cfg = await storage.get_user_settings(user_id, TARGET_QUALITY)
    try:
        await callback.message.edit_text(
            format_settings_text(user_cfg),
            reply_markup=build_settings_keyboard(
                sid=sid,
                page=page,
                auto_clean=user_cfg.auto_clean,
                show_track_actions=user_cfg.show_track_actions,
            ),
        )
    except TelegramBadRequest:
        pass
    await callback.answer(
        "🧹 Чистый чат включён" if new_state else "🧹 Чистый чат отключён"
    )


@router.callback_query(
    F.data.startswith("set:qd") | F.data.startswith("set:ab") | F.data.startswith("set:br")
)
async def cb_toggle_extra_settings(
    callback: CallbackQuery, storage: Storage, settings: Settings
) -> None:
    _ = settings
    if not callback.message or not callback.data:
        await callback.answer()
        return
    parts = callback.data.split(":")
    setting_kind = parts[1]
    sid = parts[2] if len(parts) >= 4 else None
    page = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0

    user_id = callback.from_user.id
    refs = await storage.get_user_referrals_count(user_id)
    if setting_kind == "ab":
        new_val = await storage.toggle_track_actions(
            user_id, default_quality=TARGET_QUALITY
        )
        toast = "🎛 Кнопки под треками ВКЛ" if new_val else "🎛 Кнопки под треками ВЫКЛ"
    elif setting_kind == "br":
        if refs < 5:
            await callback.answer(
                "Пригласите 5 друзей (/invite), чтобы отключать подпись бота!",
                show_alert=True,
            )
            return
        hidden = await storage.toggle_hide_branding(
            user_id, default_quality=TARGET_QUALITY
        )
        toast = "🏷 Подпись бота скрыта" if hidden else "🏷 Подпись бота включена"
    else:
        toast = "✨ Скачивание всегда в одно касание"

    user_cfg = await storage.get_user_settings(user_id, TARGET_QUALITY)
    try:
        await callback.message.edit_text(
            format_settings_text(user_cfg),
            reply_markup=build_settings_keyboard(
                sid=sid,
                page=page,
                auto_clean=user_cfg.auto_clean,
                show_track_actions=user_cfg.show_track_actions,
                hide_branding=user_cfg.hide_branding,
                can_hide_branding=refs >= 5,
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
