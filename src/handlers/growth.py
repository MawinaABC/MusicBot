"""Autonomous viral growth loops: Taste Match (Blend), Referrals & Perks, and 1-tap Share Cards."""

from __future__ import annotations

import hashlib
import html
import logging
from urllib.parse import quote

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.config import DEFAULT_AUTOPOST_CHANNEL, DEFAULT_BOT_USERNAME, Settings
from src.handlers.search import _format_search_header
from src.keyboards import build_search_keyboard
from src.middlewares import PendingInputStore
from src.models import TARGET_QUALITY, Track, render_progress_bar
from src.music_service import MusicService
from src.storage import Storage

LOGGER = logging.getLogger(__name__)

router = Router(name="growth")


def _is_waiting_match_onboard(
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
    return act is not None and act.kind == "match_onboard"


def compute_taste_compatibility(
    user_a: int,
    user_b: int,
    artists_a: dict[str, int],
    genres_a: dict[str, int],
    tracks_a: list[Track],
    artists_b: dict[str, int],
    genres_b: dict[str, int],
    tracks_b: list[Track],
) -> tuple[int, str, list[str], list[Track]]:
    """Compute a fun, authentic music taste compatibility score (38..99%) and Blend tracklist."""
    norm_a = {k.lower(): k for k in artists_a}
    norm_b = {k.lower(): k for k in artists_b}
    shared_artist_keys = set(norm_a.keys()) & set(norm_b.keys())
    shared_artists = [norm_a[k] for k in sorted(shared_artist_keys)]

    gen_a = {k.lower() for k in genres_a}
    gen_b = {k.lower() for k in genres_b}
    shared_genres = gen_a & gen_b

    keys_a = {t.key for t in tracks_a}
    keys_b = {t.key for t in tracks_b}
    shared_tracks = keys_a & keys_b

    # Deterministic pair baseline (42..64) so every pair gets a stable starting vibe
    pair_lo, pair_hi = sorted((int(user_a), int(user_b)))
    digest = hashlib.sha256(f"match:{pair_lo}:{pair_hi}".encode("utf-8")).digest()
    base = 42 + (digest[0] % 23)

    artist_union = max(1, len(set(norm_a.keys()) | set(norm_b.keys())))
    genre_union = max(1, len(gen_a | gen_b))
    track_union = max(1, len(keys_a | keys_b))

    bonus = (
        int(round(32.0 * (len(shared_artist_keys) / artist_union)))
        + min(18, len(shared_artist_keys) * 6)
        + int(round(14.0 * (len(shared_genres) / genre_union)))
        + int(round(20.0 * (len(shared_tracks) / track_union)))
    )
    score = max(38, min(99, base + bonus))

    if score >= 88:
        verdict = "🔥 Музыкальные родственные души!"
    elif score >= 75:
        verdict = "💫 Идеальный дуэт для одной колонки!"
    elif score >= 62:
        verdict = "🎧 Отличный общий вайб — есть что послушать вместе!"
    else:
        verdict = "🌈 Разные вкусы — откроете друг другу много нового!"

    # Interleave tracks from both users into a deduplicated Blend Mix
    blend: list[Track] = []
    seen: set[str] = set()
    max_len = max(len(tracks_a), len(tracks_b))
    for i in range(max_len):
        for pool in (tracks_a, tracks_b):
            if i < len(pool):
                tr = pool[i]
                if tr.key not in seen:
                    seen.add(tr.key)
                    blend.append(tr)
        if len(blend) >= 18:
            break

    return score, verdict, shared_artists[:5], blend


def _build_match_invite_markup(bot_username: str, user_id: int) -> InlineKeyboardMarkup:
    clean_bot = (bot_username or DEFAULT_BOT_USERNAME).lstrip("@")
    link = f"https://t.me/{clean_bot}?start=match_{user_id}"
    share_text = "Узнай, на сколько % совпадают наши музыкальные вкусы и собери наш общий плейлист! 🎧"
    tg_share = f"https://t.me/share/url?url={quote(link, safe='')}&text={quote(share_text, safe='')}"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📤 Отправить тест другу", url=tg_share)],
            [InlineKeyboardButton(text="🏠 Главное меню", callback_data="hub:home")],
        ]
    )


