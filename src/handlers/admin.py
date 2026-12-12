"""Admin-only statistics dashboard, top analytics & safe broadcast (strictly gated by settings.admin_ids)."""

from __future__ import annotations

import asyncio
import html
import logging

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.autopost import AutoChannelPublisher
from src.config import Settings
from src.keyboards import build_admin_keyboard
from src.middlewares import PendingInputStore
from src.models import AdminStats
from src.storage import Storage

LOGGER = logging.getLogger(__name__)

router = Router(name="admin")

# Pending confirmed broadcast text per admin user_id
_PENDING_BROADCAST_TEXT: dict[int, str] = {}


def _is_admin(user_id: int | None, settings: Settings) -> bool:
    return bool(user_id and user_id in settings.admin_ids)


def _fmt_num(n: int) -> str:
    return f"{int(n):,}".replace(",", " ")


def _is_waiting_broadcast_text(
    message: Message,
    settings: Settings | None = None,
    pending_inputs: PendingInputStore | None = None,
) -> bool:
    if (
        not message.from_user
        or not message.text
        or message.text.startswith("/")
        or pending_inputs is None
        or settings is None
    ):
        return False
    if not _is_admin(message.from_user.id, settings):
        return False
    act = pending_inputs.peek(message.from_user.id)
    return act is not None and act.kind == "admin_broadcast"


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


@router.callback_query(F.data == "adm:top")
async def cb_admin_top(
    callback: CallbackQuery, storage: Storage, settings: Settings
) -> None:
    user_id = callback.from_user.id if callback.from_user else 0
    if not _is_admin(user_id, settings):
        await callback.answer("⛔ Нет доступа.", show_alert=False)
        return
    if not callback.message:
        await callback.answer()
        return

    top_tracks, top_queries = await asyncio.gather(
        storage.get_admin_top_tracks(hours=168, limit=8),
        storage.get_admin_top_queries(hours=168, limit=6),
    )
    lines = ["🔥 <b>Аналитика за 7 дней</b>\n"]
    if top_tracks:
        lines.append("<b>Топ скачиваний:</b>")
        for idx, (tr, cnt) in enumerate(top_tracks, start=1):
            lines.append(f"{idx}. {html.escape(tr.display_name)} — <b>{cnt}</b>")
    else:
        lines.append("<i>Пока нет скачиваний за последние 7 дней.</i>")

    if top_queries:
        lines.append("\n<b>Топ поисковых запросов:</b>")
        for idx, (q, cnt) in enumerate(top_queries, start=1):
            lines.append(f"{idx}. <code>{html.escape(q)}</code> — <b>{cnt}</b>")

    try:
        await callback.message.edit_text(
            "\n".join(lines),
            reply_markup=build_admin_keyboard(show_back=True),
        )
    except TelegramBadRequest:
        pass
    await callback.answer()


_SOURCE_LABELS: dict[str, str] = {
    "direct": "🔍 Прямой вход / Поиск",
    "ref": "👥 Реферальные ссылки",
    "match": "💘 Совместимость вкусов",
    "playlist": "📂 Общие плейлисты",
    "track": "🎵 Поделиться треком",
    "group": "💬 Групповые чаты",
    "channel": "📡 Автопилотный канал",
    "inline": "⚡ Быстрая отправка",
    "web": "🌐 Веб-лендинг (SEO)",
}


@router.callback_query(F.data == "adm:growth")
async def cb_admin_growth(
    callback: CallbackQuery, storage: Storage, settings: Settings
) -> None:
    user_id = callback.from_user.id if callback.from_user else 0
    if not _is_admin(user_id, settings):
        await callback.answer("⛔ Нет доступа.", show_alert=False)
        return
    if not callback.message:
        await callback.answer()
        return

    sources, top_refs, total_refs = await storage.get_admin_growth_analytics(days=30)
    lines = [
        "📈 <b>Рост и источники трафика (30 дней)</b>\n",
        f"👥 Всего пришло по приглашениям: <b>{_fmt_num(total_refs)}</b>",
    ]
    if settings.autopost_channel_id:
        lines.append(
            f"📡 Автопостинг в канал: <b>{html.escape(settings.autopost_channel_id)}</b> · 🟢 активен"
        )
    else:
        lines.append("📡 Автопостинг в канал: <i>не подключён (AUTOPOST_CHANNEL_ID)</i>")

    if sources:
        lines.append("\n<b>Откуда пришли новые пользователи:</b>")
        for src, cnt in sources:
            lbl = _SOURCE_LABELS.get(src, f"• {html.escape(src)}")
            lines.append(f"{lbl} — <b>{_fmt_num(cnt)}</b>")

    if top_refs:
        lines.append("\n🏆 <b>Топ приглашающих:</b>")
        for idx, (name, cnt) in enumerate(top_refs[:5], start=1):
            lines.append(f"{idx}. {html.escape(name)} — <b>{cnt}</b>")

    try:
        await callback.message.edit_text(
            "\n".join(lines),
            reply_markup=build_admin_keyboard(
                show_back=True, show_autopost_btn=bool(settings.autopost_channel_id)
            ),
        )
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.callback_query(F.data == "adm:post_now")
async def cb_admin_autopost_now(
    callback: CallbackQuery,
    settings: Settings,
    autoposter: AutoChannelPublisher | None = None,
) -> None:
    user_id = callback.from_user.id if callback.from_user else 0
    if not _is_admin(user_id, settings):
        await callback.answer("⛔ Нет доступа.", show_alert=False)
        return
    if autoposter is None or not autoposter.enabled:
        await callback.answer("Канал автопостинга не настроен.", show_alert=True)
        return
    await callback.answer("🚀 Публикую трек дня в канал...")
    try:
        ok = await autoposter.publish_once(slot_kind="trending")
        if callback.message:
            await callback.message.answer(
                f"✅ Пост опубликован в <b>{html.escape(str(settings.autopost_channel_id))}</b>!"
                if ok
                else "⚠️ Не удалось подобрать трек для публикации."
            )
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Manual autopost failed: %s", exc)
        if callback.message:
            await callback.message.answer(
                f"❌ Ошибка публикации в <b>{html.escape(str(settings.autopost_channel_id))}</b>.\n"
                "Убедитесь, что бот добавлен администратором канала с правом публикации постов."
            )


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


