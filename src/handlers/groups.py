"""Group Chat DJ: auto-welcome on bot join and /groupauto link-delivery toggle."""

from __future__ import annotations

import html
import logging

from aiogram import F, Router
from aiogram.enums import ChatMemberStatus
from aiogram.filters import Command
from aiogram.types import (
    ChatMemberUpdated,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from src.config import DEFAULT_BOT_USERNAME
from src.storage import Storage

LOGGER = logging.getLogger(__name__)

router = Router(name="groups")


def _build_group_welcome_text(bot_username: str) -> str:
    clean = html.escape((bot_username or DEFAULT_BOT_USERNAME).lstrip("@"))
    return (
        "🎧 <b>Привет! Я музыкальный бот для вашего чата.</b>\n\n"
        "Что я умею прямо здесь:\n"
        "• 🔗 Скиньте ссылку на песню — сразу пришлю аудио в чат\n"
        f"• 🔎 Напишите <code>/play название</code> или <code>@{clean} песня</code>\n"
        "• 🎙 Ответьте мне голосовым или видео — узнаю, что за трек\n\n"
        "<i>Админы чата могут отключить авто-ответ на ссылки командой /groupauto.</i>"
    )


@router.my_chat_member()
async def on_bot_added_to_group(
    event: ChatMemberUpdated,
    bot_username: str | None = None,
) -> None:
    """Send ONE crisp welcome card when the bot is added to a group or supergroup."""
    chat = getattr(event, "chat", None)
    if chat is None or getattr(chat, "type", "private") not in {"group", "supergroup"}:
        return

    old_status = getattr(getattr(event, "old_chat_member", None), "status", None)
    new_status = getattr(getattr(event, "new_chat_member", None), "status", None)
    joined_states = {ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR}
    left_states = {ChatMemberStatus.LEFT, ChatMemberStatus.KICKED, ChatMemberStatus.RESTRICTED}

    if new_status not in joined_states or old_status not in left_states:
        return

    uname = bot_username
    if not uname:
        try:
            me = await event.bot.get_me()
            uname = me.username or DEFAULT_BOT_USERNAME
        except Exception:  # noqa: BLE001
            uname = DEFAULT_BOT_USERNAME
    clean_bot = uname.lstrip("@")

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🎧 Открыть личную библиотеку",
                    url=f"https://t.me/{clean_bot}?start=grp",
                )
            ]
        ]
    )
    try:
        await event.bot.send_message(
            chat_id=chat.id,
            text=_build_group_welcome_text(clean_bot),
            reply_markup=kb,
        )
    except Exception as exc:  # noqa: BLE001
        LOGGER.debug("Group welcome skipped for chat %s: %s", chat.id, exc)


@router.message(Command("groupauto"))
async def cmd_group_auto_links(message: Message, storage: Storage) -> None:
    """Allow group admins to toggle automatic MP3 replies for music links in group chats."""
    chat_type = getattr(message.chat, "type", "private")
    if chat_type not in {"group", "supergroup"}:
        await message.answer("Эта команда работает в групповых чатах.")
        return

    # Verify admin permissions in group when possible
    user_id = message.from_user.id if message.from_user else 0
    if user_id and hasattr(message.bot, "get_chat_member"):
        try:
            member = await message.bot.get_chat_member(message.chat.id, user_id)
            status = getattr(member, "status", None)
            if status not in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR}:
                await message.answer("⚠️ Изменять настройки чата могут только администраторы.")
                return
        except Exception:  # noqa: BLE001
            pass

    new_state = await storage.toggle_group_auto_links(message.chat.id)
    if new_state:
        await message.answer(
            "🔗 <b>Авто-отправка треков по ссылкам ВКЛ.</b>\n"
            "Теперь бот будет сразу присылать аудио в ответ на музыкальные ссылки в этом чате."
        )
    else:
        await message.answer(
            "🔗 <b>Авто-отправка треков по ссылкам ВЫКЛ.</b>\n"
            "Бот будет отвечать в чате только на команды <code>/play</code>, <code>/search</code> и упоминания."
        )