def format_referral_text(bot_username: str, user_id: int, refs_count: int) -> str:
    clean_bot = (bot_username or DEFAULT_BOT_USERNAME).lstrip("@")
    link = f"https://t.me/{clean_bot}?start=ref_{user_id}"
    bar = render_progress_bar(min(1.0, refs_count / 5.0), width=10)

    p1 = "✅" if refs_count >= 1 else "🔒"
    p3 = "✅" if refs_count >= 3 else "🔒"
    p5 = "✅" if refs_count >= 5 else "🔒"

    return (
        "👥 <b>Приглашай друзей — открывай бонусы!</b>\n\n"
        f"Приглашено друзей: <b>{refs_count}</b>\n"
        f"<code>[{bar}]</code> <b>{min(refs_count, 5)}/5</b>\n\n"
        f"{p1} <b>1 друг:</b> отправка до 30 треков за раз + значок «🌟 Амбассадор»\n"
        f"{p3} <b>3 друга:</b> поиск списков до 20 песен за раз\n"
        f"{p5} <b>5 друзей:</b> отключение подписи бота на треках + статус «👑 VIP Меломан»\n\n"
        f"🔗 Твоя ссылка:\n<code>{html.escape(link)}</code>"
    )


def build_referral_keyboard(
    bot_username: str,
    user_id: int,
    channel_tag: str | None = DEFAULT_AUTOPOST_CHANNEL,
) -> InlineKeyboardMarkup:
    clean_bot = (bot_username or DEFAULT_BOT_USERNAME).lstrip("@")
    ref_link = f"https://t.me/{clean_bot}?start=ref_{user_id}"
    share_text = "Находка! Бот ищет и скачивает любую музыку в 1 клик, делает Slowed/8D/минусовки и кружочки 🎧"
    tg_share = f"https://t.me/share/url?url={quote(ref_link, safe='')}&text={quote(share_text, safe='')}"
    add_group_url = f"https://t.me/{clean_bot}?startgroup=true"
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="📤 Пригласить друга", url=tg_share)],
        [InlineKeyboardButton(text="💘 Тест совместимости вкусов", callback_data="hub:match")],
        [InlineKeyboardButton(text="➕ Добавить бота в группу", url=add_group_url)],
    ]
    if channel_tag and channel_tag.startswith("@"):
        ch_clean = channel_tag.lstrip("@")
        rows.append(
            [InlineKeyboardButton(text=f"📡 Канал с хитами @{ch_clean}", url=f"https://t.me/{ch_clean}")]
        )
    rows.append([InlineKeyboardButton(text="🏠 Главное меню", callback_data="hub:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def notify_referrer_joined(
    bot: Bot, referrer_id: int, new_friend_name: str, total_refs: int
) -> None:
    """Silently congratulate a referrer when a friend joins via their link (non-blocking)."""
    if not referrer_id or total_refs <= 0:
        return
    bonus_line = ""
    if total_refs == 1:
        bonus_line = "\n\n🎉 <b>Открыт бонус:</b> пакетная отправка до 30 треков + значок «🌟 Амбассадор»!"
    elif total_refs == 3:
        bonus_line = "\n\n🎉 <b>Открыт бонус:</b> поиск списков до 20 песен за раз!"
    elif total_refs == 5:
        bonus_line = "\n\n👑 <b>Открыт VIP-бонус:</b> в настройках теперь можно отключить подпись бота на треках!"
    try:
        await bot.send_message(
            chat_id=referrer_id,
            text=(
                f"🎉 <b>{html.escape(new_friend_name)}</b> присоединился к боту по твоей ссылке!\n"
                f"👥 Всего приглашено друзей: <b>{total_refs}</b>{bonus_line}"
            ),
        )
    except Exception:  # noqa: BLE001
        pass


async def _send_match_result(
    target: Message,
    user_id: int,
    friend_id: int,
    friend_name: str,
    storage: Storage,
    settings: Settings,
    bot_username: str,
    extra_user_tracks: list[Track] | None = None,
) -> None:
    artists_f, genres_f, tracks_f = await storage.get_user_taste_profile(friend_id)
    artists_u, genres_u, tracks_u = await storage.get_user_taste_profile(user_id)

    if extra_user_tracks:
        for tr in extra_user_tracks:
            if tr.artist:
                artists_u[tr.artist] = artists_u.get(tr.artist, 0) + 2
            if tr.genre:
                genres_u[tr.genre] = genres_u.get(tr.genre, 0) + 1
        seen_u = {t.key for t in tracks_u}
        tracks_u = [*tracks_u, *[t for t in extra_user_tracks if t.key not in seen_u]]

    score, verdict, shared_artists, blend_tracks = compute_taste_compatibility(
        user_id,
        friend_id,
        artists_u,
        genres_u,
        tracks_u,
        artists_f,
        genres_f,
        tracks_f,
    )
    bar = render_progress_bar(score / 100.0, width=10)
    lines = [
        f"💘 <b>Совместимость вкусов с {html.escape(friend_name)}</b>",
        f"<code>[{bar}]</code> <b>{score}%</b>",
        f"<i>{verdict}</i>",
    ]
    if shared_artists:
        lines.append(
            "🎵 Общие исполнители: <b>" + ", ".join(html.escape(a) for a in shared_artists) + "</b>"
        )

    clean_bot = (bot_username or DEFAULT_BOT_USERNAME).lstrip("@")
    my_link = f"https://t.me/{clean_bot}?start=match_{user_id}"
    share_txt = f"Наша музыкальная совместимость — {score}%! Проверь, на сколько % совпадают наши вкусы 🎧"
    tg_share = f"https://t.me/share/url?url={quote(my_link, safe='')}&text={quote(share_txt, safe='')}"

    if blend_tracks:
        user_cfg = await storage.get_user_settings(user_id, TARGET_QUALITY)
        title = f"🔥 Общий микс с {friend_name}"
        sid = await storage.create_search_session(
            user_id=user_id,
            query=title,
            provider="soundcloud",
            track_keys=[t.key for t in blend_tracks],
            allow_batch=True,
            source_label=title,
        )
        lines.append("")
        lines.append(f"<b>{html.escape(title)}</b> ({len(blend_tracks)} тр.) — нажми на трек:")
        kb = build_search_keyboard(
            sid=sid,
            tracks=blend_tracks,
            page=0,
            page_size=settings.page_size,
            auto_clean=user_cfg.auto_clean,
            show_filters=False,
            allow_batch=True,
        )
        kb.inline_keyboard.insert(
            -1,
            [InlineKeyboardButton(text="📤 Проверить с другим другом", url=tg_share)],
        )
        sent = await target.answer("\n".join(lines), reply_markup=kb)
    else:
        sent = await target.answer(
            "\n".join(lines) + "\n\nПослушайте пару треков, чтобы я собрал ваш общий микс!",
            reply_markup=_build_match_invite_markup(clean_bot, user_id),
        )

    await storage.track_cleanup_messages(
        target.chat.id, [sent.message_id], user_id=user_id
    )


async def run_taste_match_entry(
    message: Message,
    user_id: int,
    friend_id: int,
    storage: Storage,
    settings: Settings,
    bot_username: str,
    pending_inputs: PendingInputStore | None = None,
) -> None:
    """Handle /start match_<friend_id> deep-link with frictionless onboarding for new users."""
    clean_bot = (bot_username or DEFAULT_BOT_USERNAME).lstrip("@")
    if user_id == friend_id:
        sent = await message.answer(
            "💘 <b>Тест музыкальной совместимости</b>\n\n"
            "Отправь эту ссылку другу — и мы узнаем, на сколько % совпадают ваши вкусы, "
            "а ещё соберём общий плейлист на двоих!",
            reply_markup=_build_match_invite_markup(clean_bot, user_id),
        )
        await storage.track_cleanup_messages(
            message.chat.id, [message.message_id, sent.message_id], user_id=user_id
        )
        return

    friend_name = await storage.get_user_display_name(friend_id)
    _art_u, _gen_u, tracks_u = await storage.get_user_taste_profile(user_id, limit=5)

    # New user without history -> instant 1-step onboarding!
    if not tracks_u and pending_inputs is not None:
        pending_inputs.set(user_id, "match_onboard", payload=str(friend_id))
        sent = await message.answer(
            f"💘 <b>{html.escape(friend_name)}</b> предлагает проверить музыкальную совместимость!\n\n"
            "Напиши имя своего любимого исполнителя или название песни — "
            "я сразу посчитаю <b>% совпадения</b> и соберу ваш <b>общий микс на двоих</b> 🎧"
        )
        await storage.track_cleanup_messages(
            message.chat.id, [message.message_id, sent.message_id], user_id=user_id
        )
        return

    await _send_match_result(
        message, user_id, friend_id, friend_name, storage, settings, clean_bot
    )


@router.message(_is_waiting_match_onboard)
async def on_match_onboard_input(
    message: Message,
    music_service: MusicService,
    storage: Storage,
    settings: Settings,
    pending_inputs: PendingInputStore,
    bot_username: str | None = None,
) -> None:
    user_id = message.from_user.id if message.from_user else 0
    act = pending_inputs.pop(user_id)
    if act is None or not message.text or not act.payload.isdigit():
        return
    friend_id = int(act.payload)
    fav_query = " ".join(message.text.strip().split())
    if len(fav_query) < 2:
        pending_inputs.set(user_id, "match_onboard", payload=str(friend_id))
        await message.answer("Напиши хотя бы 2 символа (например: <code>Кино</code> или <code>The Weeknd</code>).")
        return

    friend_name = await storage.get_user_display_name(friend_id)
    res = await music_service.search_rich(fav_query, limit=6)
    clean_bot = bot_username or ""
    if not clean_bot:
        try:
            me = await message.bot.get_me()
            clean_bot = me.username or DEFAULT_BOT_USERNAME
        except Exception:  # noqa: BLE001
            clean_bot = DEFAULT_BOT_USERNAME

    await _send_match_result(
        message,
        user_id,
        friend_id,
        friend_name,
        storage,
        settings,
        clean_bot,
        extra_user_tracks=res.tracks[:6],
    )


@router.message(Command("match"))
async def cmd_match(
    message: Message, storage: Storage, bot_username: str | None = None
) -> None:
    user_id = message.from_user.id if message.from_user else 0
    uname = bot_username
    if not uname:
        me = await message.bot.get_me()
        uname = me.username or DEFAULT_BOT_USERNAME
    sent = await message.answer(
        "💘 <b>Совместимость музыкальных вкусов</b>\n\n"
        "Отправь ссылку другу или второй половинке — бот сравнит вашу музыку, "
        "покажет <b>% совпадения</b> и соберёт <b>общий плейлист на двоих</b>!",
        reply_markup=_build_match_invite_markup(uname, user_id),
    )
    await storage.track_cleanup_messages(
        message.chat.id, [message.message_id, sent.message_id], user_id=user_id
    )


@router.callback_query(F.data == "hub:match")
async def cb_hub_match(
    callback: CallbackQuery, bot_username: str | None = None
) -> None:
    if not callback.message:
        await callback.answer()
        return
    uname = bot_username
    if not uname:
        me = await callback.bot.get_me()
        uname = me.username or DEFAULT_BOT_USERNAME
    try:
        await callback.message.edit_text(
            "💘 <b>Совместимость музыкальных вкусов</b>\n\n"
            "Отправь ссылку другу или второй половинке — бот сравнит вашу музыку, "
            "покажет <b>% совпадения</b> и соберёт <b>общий плейлист на двоих</b>!",
            reply_markup=_build_match_invite_markup(uname, callback.from_user.id),
        )
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.message(Command("invite", "ref"))
async def cmd_invite(
    message: Message, storage: Storage, bot_username: str | None = None
) -> None:
    user_id = message.from_user.id if message.from_user else 0
    uname = bot_username
    if not uname:
        me = await message.bot.get_me()
        uname = me.username or DEFAULT_BOT_USERNAME
    refs = await storage.get_user_referrals_count(user_id)
    sent = await message.answer(
        format_referral_text(uname, user_id, refs),
        reply_markup=build_referral_keyboard(uname, user_id),
    )
    await storage.track_cleanup_messages(
        message.chat.id, [message.message_id, sent.message_id], user_id=user_id
    )


@router.callback_query(F.data == "hub:ref")
async def cb_hub_ref(
    callback: CallbackQuery, storage: Storage, bot_username: str | None = None
) -> None:
    if not callback.message:
        await callback.answer()
        return
    uname = bot_username
    if not uname:
        me = await callback.bot.get_me()
        uname = me.username or DEFAULT_BOT_USERNAME
    refs = await storage.get_user_referrals_count(callback.from_user.id)
    try:
        await callback.message.edit_text(
            format_referral_text(uname, callback.from_user.id, refs),
            reply_markup=build_referral_keyboard(uname, callback.from_user.id),
        )
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.callback_query(F.data.startswith("shr:t:"))
async def cb_share_track(
    callback: CallbackQuery,
    storage: Storage,
    bot_username: str | None = None,
) -> None:
    """Create a 1-tap shareable track card with embedded referral attribution."""
    if not callback.message or not callback.data:
        await callback.answer()
        return
    track_key = callback.data.split(":", 2)[2]
    track = await storage.get_track(track_key)
    if not track:
        await callback.answer("Трек не найден.", show_alert=True)
        return
    uname = bot_username
    if not uname:
        me = await callback.bot.get_me()
        uname = me.username or DEFAULT_BOT_USERNAME
    clean_bot = uname.lstrip("@")
    user_id = callback.from_user.id
    dl_link = f"https://t.me/{clean_bot}?start=dl_{track.key}_r{user_id}"
    share_txt = f"Послушай этот трек: {track.display_name} 🎵"
    tg_share = f"https://t.me/share/url?url={quote(dl_link, safe='')}&text={quote(share_txt, safe='')}"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📤 Отправить другу в 1 клик", url=tg_share)],
            [InlineKeyboardButton(text="🗑 Закрыть", callback_data="close")],
        ]
    )
    sent = await callback.message.answer(
        f"🎁 <b>Поделиться треком</b>\n🎵 {html.escape(track.display_name)}\n\n"
        "Друг получит песню в одно касание!",
        reply_markup=kb,
    )
    await storage.track_cleanup_messages(
        callback.message.chat.id, [sent.message_id], user_id=user_id
    )
    await callback.answer()


