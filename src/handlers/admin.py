"""Admin-only statistics dashboard, top analytics & safe broadcast (strictly gated by settings.admin_ids)."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import time
from typing import Any

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.autopost import AutoChannelPublisher
from src.config import Settings
from src.curated_charts import CuratedPlaylistSpec
from src.keyboards import (
    build_admin_autopost_keyboard,
    build_admin_autopost_preview_keyboard,
    build_admin_keyboard,
    build_admin_playlists_keyboard,
)
from src.middlewares import PendingInputStore
from src.models import AdminStats, Track, format_compact_count, format_duration
from src.storage import Storage

LOGGER = logging.getLogger(__name__)

router = Router(name="admin")

# Pending confirmed broadcast text per admin user_id (mirrored in SQLite/Cloud KV)
_PENDING_BROADCAST_TEXT: dict[int, str] = {}
_BROADCAST_TEXT_KV_PREFIX = "admin_broadcast_pending:"
_BROADCAST_STATUS_KV_PREFIX = "admin_broadcast_status:"

# Active background broadcast jobs per admin user_id
_ACTIVE_BROADCAST_TASKS: dict[int, asyncio.Task[None]] = {}


async def wait_active_broadcasts(timeout: float | None = None) -> None:
    """Wait for all currently running background broadcast tasks to complete."""
    tasks = [t for t in _ACTIVE_BROADCAST_TASKS.values() if not t.done()]
    if not tasks:
        return
    if timeout is None:
        await asyncio.gather(*tasks, return_exceptions=True)
    else:
        await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True), timeout=timeout
        )


async def cancel_active_broadcasts() -> None:
    """Gracefully cancel all active background broadcast tasks on shutdown."""
    tasks = [t for t in _ACTIVE_BROADCAST_TASKS.values() if not t.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _ACTIVE_BROADCAST_TASKS.clear()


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


def _is_waiting_autopost_playlist(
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
    return act is not None and act.kind == "admin_ap_playlist"


def format_autopost_panel(summary: dict[str, Any]) -> str:
    channel = html.escape(str(summary.get("channel_id") or "—"))
    hours = ", ".join(f"{int(h):02d}:00" for h in (summary.get("hours_utc") or (9, 16)))
    playlists: list[CuratedPlaylistSpec] = list(summary.get("playlists") or [])
    is_custom = bool(summary.get("is_custom"))
    recent_cnt = int(summary.get("recent_count") or 0)
    skipped_cnt = int(summary.get("skipped_count") or 0)

    mode_tag = "пользовательский список" if is_custom else "стандартный пакет"
    lines = [
        "📡 <b>Автопостинг в канал</b>\n",
        f"📣 Канал: <b>{channel}</b>",
        f"🕒 Расписание (UTC): <b>{hours}</b>",
        f"📊 Опубликовано недавно: <b>{recent_cnt}</b> · Пропущено: <b>{skipped_cnt}</b>",
        f"\n🎧 <b>Источники Spotify</b> <i>({mode_tag})</i>:",
    ]
    for idx, pl in enumerate(playlists, start=1):
        star = " ⭐" if idx == 1 else ""
        lines.append(f"{idx}. <b>{html.escape(pl.label)}</b>{star}")
    lines.append(
        "\n<i>Приоритет сверху вниз. Каждый трек проходит строгую проверку оригинала "
        "(длительность, артист, без ремиксов и фейков).</i>"
    )
    return "\n".join(lines)


def format_autopost_preview(track: Track, badge: str, source_label: str) -> str:
    plays_txt = (
        f" · ▶️ {format_compact_count(track.play_count)}"
        if track.play_count > 0
        else ""
    )
    return (
        "👀 <b>Превью следующего поста</b>\n\n"
        f"{badge}\n"
        f"🎵 <b>{html.escape(track.display_name)}</b>\n"
        f"⏱ {format_duration(track.duration)}{plays_txt}\n"
        f"📋 Источник: <b>{html.escape(source_label)}</b>\n\n"
        "Опубликовать этот трек в канал или пропустить и подобрать следующий?"
    )


def format_autopost_playlists(
    playlists: list[CuratedPlaylistSpec], is_custom: bool
) -> str:
    mode_tag = "свои настройки" if is_custom else "по умолчанию"
    lines = [
        f"📋 <b>Плейлисты Spotify для канала</b> <i>({mode_tag})</i>\n",
        "Бот проверяет плейлисты по порядку сверху вниз — первый имеет высший приоритет:\n",
    ]
    for idx, pl in enumerate(playlists, start=1):
        lines.append(
            f"{idx}. <b>{html.escape(pl.label)}</b> "
            f"(<code>{html.escape(pl.playlist_id)}</code>)"
        )
    if len(playlists) > 1:
        lines.append("\n<i>Нажмите на плейлист ниже, чтобы убрать его из списка.</i>")
    return "\n".join(lines)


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
        reply_markup=build_admin_keyboard(
            show_autopost_btn=bool(settings.autopost_channel_id)
        ),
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
            reply_markup=build_admin_keyboard(
                show_autopost_btn=bool(settings.autopost_channel_id)
            ),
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


@router.callback_query(F.data == "adm:ap")
async def cb_admin_autopost_panel(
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
    if not callback.message:
        await callback.answer()
        return

    summary = await autoposter.get_status_summary()
    try:
        await callback.message.edit_text(
            format_autopost_panel(summary),
            reply_markup=build_admin_autopost_keyboard(
                skipped_count=int(summary.get("skipped_count") or 0)
            ),
        )
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.callback_query(F.data == "adm:ap_prev")
async def cb_admin_autopost_preview(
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
    if not callback.message:
        await callback.answer()
        return

    await callback.answer("🔎 Подбираю проверенный трек...")
    try:
        await callback.message.edit_text(
            "🔎 <b>Подбираю следующий трек из плейлистов Spotify...</b>\n"
            "<i>Проверяю наличие чистого оригинала без ремиксов...</i>"
        )
    except TelegramBadRequest:
        pass

    cand = await autoposter.preview_next_candidate(
        slot_kind="trending", remember_preview=True
    )
    if cand is None:
        summary = await autoposter.get_status_summary()
        try:
            await callback.message.edit_text(
                "⚠️ Не удалось подобрать свежий проверенный трек.\n"
                "Попробуйте сбросить пропуски или добавить другой плейлист Spotify.",
                reply_markup=build_admin_autopost_keyboard(
                    skipped_count=int(summary.get("skipped_count") or 0)
                ),
            )
        except TelegramBadRequest:
            pass
        return

    track, badge, source_label = cand
    try:
        await callback.message.edit_text(
            format_autopost_preview(track, badge, source_label),
            reply_markup=build_admin_autopost_preview_keyboard(),
        )
    except TelegramBadRequest:
        pass


@router.callback_query(F.data == "adm:ap_pub")
async def cb_admin_autopost_publish_preview(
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
    if not callback.message:
        await callback.answer()
        return

    await callback.answer("🚀 Публикую выбранный трек...")
    try:
        ok, track = await autoposter.publish_pending_preview()
        summary = await autoposter.get_status_summary()
        if ok and track is not None:
            text = (
                f"✅ Опубликовано в <b>{html.escape(str(settings.autopost_channel_id))}</b>:\n"
                f"🎵 <b>{html.escape(track.display_name)}</b>"
            )
        else:
            text = "⚠️ Не удалось опубликовать трек."
        await callback.message.edit_text(
            text,
            reply_markup=build_admin_autopost_keyboard(
                skipped_count=int(summary.get("skipped_count") or 0)
            ),
        )
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Preview publish failed: %s", exc)
        await callback.message.answer(
            f"❌ Ошибка публикации в <b>{html.escape(str(settings.autopost_channel_id))}</b>."
        )


@router.callback_query(F.data == "adm:ap_skip")
async def cb_admin_autopost_skip(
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
    if not callback.message:
        await callback.answer()
        return

    await callback.answer("⏭ Пропускаю, ищу следующий...")
    await autoposter.skip_pending_preview()

    cand = await autoposter.preview_next_candidate(
        slot_kind="trending", remember_preview=True
    )
    if cand is None:
        summary = await autoposter.get_status_summary()
        try:
            await callback.message.edit_text(
                "⚠️ Больше нет новых непросмотренных треков в текущих плейлистах.\n"
                "Добавьте ещё плейлист Spotify или сбросьте пропуски.",
                reply_markup=build_admin_autopost_keyboard(
                    skipped_count=int(summary.get("skipped_count") or 0)
                ),
            )
        except TelegramBadRequest:
            pass
        return

    track, badge, source_label = cand
    try:
        await callback.message.edit_text(
            format_autopost_preview(track, badge, source_label),
            reply_markup=build_admin_autopost_preview_keyboard(),
        )
    except TelegramBadRequest:
        pass


@router.callback_query(F.data == "adm:ap_pls")
async def cb_admin_autopost_playlists(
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
    if not callback.message:
        await callback.answer()
        return

    playlists, is_custom = await autoposter.get_active_playlists()
    try:
        await callback.message.edit_text(
            format_autopost_playlists(playlists, is_custom),
            reply_markup=build_admin_playlists_keyboard(playlists, is_custom=is_custom),
        )
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.callback_query(F.data == "adm:ap_add")
async def cb_admin_autopost_add_prompt(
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

    pending_inputs.set(user_id, "admin_ap_playlist")
    await callback.message.answer(
        "➕ <b>Добавить плейлист Spotify</b>\n\n"
        "Отправьте ссылку на публичный плейлист Spotify (например, "
        "<code>https://open.spotify.com/playlist/37i9dQZF1DX4JAvHpjipBk</code>).\n"
        "Он будет добавлен на <b>1-е место по приоритету</b>.\n"
        "Для отмены — /cancel."
    )
    await callback.answer()


@router.message(_is_waiting_autopost_playlist)
async def on_admin_autopost_playlist_input(
    message: Message,
    settings: Settings,
    pending_inputs: PendingInputStore,
    autoposter: AutoChannelPublisher | None = None,
) -> None:
    user_id = message.from_user.id if message.from_user else 0
    if not _is_admin(user_id, settings):
        return
    act = pending_inputs.pop(user_id)
    if act is None or not message.text:
        return
    if autoposter is None:
        await message.answer("⚠️ Автопостинг не инициализирован.")
        return

    status = await message.answer("🔎 Проверяю плейлист Spotify...")
    res = await autoposter.add_playlist(message.text.strip())
    if res is None:
        await status.edit_text(
            "❌ Не удалось прочитать плейлист Spotify.\n"
            "Убедитесь, что это публичная ссылка вида <code>https://open.spotify.com/playlist/...</code>."
        )
        return

    spec, count = res
    playlists, is_custom = await autoposter.get_active_playlists()
    count_txt = f" ({count} тр.)" if count > 0 else ""
    await status.edit_text(
        f"✅ Плейлист <b>{html.escape(spec.label)}</b>{count_txt} добавлен на 1-е место!\n\n"
        + format_autopost_playlists(playlists, is_custom),
        reply_markup=build_admin_playlists_keyboard(playlists, is_custom=is_custom),
    )


@router.callback_query(F.data.startswith("adm:ap_rm:"))
async def cb_admin_autopost_remove_playlist(
    callback: CallbackQuery,
    settings: Settings,
    autoposter: AutoChannelPublisher | None = None,
) -> None:
    user_id = callback.from_user.id if callback.from_user else 0
    if not _is_admin(user_id, settings):
        await callback.answer("⛔ Нет доступа.", show_alert=False)
        return
    if autoposter is None or not callback.message or not callback.data:
        await callback.answer()
        return

    idx_str = callback.data.rsplit(":", 1)[-1]
    if not idx_str.isdigit():
        await callback.answer()
        return
    ok, info = await autoposter.remove_playlist(int(idx_str))
    if not ok:
        await callback.answer(info, show_alert=True)
        return

    playlists, is_custom = await autoposter.get_active_playlists()
    try:
        await callback.message.edit_text(
            format_autopost_playlists(playlists, is_custom),
            reply_markup=build_admin_playlists_keyboard(playlists, is_custom=is_custom),
        )
    except TelegramBadRequest:
        pass
    await callback.answer(f"🗑 Убран: {info}")


@router.callback_query(F.data == "adm:ap_rst")
async def cb_admin_autopost_reset_playlists(
    callback: CallbackQuery,
    settings: Settings,
    autoposter: AutoChannelPublisher | None = None,
) -> None:
    user_id = callback.from_user.id if callback.from_user else 0
    if not _is_admin(user_id, settings):
        await callback.answer("⛔ Нет доступа.", show_alert=False)
        return
    if autoposter is None or not callback.message:
        await callback.answer()
        return

    await autoposter.reset_playlists()
    playlists, is_custom = await autoposter.get_active_playlists()
    try:
        await callback.message.edit_text(
            format_autopost_playlists(playlists, is_custom),
            reply_markup=build_admin_playlists_keyboard(playlists, is_custom=is_custom),
        )
    except TelegramBadRequest:
        pass
    await callback.answer("♻️ Плейлисты сброшены по умолчанию")


@router.callback_query(F.data == "adm:ap_clrskip")
async def cb_admin_autopost_clear_skipped(
    callback: CallbackQuery,
    settings: Settings,
    autoposter: AutoChannelPublisher | None = None,
) -> None:
    user_id = callback.from_user.id if callback.from_user else 0
    if not _is_admin(user_id, settings):
        await callback.answer("⛔ Нет доступа.", show_alert=False)
        return
    if autoposter is None or not callback.message:
        await callback.answer()
        return

    cleared = await autoposter.clear_skipped()
    summary = await autoposter.get_status_summary()
    try:
        await callback.message.edit_text(
            format_autopost_panel(summary),
            reply_markup=build_admin_autopost_keyboard(
                skipped_count=int(summary.get("skipped_count") or 0)
            ),
        )
    except TelegramBadRequest:
        pass
    await callback.answer(f"🧹 Сброшено пропусков: {cleared}")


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

    if storage.cloud_db is None:
        await callback.answer("Облачная БД не настроена", show_alert=True)
        return

    flushed = await storage.flush_cloud_sync(timeout_sec=5.0)
    stats = await storage.get_admin_stats()
    try:
        await callback.message.edit_text(
            format_admin_stats(stats),
            reply_markup=build_admin_keyboard(
                show_autopost_btn=bool(settings.autopost_channel_id)
            ),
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
    await storage.set_kv(f"{_BROADCAST_TEXT_KV_PREFIX}{user_id}", text)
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
    callback: CallbackQuery,
    settings: Settings,
    storage: Storage | None = None,
) -> None:
    user_id = callback.from_user.id if callback.from_user else 0
    if not _is_admin(user_id, settings):
        await callback.answer("⛔ Нет доступа.", show_alert=False)
        return
    _PENDING_BROADCAST_TEXT.pop(user_id, None)
    if storage is not None:
        await storage.set_kv(f"{_BROADCAST_TEXT_KV_PREFIX}{user_id}", "")
    if callback.message:
        try:
            await callback.message.edit_text("❌ Рассылка отменена.")
        except TelegramBadRequest:
            pass
    await callback.answer("Отменено")


async def _run_broadcast_job(
    *,
    admin_id: int,
    bot: Any,
    status_message: Any,
    storage: Storage,
    user_ids: list[int],
    text: str,
) -> None:
    total = len(user_ids)
    sent_ok = 0
    failed = 0
    safe_body = html.escape(text)
    last_progress_ts = time.monotonic()

    async def _save_status(state: str, processed: int) -> None:
        try:
            await storage.set_kv(
                f"{_BROADCAST_STATUS_KV_PREFIX}{admin_id}",
                json.dumps(
                    {
                        "status": state,
                        "total": total,
                        "processed": processed,
                        "sent_ok": sent_ok,
                        "failed": failed,
                        "updated_at": int(time.time()),
                    },
                    ensure_ascii=False,
                ),
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("Could not persist broadcast status: %s", exc)

    await _save_status("running", 0)
    try:
        for idx, uid in enumerate(user_ids, start=1):
            delivered = False
            for attempt in range(3):
                try:
                    await bot.send_message(chat_id=uid, text=safe_body)
                    delivered = True
                    break
                except TelegramRetryAfter as exc:
                    wait = max(0.0, float(exc.retry_after)) + 0.5
                    LOGGER.warning(
                        "Broadcast hit TelegramRetryAfter (%ss) for user %s; sleeping %.1fs",
                        exc.retry_after,
                        uid,
                        wait,
                    )
                    if attempt < 2:
                        await asyncio.sleep(wait)
                        continue
                    break
                except Exception:  # noqa: BLE001
                    break

            if delivered:
                sent_ok += 1
            else:
                failed += 1

            now_mono = time.monotonic()
            if idx < total and (idx % 25 == 0 or (now_mono - last_progress_ts) >= 4.0):
                last_progress_ts = now_mono
                await _save_status("running", idx)
                try:
                    await status_message.edit_text(
                        f"📢 Отправляю рассылку (<b>{idx}/{total}</b>)...\n"
                        f"📬 Доставлено: <b>{sent_ok}</b> · ⚠️ Ошибок/блок: <b>{failed}</b>"
                    )
                except Exception:  # noqa: BLE001
                    pass

            if idx < total:
                await asyncio.sleep(0.05)

        await _save_status("done", total)
        try:
            await status_message.edit_text(
                f"✅ <b>Рассылка завершена!</b>\n"
                f"📬 Доставлено: <b>{sent_ok}</b> · ⚠️ Ошибок/блок: <b>{failed}</b>"
            )
        except Exception:  # noqa: BLE001
            pass
    except asyncio.CancelledError:
        await _save_status("cancelled", sent_ok + failed)
        raise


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

    existing_task = _ACTIVE_BROADCAST_TASKS.get(user_id)
    if existing_task is not None and not existing_task.done():
        await callback.answer("⏳ Рассылка уже выполняется в фоне.", show_alert=True)
        return

    text = _PENDING_BROADCAST_TEXT.pop(user_id, None)
    if not text:
        stored = await storage.get_kv(f"{_BROADCAST_TEXT_KV_PREFIX}{user_id}")
        text = (stored or "").strip() or None
    await storage.set_kv(f"{_BROADCAST_TEXT_KV_PREFIX}{user_id}", "")

    if not text:
        await callback.answer("Текст рассылки устарел.", show_alert=True)
        return

    user_ids = await storage.get_all_user_ids()
    await callback.answer("📢 Запускаю рассылку в фоне...")
    try:
        await callback.message.edit_text(
            f"📢 Отправляю рассылку (<b>0/{len(user_ids)}</b>)..."
        )
    except TelegramBadRequest:
        pass

    task = asyncio.create_task(
        _run_broadcast_job(
            admin_id=user_id,
            bot=callback.bot,
            status_message=callback.message,
            storage=storage,
            user_ids=user_ids,
            text=text,
        ),
        name=f"admin_broadcast_{user_id}",
    )
    _ACTIVE_BROADCAST_TASKS[user_id] = task

    def _cleanup_done(done_task: asyncio.Task[None]) -> None:
        if _ACTIVE_BROADCAST_TASKS.get(user_id) is done_task:
            _ACTIVE_BROADCAST_TASKS.pop(user_id, None)

    task.add_done_callback(_cleanup_done)
