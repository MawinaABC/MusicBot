"""Personal Music Library: Favorites, Power Playlists (save/rename/shuffle/share), History & Rich Stats."""

from __future__ import annotations

import html
import random

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.config import DEFAULT_BOT_USERNAME, Settings
from src.downloader import Downloader
from src.handlers.delivery import deliver_batch, deliver_track
from src.handlers.search import run_search_and_reply
from src.keyboards import (
    build_add_to_playlist_keyboard,
    build_audio_action_keyboard,
    build_favorites_keyboard,
    build_history_keyboard,
    build_playlist_detail_keyboard,
    build_playlist_share_keyboard,
    build_playlists_keyboard,
)
from src.middlewares import PendingInputStore
from src.models import TARGET_QUALITY, Track, UserStats
from src.music_service import MusicService
from src.storage import Storage

router = Router(name="library")


def _format_total_duration(tracks: list[Track]) -> str:
    total_sec = sum(max(0, t.duration) for t in tracks)
    if total_sec < 60:
        return ""
    mins = total_sec // 60
    hours, rem_mins = divmod(mins, 60)
    if hours:
        return f" · {hours} ч {rem_mins} мин"
    return f" · {mins} мин"


def _format_listening_time(total_sec: int) -> str:
    if total_sec < 60:
        return "менее минуты"
    mins = total_sec // 60
    hours, rem_mins = divmod(mins, 60)
    if hours >= 24:
        days, rem_h = divmod(hours, 24)
        return f"{days} д {rem_h} ч"
    if hours:
        return f"{hours} ч {rem_mins} мин"
    return f"{mins} мин"


def _listener_rank_badge(total_downloads: int) -> str:
    if total_downloads >= 200:
        return "👑 Легенда музыки"
    if total_downloads >= 75:
        return "💎 Аудиофил"
    if total_downloads >= 25:
        return "🔥 Меломан"
    if total_downloads >= 5:
        return "🎧 Слушатель"
    return "🌱 Новичок"


