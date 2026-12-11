"""Admin-only statistics dashboard (strictly gated by settings.admin_ids)."""

from __future__ import annotations

import html
import logging

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from src.config import Settings
from src.keyboards import build_admin_keyboard
from src.models import AdminStats
from src.storage import Storage

LOGGER = logging.getLogger(__name__)

router = Router(name="admin")


def _is_admin(user_id: int | None, settings: Settings) -> bool:
    return bool(user_id and user_id in settings.admin_ids)


def _fmt_num(n: int) -> str:
    return f"{int(n):,}".replace(",", " ")


def format_admin_stats(stats: AdminStats) -> str:
    if stats.cloud_connected:
        lat = f" ({stats.cloud_latency_ms} мс)" if stats.cloud_latency_ms is not None else ""
        queue_txt = (
            f" · очередь: {stats.pending_sync_jobs}"
            if stats.pending_sync_jobs > 0
            else ""
        )
        db_line = f"☁️ <b>База данных:</b> {html.escape(stats.db_backend)} · 🟢 онлайн{lat}{queue_txt}"
    else:
        db_line = (
            f"💾 <b>База данных:</b> {html.escape(stats.db_backend)} · 🟡 ожидание синхронизации"
        )

    return (
        "👑 <b>Статистика бота</b>\n\n"
        f"👥 <b>Всего пользователей:</b> {_fmt_num(stats.total_users)}\n"
        f"🆕 <b>Новых:</b> +{_fmt_num(stats.new_users_24h)} за 24ч · +{_fmt_num(stats.new_users_7d)} за 7д\n"
        f"🟢 <b>Активных:</b> {_fmt_num(stats.active_users_24h)} за 24ч · "
        f"{_fmt_num(stats.active_users_7d)} за 7д · {_fmt_num(stats.active_users_30d)} за 30д\n\n"
        f"⬇️ <b>Скачивания:</b> {_fmt_num(stats.total_downloads)} всего "
        f"(+{_fmt_num(stats.downloads_24h)} за 24ч)\n"
        f"🎵 <b>В кэше:</b> {_fmt_num(stats.cached_tracks)} · "
        f"❤️ <b>Избранных:</b> {_fmt_num(stats.favorites_count)} · "
        f"📂 <b>Плейлистов:</b> {_fmt_num(stats.playlists_count)}\n\n"
        f"{db_line}"
    )


@router.message(Command("admin"))
async def cmd_admin(
    message: Message, storage: Storage, settings: Settings
) -> None:
    user_id = message.from_user.id if message.from_user else 0
    if not _is_admin(user_id, settings):
        return

    stats = await storage.get_admin_stats()
    sent = await message.answer(
        format_admin_stats(stats),
        reply_markup=build_admin_keyboard(),
    )
    await storage.track_cleanup_messages(
        message.chat.id, [message.message_id, sent.message_id], user_id=user_id
    )


@router.callback_query(F.data.in_({"adm:open", "adm:ref"}))
async def cb_admin_stats(
    callback: CallbackQuery, storage: Storage, settings: Settings
) -> None:
    user_id = callback.from_user.id if callback.from_user else 0
    if not _is_admin(user_id, settings):
        await callback.answer("⛔ Нет доступа.", show_alert=False)
        return
    if not callback.message:
        await callback.answer()
        return

    stats = await storage.get_admin_stats()
    try:
        await callback.message.edit_text(
            format_admin_stats(stats),
            reply_markup=build_admin_keyboard(),
        )
    except TelegramBadRequest:
        pass
    await callback.answer("🔄 Обновлено" if callback.data == "adm:ref" else "")


@router.callback_query(F.data == "adm:sync")
async def cb_admin_sync(
    callback: CallbackQuery, storage: Storage, settings: Settings
) -> None:
    user_id = callback.from_user.id if callback.from_user else 0
    if not _is_admin(user_id, settings):
        await callback.answer("⛔ Нет доступа.", show_alert=False)
        return
    if not callback.message:
        await callback.answer()
        return

    if not storage.is_cloud_connected:
        await callback.answer("Облачная БД не настроена", show_alert=True)
        return

    flushed = await storage.flush_cloud_sync(timeout_sec=5.0)
    stats = await storage.get_admin_stats()
    try:
        await callback.message.edit_text(
            format_admin_stats(stats),
            reply_markup=build_admin_keyboard(),
        )
    except TelegramBadRequest:
        pass
    await callback.answer(
        "✅ Синхронизация завершена" if flushed else "⏳ Очередь ещё синхронизируется"
    )
