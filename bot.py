"""Entrypoint for the Telegram Music Search & Download Bot."""

from __future__ import annotations

import asyncio
import logging
import sys

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from src.config import load_settings
from src.downloader import Downloader
from src.handlers import inline, search, start
from src.http_client import HttpClient
from src.keep_alive import KeepAliveTask
from src.music_service import MusicService
from src.storage import Storage
from src.web import run_polling, run_webhook


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)


async def main() -> None:
    setup_logging()
    settings = load_settings(require_token=True)

    storage = Storage(settings.db_path)
    await storage.init()

    http_client = HttpClient()
    music_service = MusicService(
        storage=storage, proxy_url=settings.proxy_url, http_client=http_client
    )
    downloader = Downloader(
        settings=settings,
        soundcloud=music_service.soundcloud,
        hitmo=music_service.hitmo,
        muzofond=music_service.muzofond,
        audius=music_service.audius,
        http_client=http_client,
        cooldown=music_service.cooldown,
    )
    keep_alive = KeepAliveTask(
        base_url=settings.keep_alive_url,
        interval_sec=settings.keep_alive_interval_sec,
    )

    bot = Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    try:
        me = await bot.get_me()
        bot_username = me.username or ""
    except Exception:  # noqa: BLE001
        bot_username = ""

    dp = Dispatcher()
    dp.workflow_data.update(
        {
            "settings": settings,
            "storage": storage,
            "music_service": music_service,
            "downloader": downloader,
            "bot_username": bot_username,
        }
    )

    # Register start & inline before catch-all text handler in search.
    dp.include_router(start.router)
    dp.include_router(inline.router)
    dp.include_router(search.router)

    try:
        if settings.effective_mode == "webhook":
            await run_webhook(bot, dp, settings, keep_alive=keep_alive)
        else:
            await run_polling(bot, dp, settings, keep_alive=keep_alive)
    finally:
        await http_client.close()
        await storage.close()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