@router.callback_query(F.data == "adm:bc")
async def cb_admin_broadcast_prompt(
    callback: CallbackQuery,
    settings: Settings,
    pending_inputs: PendingInputStore,
) -> None:
    user_id = callback.from_user.id if callback.from_user else 0
    if not _is_admin(user_id, settings):
        await callback.answer("⛔ Нет доступа.", show_alert=False)
        return
    if not callback.message:
        await callback.answer()
        return

    pending_inputs.set(user_id, "admin_broadcast")
    await callback.message.answer(
        "📢 <b>Рассылка пользователям</b>\n\n"
        "Отправьте текст сообщения для предпросмотра (перед отправкой потребуется подтверждение).\n"
        "Для отмены — /cancel."
    )
    await callback.answer()


@router.message(_is_waiting_broadcast_text)
async def on_admin_broadcast_text(
    message: Message,
    storage: Storage,
    settings: Settings,
    pending_inputs: PendingInputStore,
) -> None:
    user_id = message.from_user.id if message.from_user else 0
    if not _is_admin(user_id, settings):
        return
    act = pending_inputs.pop(user_id)
    if act is None or not message.text:
        return

    text = message.text.strip()
    if not text:
        await message.answer("⚠️ Пустое сообщение отменено.")
        return

    _PENDING_BROADCAST_TEXT[user_id] = text
    user_ids = await storage.get_all_user_ids()
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"✅ Отправить ({len(user_ids)} чел.)",
                    callback_data="adm:bc_send",
                ),
                InlineKeyboardButton(text="❌ Отмена", callback_data="adm:bc_cancel"),
            ]
        ]
    )
    await message.answer(
        f"📢 <b>Предпросмотр рассылки</b> (получателей: <b>{len(user_ids)}</b>):\n\n"
        f"{html.escape(text)}",
        reply_markup=kb,
    )


@router.callback_query(F.data == "adm:bc_cancel")
async def cb_admin_broadcast_cancel(
    callback: CallbackQuery, settings: Settings
) -> None:
    user_id = callback.from_user.id if callback.from_user else 0
    if not _is_admin(user_id, settings):
        await callback.answer("⛔ Нет доступа.", show_alert=False)
        return
    _PENDING_BROADCAST_TEXT.pop(user_id, None)
    if callback.message:
        try:
            await callback.message.edit_text("❌ Рассылка отменена.")
        except TelegramBadRequest:
            pass
    await callback.answer("Отменено")


@router.callback_query(F.data == "adm:bc_send")
async def cb_admin_broadcast_execute(
    callback: CallbackQuery, storage: Storage, settings: Settings
) -> None:
    user_id = callback.from_user.id if callback.from_user else 0
    if not _is_admin(user_id, settings):
        await callback.answer("⛔ Нет доступа.", show_alert=False)
        return
    if not callback.message:
        await callback.answer()
        return

    text = _PENDING_BROADCAST_TEXT.pop(user_id, None)
    if not text:
        await callback.answer("Текст рассылки устарел.", show_alert=True)
        return

    user_ids = await storage.get_all_user_ids()
    await callback.answer("📢 Запускаю рассылку...")
    try:
        await callback.message.edit_text(
            f"📢 Отправляю рассылку (<b>0/{len(user_ids)}</b>)..."
        )
    except TelegramBadRequest:
        pass

    sent_ok = 0
    failed = 0
    safe_body = html.escape(text)
    for uid in user_ids:
        try:
            await callback.bot.send_message(chat_id=uid, text=safe_body)
            sent_ok += 1
        except TelegramRetryAfter as exc:
            await asyncio.sleep(min(float(exc.retry_after) + 0.5, 10.0))
            try:
                await callback.bot.send_message(chat_id=uid, text=safe_body)
                sent_ok += 1
            except Exception:  # noqa: BLE001
                failed += 1
        except Exception:  # noqa: BLE001
            failed += 1
        await asyncio.sleep(0.05)

    try:
        await callback.message.edit_text(
            f"✅ <b>Рассылка завершена!</b>\n"
            f"📬 Доставлено: <b>{sent_ok}</b> · ⚠️ Ошибок/блок: <b>{failed}</b>"
        )
    except TelegramBadRequest:
        pass