def _is_waiting_playlist_name(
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
    return act is not None and act.kind == "new_playlist"


def _is_waiting_playlist_rename(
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
    return act is not None and act.kind == "rename_playlist"


# ------------------------------------------------------------ Favorites (/fav)


async def _render_favorites(
    target: Message,
    user_id: int,
    storage: Storage,
    settings: Settings,
    page: int = 0,
    edit: bool = False,
) -> Message | None:
    tracks = await storage.get_favorites(user_id, limit=200)
    if not tracks:
        text = (
            "❤️ <b>В избранном пока пусто</b>\n\n"
            "Нажмите <code>❤️ В избранное</code> под любой песней, чтобы сохранить её сюда."
        )
    else:
        dur_str = _format_total_duration(tracks)
        text = (
            f"❤️ <b>Избранное</b> · Треков: <b>{len(tracks)}</b>{dur_str}\n"
            "Нажмите на трек, чтобы послушать:"
        )
    kb = build_favorites_keyboard(
        tracks, page=page, page_size=settings.page_size
    )
    if edit:
        try:
            await target.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass
        return target
    return await target.answer(text, reply_markup=kb)


@router.message(Command("fav", "likes"))
async def cmd_favorites(
    message: Message, storage: Storage, settings: Settings
) -> None:
    user_id = message.from_user.id if message.from_user else 0
    sent = await _render_favorites(message, user_id, storage, settings, page=0, edit=False)
    if sent:
        await storage.track_cleanup_messages(
            message.chat.id, [message.message_id, sent.message_id], user_id=user_id
        )


@router.callback_query(F.data == "hub:fav")
async def cb_hub_fav(
    callback: CallbackQuery, storage: Storage, settings: Settings
) -> None:
    if not callback.message:
        await callback.answer()
        return
    await _render_favorites(
        callback.message, callback.from_user.id, storage, settings, page=0, edit=True
    )
    await callback.answer()


@router.callback_query(F.data.startswith("fav:p:"))
async def cb_fav_page(
    callback: CallbackQuery, storage: Storage, settings: Settings
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    parts = callback.data.split(":")
    page = int(parts[2]) if len(parts) == 3 and parts[2].isdigit() else 0
    await _render_favorites(
        callback.message, callback.from_user.id, storage, settings, page=page, edit=True
    )
    await callback.answer()


@router.callback_query(F.data.startswith("fav:t:"))
async def cb_toggle_fav_on_audio(
    callback: CallbackQuery, storage: Storage
) -> None:
    """Toggle favorite directly on a sent audio message and update ❤️/💔 in place."""
    if not callback.message or not callback.data:
        await callback.answer()
        return
    track_key = callback.data.split(":", 2)[2]
    added = await storage.toggle_favorite(callback.from_user.id, track_key)
    track = await storage.get_track(track_key)
    try:
        await callback.message.edit_reply_markup(
            reply_markup=build_audio_action_keyboard(
                track_key, is_fav=added, has_artist=bool(track and track.artist)
            )
        )
    except TelegramBadRequest:
        pass
    await callback.answer("❤️ Добавлено в избранное" if added else "💔 Убрано из избранного")


@router.callback_query(F.data.startswith("fav:c:"))
async def cb_toggle_fav_on_card(
    callback: CallbackQuery, storage: Storage
) -> None:
    """Toggle favorite on track card without losing search session navigation."""
    if not callback.message or not callback.data:
        await callback.answer()
        return
    track_key = callback.data.split(":", 2)[2]
    added = await storage.toggle_favorite(callback.from_user.id, track_key)
    markup = callback.message.reply_markup
    if markup and markup.inline_keyboard:
        new_rows: list[list[InlineKeyboardButton]] = []
        for row in markup.inline_keyboard:
            new_row: list[InlineKeyboardButton] = []
            for btn in row:
                if btn.callback_data == f"fav:c:{track_key}":
                    new_row.append(
                        InlineKeyboardButton(
                            text="💔" if added else "❤️",
                            callback_data=btn.callback_data,
                        )
                    )
                else:
                    new_row.append(btn)
            new_rows.append(new_row)
        try:
            await callback.message.edit_reply_markup(
                reply_markup=InlineKeyboardMarkup(inline_keyboard=new_rows)
            )
        except TelegramBadRequest:
            pass
    await callback.answer("❤️ Добавлено в избранное" if added else "💔 Убрано из избранного")


@router.callback_query(F.data.startswith("fav:d:"))
async def cb_quick_deliver_track(
    callback: CallbackQuery,
    storage: Storage,
    downloader: Downloader,
    settings: Settings,
    music_service: MusicService | None = None,
    bot_username: str | None = None,
) -> None:
    """Instant 1-click delivery used by Favorites, Playlists, Charts, and History lists."""
    if not callback.message or not callback.data:
        await callback.answer()
        return
    track_key = callback.data.split(":", 2)[2]
    track = await storage.get_track(track_key)
    if not track:
        await callback.answer("Трек не найден.", show_alert=True)
        return
    user_id = callback.from_user.id
    await callback.answer("⬇️ Загружаю трек...")
    await deliver_track(
        message=callback.message,
        bot=callback.bot,
        user_id=user_id,
        track=track,
        quality=TARGET_QUALITY,
        storage=storage,
        downloader=downloader,
        settings=settings,
        music_service=music_service,
        card_msg_id=None,
        run_auto_clean=False,
        bot_username=bot_username,
    )


@router.callback_query(F.data == "fav:rnd")
async def cb_fav_random(
    callback: CallbackQuery,
    storage: Storage,
    downloader: Downloader,
    settings: Settings,
    music_service: MusicService | None = None,
    bot_username: str | None = None,
) -> None:
    if not callback.message:
        await callback.answer()
        return
    user_id = callback.from_user.id
    tracks = await storage.get_favorites(user_id, limit=200)
    if not tracks:
        await callback.answer("Избранное пусто.", show_alert=True)
        return
    chosen = random.choice(tracks)
    await callback.answer(f"🎲 {chosen.title}")
    await deliver_track(
        message=callback.message,
        bot=callback.bot,
        user_id=user_id,
        track=chosen,
        quality=TARGET_QUALITY,
        storage=storage,
        downloader=downloader,
        settings=settings,
        music_service=music_service,
        run_auto_clean=False,
        bot_username=bot_username,
    )


@router.callback_query(F.data.in_({"fav:all", "fav:shf"}))
async def cb_fav_all(
    callback: CallbackQuery,
    storage: Storage,
    downloader: Downloader,
    settings: Settings,
    music_service: MusicService | None = None,
    bot_username: str | None = None,
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    shuffle = callback.data == "fav:shf"
    user_id = callback.from_user.id
    tracks = await storage.get_favorites(user_id, limit=200)
    if not tracks:
        await callback.answer("Избранное пусто.", show_alert=True)
        return
    count = min(len(tracks), settings.max_batch_tracks)
    await callback.answer(
        f"🔀 Отправляю вперемешку ({count} тр.)..." if shuffle else f"▶️ Отправляю {count} треков..."
    )
    await deliver_batch(
        message=callback.message,
        bot=callback.bot,
        user_id=user_id,
        tracks=tracks,
        title="🔀 Избранное (микс)" if shuffle else "❤️ Избранное",
        storage=storage,
        downloader=downloader,
        settings=settings,
        music_service=music_service,
        shuffle=shuffle,
        bot_username=bot_username,
    )


# ------------------------------------------------------------ Playlists (/playlists)


async def _render_playlists_menu(
    target: Message, user_id: int, storage: Storage, edit: bool = False
) -> Message | None:
    playlists = await storage.get_user_playlists(user_id)
    if not playlists:
        text = (
            "📂 <b>У вас пока нет плейлистов</b>\n\n"
            "Создайте плейлист (например, <i>«В машину»</i> или <i>«Тренировка»</i>) "
            "и добавляйте треки кнопкой <code>➕ Плейлист</code> под любой песней!"
        )
    else:
        text = (
            f"📂 <b>Мои плейлисты</b> ({len(playlists)})\n"
            "Выберите плейлист или создайте новый:"
        )
    kb = build_playlists_keyboard(playlists)
    if edit:
        try:
            await target.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass
        return target
    return await target.answer(text, reply_markup=kb)


@router.message(Command("playlists", "pl"))
async def cmd_playlists(message: Message, storage: Storage) -> None:
    user_id = message.from_user.id if message.from_user else 0
    sent = await _render_playlists_menu(message, user_id, storage, edit=False)
    if sent:
        await storage.track_cleanup_messages(
            message.chat.id, [message.message_id, sent.message_id], user_id=user_id
        )


@router.callback_query(F.data == "hub:pl")
async def cb_hub_playlists(callback: CallbackQuery, storage: Storage) -> None:
    if not callback.message:
        await callback.answer()
        return
    await _render_playlists_menu(
        callback.message, callback.from_user.id, storage, edit=True
    )
    await callback.answer()


@router.callback_query(F.data.startswith("pl:save:"))
async def cb_save_session_as_playlist(
    callback: CallbackQuery, storage: Storage, settings: Settings
) -> None:
    """Save an entire search/wave/mood/link session into a personal playlist in 1 tap."""
    if not callback.message or not callback.data:
        await callback.answer()
        return
    sid = callback.data.split(":", 2)[2]
    session = await storage.get_search_session_full(sid)
    if not session or not session.track_keys:
        await callback.answer("Подборка устарела.", show_alert=True)
        return
    raw_name = (session.source_label or session.query or "Моя подборка").strip()
    # Strip leading decorative icon prefixes cleanly
    clean_name = raw_name.lstrip("🔗🌊🎭📻👤📋 ").strip()[:48] or "Моя подборка"
    pl = await storage.create_playlist_with_tracks(
        callback.from_user.id, clean_name, session.track_keys
    )
    tracks = await storage.get_playlist_tracks(pl.id)
    dur_str = _format_total_duration(tracks)
    await callback.answer(f"💾 Плейлист «{pl.name}» сохранён!")
    sent = await callback.message.answer(
        f"✅ <b>Плейлист «{html.escape(pl.name)}» сохранён!</b>\n"
        f"Треков: <b>{len(tracks)}</b>{dur_str}",
        reply_markup=build_playlist_detail_keyboard(
            playlist=pl,
            tracks=tracks,
            page=0,
            is_owner=True,
            page_size=settings.page_size,
        ),
    )
    await storage.track_cleanup_messages(
        callback.message.chat.id, [sent.message_id], user_id=callback.from_user.id
    )


@router.callback_query(F.data.startswith("pl:new"))
async def cb_playlist_new(
    callback: CallbackQuery,
    storage: Storage,
    pending_inputs: PendingInputStore,
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    parts = callback.data.split(":")
    attach_track_key = parts[2] if len(parts) >= 3 else ""
    pending_inputs.set(callback.from_user.id, "new_playlist", payload=attach_track_key)
    sent = await callback.message.answer(
        "✏️ Введите название нового плейлиста (например: <code>В дорогу</code>).\n"
        "Для отмены отправьте /cancel."
    )
    await storage.track_cleanup_messages(
        callback.message.chat.id, [sent.message_id], user_id=callback.from_user.id
    )
    await callback.answer()


@router.callback_query(F.data.startswith("pl:ren:"))
async def cb_playlist_rename_prompt(
    callback: CallbackQuery,
    storage: Storage,
    pending_inputs: PendingInputStore,
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        await callback.answer()
        return
    pl = await storage.get_playlist_by_id(int(parts[2]))
    if not pl or pl.user_id != callback.from_user.id:
        await callback.answer("Плейлист недоступен.", show_alert=True)
        return
    pending_inputs.set(callback.from_user.id, "rename_playlist", payload=str(pl.id))
    sent = await callback.message.answer(
        f"✏️ Введите новое название для плейлиста <b>«{html.escape(pl.name)}»</b>.\n"
        "Для отмены отправьте /cancel."
    )
    await storage.track_cleanup_messages(
        callback.message.chat.id, [sent.message_id], user_id=callback.from_user.id
    )
    await callback.answer()


@router.message(_is_waiting_playlist_rename)
async def on_playlist_rename_input(
    message: Message,
    storage: Storage,
    settings: Settings,
    pending_inputs: PendingInputStore,
) -> None:
    user_id = message.from_user.id if message.from_user else 0
    act = pending_inputs.pop(user_id)
    if act is None or not message.text or not act.payload.isdigit():
        return
    new_name = " ".join(message.text.strip().split())[:48]
    if not new_name:
        await message.answer("⚠️ Название не может быть пустым.")
        return
    updated = await storage.rename_playlist(int(act.payload), user_id, new_name)
    if not updated:
        await message.answer("⚠️ Не удалось переименовать плейлист.")
        return
    tracks = await storage.get_playlist_tracks(updated.id)
    dur_str = _format_total_duration(tracks)
    sent = await message.answer(
        f"✅ Плейлист переименован в <b>{html.escape(updated.name)}</b>!\n"
        f"Треков: <b>{len(tracks)}</b>{dur_str}",
        reply_markup=build_playlist_detail_keyboard(
            playlist=updated,
            tracks=tracks,
            page=0,
            is_owner=True,
            page_size=settings.page_size,
        ),
    )
    await storage.track_cleanup_messages(
        message.chat.id, [message.message_id, sent.message_id], user_id=user_id
    )


@router.message(_is_waiting_playlist_name)
async def on_playlist_name_input(
    message: Message,
    storage: Storage,
    settings: Settings,
    pending_inputs: PendingInputStore,
) -> None:
    user_id = message.from_user.id if message.from_user else 0
    act = pending_inputs.pop(user_id)
    if act is None or not message.text:
        return

    name = " ".join(message.text.strip().split())[:48]
    if len(name) < 1:
        await message.answer("⚠️ Название не может быть пустым.")
        return

    pl = await storage.create_playlist(user_id, name)
    extra = ""
    if act.payload:
        await storage.toggle_playlist_track(pl.id, user_id, act.payload)
        extra = "\n🎵 Выбранный трек автоматически добавлен внутрь!"

    tracks = await storage.get_playlist_tracks(pl.id)
    sent = await message.answer(
        f"✅ Плейлист <b>{html.escape(pl.name)}</b> создан!{extra}",
        reply_markup=build_playlist_detail_keyboard(
            playlist=pl,
            tracks=tracks,
            page=0,
            is_owner=True,
            page_size=settings.page_size,
        ),
    )
    await storage.track_cleanup_messages(
        message.chat.id, [message.message_id, sent.message_id], user_id=user_id
    )


@router.callback_query(F.data.startswith("pl:add:"))
async def cb_playlist_add_menu(callback: CallbackQuery, storage: Storage) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    track_key = callback.data.split(":", 2)[2]
    track = await storage.get_track(track_key)
    if not track:
        await callback.answer("Трек не найден.", show_alert=True)
        return
    user_id = callback.from_user.id
    playlists = await storage.get_user_playlists(user_id)
    member_ids = await storage.get_track_playlist_ids(user_id, track_key)
    sent = await callback.message.answer(
        f"📂 <b>Добавить в плейлист:</b>\n🎵 {html.escape(track.display_name)}",
        reply_markup=build_add_to_playlist_keyboard(track_key, playlists, member_ids),
    )
    await storage.track_cleanup_messages(
        callback.message.chat.id, [sent.message_id], user_id=user_id
    )
    await callback.answer()


@router.callback_query(F.data.startswith("pl:put:"))
async def cb_playlist_toggle_track(callback: CallbackQuery, storage: Storage) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) != 4 or not parts[2].isdigit():
        await callback.answer()
        return
    pl_id, track_key = int(parts[2]), parts[3]
    user_id = callback.from_user.id
    added = await storage.toggle_playlist_track(pl_id, user_id, track_key)
    if added is None:
        await callback.answer("Плейлист недоступен.", show_alert=True)
        return
    playlists = await storage.get_user_playlists(user_id)
    member_ids = await storage.get_track_playlist_ids(user_id, track_key)
    try:
        await callback.message.edit_reply_markup(
            reply_markup=build_add_to_playlist_keyboard(track_key, playlists, member_ids)
        )
    except TelegramBadRequest:
        pass
    await callback.answer("✅ Добавлено в плейлист" if added else "✖️ Убрано из плейлиста")


@router.callback_query(F.data.startswith("pl:v:"))
async def cb_playlist_view(
    callback: CallbackQuery, storage: Storage, settings: Settings
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) != 4 or not parts[2].isdigit() or not parts[3].isdigit():
        await callback.answer()
        return
    pl_id, page = int(parts[2]), int(parts[3])
    pl = await storage.get_playlist_by_id(pl_id)
    if not pl:
        await callback.answer("Плейлист не найден.", show_alert=True)
        return
    tracks = await storage.get_playlist_tracks(pl.id)
    user_id = callback.from_user.id
    is_owner = pl.user_id == user_id
    dur_str = _format_total_duration(tracks)
    body = (
        f"📂 <b>Плейлист: {html.escape(pl.name)}</b>\n"
        f"Треков: <b>{len(tracks)}</b>{dur_str}"
        + ("\n<i>Плейлист пуст. Добавляйте треки кнопкой «➕ Плейлист» под любой песней.</i>" if not tracks else "")
    )
    try:
        await callback.message.edit_text(
            body,
            reply_markup=build_playlist_detail_keyboard(
                playlist=pl,
                tracks=tracks,
                page=page,
                is_owner=is_owner,
                page_size=settings.page_size,
            ),
        )
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.callback_query(F.data.startswith("pl:rm:"))
async def cb_playlist_remove_track(
    callback: CallbackQuery, storage: Storage, settings: Settings
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) != 4 or not parts[2].isdigit():
        await callback.answer()
        return
    pl_id, track_key = int(parts[2]), parts[3]
    user_id = callback.from_user.id
    await storage.toggle_playlist_track(pl_id, user_id, track_key)
    pl = await storage.get_playlist_by_id(pl_id)
    if not pl:
        await callback.answer()
        return
    tracks = await storage.get_playlist_tracks(pl.id)
    dur_str = _format_total_duration(tracks)
    try:
        await callback.message.edit_text(
            f"📂 <b>Плейлист: {html.escape(pl.name)}</b>\nТреков: <b>{len(tracks)}</b>{dur_str}",
            reply_markup=build_playlist_detail_keyboard(
                playlist=pl,
                tracks=tracks,
                page=0,
                is_owner=True,
                page_size=settings.page_size,
            ),
        )
    except TelegramBadRequest:
        pass
    await callback.answer("✖️ Трек удалён из плейлиста")


@router.callback_query(F.data.startswith("pl:del:"))
async def cb_playlist_delete(callback: CallbackQuery, storage: Storage) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        await callback.answer()
        return
    pl_id = int(parts[2])
    deleted = await storage.delete_playlist(pl_id, callback.from_user.id)
    await _render_playlists_menu(
        callback.message, callback.from_user.id, storage, edit=True
    )
    await callback.answer("🗑 Плейлист удалён" if deleted else "Не удалось удалить")


@router.callback_query(F.data.startswith("pl:sh:"))
async def cb_playlist_share(
    callback: CallbackQuery,
    storage: Storage,
    bot_username: str | None = None,
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        await callback.answer()
        return
    pl = await storage.get_playlist_by_id(int(parts[2]))
    if not pl:
        await callback.answer("Плейлист не найден.", show_alert=True)
        return
    uname = bot_username
    if not uname:
        me = await callback.bot.get_me()
        uname = me.username or DEFAULT_BOT_USERNAME
    link = f"https://t.me/{uname}?start=pl_{pl.share_code}_r{callback.from_user.id}"
    await callback.message.answer(
        f"🔗 <b>Ссылка на плейлист «{html.escape(pl.name)}»:</b>\n"
        f"<code>{html.escape(link)}</code>\n\n"
        "Нажмите кнопку ниже, чтобы отправить плейлист другу в одно касание!",
        reply_markup=build_playlist_share_keyboard(link, pl.name),
    )
    await callback.answer("🔗 Ссылка создана")


@router.callback_query(F.data.startswith("pl:cln:"))
async def cb_playlist_clone(
    callback: CallbackQuery, storage: Storage, settings: Settings
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        await callback.answer()
        return
    cloned = await storage.clone_playlist_for_user(int(parts[2]), callback.from_user.id)
    if not cloned:
        await callback.answer("Не удалось скопировать плейлист.", show_alert=True)
        return
    tracks = await storage.get_playlist_tracks(cloned.id)
    dur_str = _format_total_duration(tracks)
    try:
        await callback.message.edit_text(
            f"💾 <b>Плейлист «{html.escape(cloned.name)}» сохранён в вашу библиотеку!</b>\n"
            f"Треков: <b>{len(tracks)}</b>{dur_str}",
            reply_markup=build_playlist_detail_keyboard(
                playlist=cloned,
                tracks=tracks,
                page=0,
                is_owner=True,
                page_size=settings.page_size,
            ),
        )
    except TelegramBadRequest:
        pass
    await callback.answer("💾 Плейлист сохранён!")


@router.callback_query(F.data.startswith("pl:all:") | F.data.startswith("pl:shf:"))
async def cb_playlist_send_all(
    callback: CallbackQuery,
    storage: Storage,
    downloader: Downloader,
    settings: Settings,
    music_service: MusicService | None = None,
    bot_username: str | None = None,
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        await callback.answer()
        return
    shuffle = parts[1] == "shf"
    pl = await storage.get_playlist_by_id(int(parts[2]))
    if not pl:
        await callback.answer("Плейлист не найден.", show_alert=True)
        return
    tracks = await storage.get_playlist_tracks(pl.id)
    if not tracks:
        await callback.answer("Плейлист пуст.", show_alert=True)
        return
    await callback.answer(
        f"🔀 Отправляю вперемешку ({len(tracks)} тр.)..."
        if shuffle
        else f"▶️ Отправляю плейлист ({len(tracks)} тр.)..."
    )
    await deliver_batch(
        message=callback.message,
        bot=callback.bot,
        user_id=callback.from_user.id,
        tracks=tracks,
        title=f"🔀 {pl.name}" if shuffle else f"📂 {pl.name}",
        storage=storage,
        downloader=downloader,
        settings=settings,
        music_service=music_service,
        shuffle=shuffle,
        bot_username=bot_username,
    )


# ------------------------------------------------------------ History (/history)


async def _render_history(
    target: Message,
    user_id: int,
    storage: Storage,
    settings: Settings,
    page: int = 0,
    edit: bool = False,
) -> Message | None:
    tracks = await storage.get_user_history(user_id, limit=30)
    queries = await storage.get_recent_search_queries(user_id, limit=6)
    if not tracks and not queries:
        text = "🕘 <b>Пока пусто</b>\n\nНайдите и послушайте любой трек — он появится здесь."
    else:
        text = (
            f"🕘 <b>Недавние треки</b> ({len(tracks)})\n"
            "Нажмите на песню или повторите прошлый поиск:"
        )
    kb = build_history_keyboard(
        tracks=tracks,
        recent_queries=queries,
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


@router.message(Command("history"))
async def cmd_history(message: Message, storage: Storage, settings: Settings) -> None:
    user_id = message.from_user.id if message.from_user else 0
    sent = await _render_history(message, user_id, storage, settings, page=0, edit=False)
    if sent:
        await storage.track_cleanup_messages(
            message.chat.id, [message.message_id, sent.message_id], user_id=user_id
        )


@router.callback_query(F.data == "hub:hist")
async def cb_hub_history(
    callback: CallbackQuery, storage: Storage, settings: Settings
) -> None:
    if not callback.message:
        await callback.answer()
        return
    await _render_history(
        callback.message, callback.from_user.id, storage, settings, page=0, edit=True
    )
    await callback.answer()


@router.callback_query(F.data.startswith("hist:"))
async def cb_history_page(
    callback: CallbackQuery, storage: Storage, settings: Settings
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    raw_p = callback.data.split(":", 1)[1]
    page = int(raw_p) if raw_p.isdigit() else 0
    await _render_history(
        callback.message, callback.from_user.id, storage, settings, page=page, edit=True
    )
    await callback.answer()


@router.callback_query(F.data.startswith("hsq:"))
async def cb_history_repeat_query(
    callback: CallbackQuery,
    music_service: MusicService,
    storage: Storage,
    settings: Settings,
    downloader: Downloader,
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    idx_s = callback.data.split(":", 1)[1]
    if not idx_s.isdigit():
        await callback.answer()
        return
    queries = await storage.get_recent_search_queries(callback.from_user.id, limit=6)
    idx = int(idx_s)
    if idx < 0 or idx >= len(queries):
        await callback.answer("Запрос не найден.", show_alert=True)
        return
    await callback.answer(f"🔎 {queries[idx]}")
    await run_search_and_reply(
        callback.message,
        queries[idx],
        callback.from_user.id,
        music_service,
        storage,
        settings,
        downloader=downloader,
    )


# ------------------------------------------------------------ Stats (/stats)


def _format_stats(stats: UserStats) -> str:
    rank = _listener_rank_badge(stats.total_downloads)
    lines = [
        f"📊 <b>Твой музыкальный профиль</b> · {rank}\n",
        f"⬇️ Прослушано треков: <b>{stats.total_downloads}</b>",
        f"🎵 Уникальных песен: <b>{stats.unique_tracks}</b>",
    ]
    if stats.total_duration_sec > 0:
        lines.append(
            f"⏱ Времени с музыкой: <b>{_format_listening_time(stats.total_duration_sec)}</b>"
        )
    if stats.top_genre:
        lines.append(f"🎼 Любимый жанр: <b>{html.escape(stats.top_genre)}</b>")
    lines.append(
        f"❤️ В избранном: <b>{stats.favorites_count}</b> · 📂 Плейлистов: <b>{stats.playlists_count}</b>"
    )
    if stats.referrals_count > 0:
        vip_tag = " · 👑 VIP Меломан" if stats.referrals_count >= 5 else " · 🌟 Амбассадор"
        lines.append(f"👥 Приглашено друзей: <b>{stats.referrals_count}</b>{vip_tag}")
    if stats.top_artists:
        lines.append("\n🏆 <b>Любимые исполнители:</b>")
        for idx, (artist, cnt) in enumerate(stats.top_artists, start=1):
            lines.append(f"{idx}. {html.escape(artist)} — <b>{cnt}</b>")
    if stats.top_tracks:
        lines.append("\n🔁 <b>Самые частые треки:</b>")
        for idx, (name, cnt) in enumerate(stats.top_tracks[:3], start=1):
            lines.append(f"{idx}. {html.escape(name)} — <b>{cnt}</b>")
    return "\n".join(lines)


def _build_stats_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📤 Поделиться профилем", callback_data="stats:share"),
                InlineKeyboardButton(text="💘 Совместимость", callback_data="hub:match"),
            ],
            [
                InlineKeyboardButton(text="🌊 Моя Волна", callback_data="hub:wave"),
                InlineKeyboardButton(text="👥 Пригласить", callback_data="hub:ref"),
            ],
            [InlineKeyboardButton(text="🏠 Главное меню", callback_data="hub:home")],
        ]
    )


@router.message(Command("stats"))
async def cmd_stats(message: Message, storage: Storage) -> None:
    user_id = message.from_user.id if message.from_user else 0
    stats = await storage.get_user_stats(user_id)
    sent = await message.answer(
        _format_stats(stats),
        reply_markup=_build_stats_keyboard(),
    )
    await storage.track_cleanup_messages(
        message.chat.id, [message.message_id, sent.message_id], user_id=user_id
    )


@router.callback_query(F.data == "hub:stats")
async def cb_hub_stats(callback: CallbackQuery, storage: Storage) -> None:
    if not callback.message:
        await callback.answer()
        return
    stats = await storage.get_user_stats(callback.from_user.id)
    try:
        await callback.message.edit_text(
            _format_stats(stats),
            reply_markup=_build_stats_keyboard(),
        )
    except TelegramBadRequest:
        pass
    await callback.answer()