@router.callback_query(F.data == "stats:share")
async def cb_share_stats_card(
    callback: CallbackQuery,
    storage: Storage,
    bot_username: str | None = None,
) -> None:
    """Generate a sleek shareable musical profile card for forwarding to friends/chats."""
    if not callback.message:
        await callback.answer()
        return
    user_id = callback.from_user.id
    stats = await storage.get_user_stats(user_id)
    uname = bot_username
    if not uname:
        me = await callback.bot.get_me()
        uname = me.username or DEFAULT_BOT_USERNAME
    clean_bot = uname.lstrip("@")

    top_art = ", ".join(a for a, _ in stats.top_artists[:3]) if stats.top_artists else "в поиске любимых"
    mins = stats.total_duration_sec // 60
    time_str = f"{mins // 60} ч {mins % 60} мин" if mins >= 60 else f"{mins} мин"
    match_link = f"https://t.me/{clean_bot}?start=match_{user_id}"
    share_txt = (
        f"🎧 Моя музыкальная статистика:\n"
        f"• Треков прослушано: {stats.total_downloads}\n"
        f"• Времени с музыкой: {time_str}\n"
        f"• Топ артисты: {top_art}\n\n"
        f"Проверь нашу музыкальную совместимость!"
    )
    tg_share = f"https://t.me/share/url?url={quote(match_link, safe='')}&text={quote(share_txt, safe='')}"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📤 Отправить друзьям", url=tg_share)],
            [InlineKeyboardButton(text="🗑 Закрыть", callback_data="close")],
        ]
    )
    sent = await callback.message.answer(
        f"✨ <b>Твоя карточка готова к отправке!</b>\n\n"
        f"<i>{html.escape(share_txt)}</i>",
        reply_markup=kb,
    )
    await storage.track_cleanup_messages(
        callback.message.chat.id, [sent.message_id], user_id=user_id
    )
    await callback.answer()
