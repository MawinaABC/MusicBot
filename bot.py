"""Entrypoint for MusicBot 2.0 (Telegram Music Platform)."""

from __future__ import annotations

import asyncio
import logging
import sys
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import BotCommand

from src.audio_fx import AudioFxProcessor
from src.config import load_settings
from src.downloader import Downloader
from src.handlers import discovery, fx, inline, library, search, start
from src.http_client import HttpClient
from src.keep_alive import KeepAliveTask
from src.lyrics import LyricsService
from src.middlewares import ErrorGuardMiddleware, PendingInputStore, RateLimitMiddleware
from src.music_service import MusicService
from src.recognizer import AudioRecognizer
from src.storage import Storage
from src.web import run_polling, run_webhook

LOGGER = logging.getLogger(__name__)

BOT_COMMANDS: list[BotCommand] = [
    BotCommand(command="start", description="🎧 Главное меню"),
    BotCommand(command="search", description="🔎 Поиск музыки"),
    BotCommand(command="fav", description="❤️ Избранное"),
    BotCommand(command="playlists", description="📂 Мои плейлисты"),
    BotCommand(command="charts", description="🔥 Чарты и тренды"),
    BotCommand(command="wave", description="🌊 Моя Волна (рекомендации)"),
    BotCommand(command="lyrics", description="📝 Поиск песни по тексту"),
    BotCommand(command="history", description="🕘 История треков и запросов"),
    BotCommand(command="settings", description="⚙️ Настройки (качество, 1-клик, чистый чат)"),
    BotCommand(command="clean", description="🧹 Переключить «Чистый чат»"),
    BotCommand(command="stats", description="📊 Личная статистика"),
    BotCommand(command="export", description="💾 Бэкап избранного и плейлистов"),
    BotCommand(command="help", description="📖 Справка"),
]


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)


async def _maintenance_loop(storage: Storage, stop_event: asyncio.Event) -> None:
    """Periodically prune expired sessions, cleanup logs, and stale unreferenced tracks."""
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=6 * 3600)
            break
        except asyncio.TimeoutError:
            pass
        try:
            stats = await storage.prune_old_data()
            LOGGER.info("SQLite maintenance pruned: %s", stats)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("SQLite maintenance failed: %s", exc)


async def main() -> None:
    setup_logging()
    settings = load_settings(require_token=True)

    storage = Storage(settings.db_path)
    await storage.init()

    http_client = HttpClient()
    music_service = MusicService(
        storage=storage,
        proxy_url=settings.proxy_url,
        http_client=http_client,
    )
    downloader = Downloader(
        settings=settings,
        soundcloud=music_service.soundcloud,
        http_client=http_client,
        sc_api=music_service.sc_api,
    )
    audio_fx = AudioFxProcessor(downloader=downloader)
    lyrics_service = LyricsService(
        http_client=http_client, proxy_url=settings.proxy_url
    )
    recognizer = AudioRecognizer(enabled=settings.enable_shazam)
    pending_inputs = PendingInputStore()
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

    try:
        await bot.set_my_commands(BOT_COMMANDS)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Failed to set Telegram bot commands menu: %s", exc)

    dp = Dispatcher()
    dp.workflow_data.update(
        {
            "settings": settings,
            "storage": storage,
            "music_service": music_service,
            "downloader": downloader,
            "audio_fx": audio_fx,
            "lyrics_service": lyrics_service,
            "recognizer": recognizer,
            "pending_inputs": pending_inputs,
            "bot_username": bot_username,
        }
    )

    # Register protective middlewares (ErrorGuard outer, RateLimit inner)
    error_mw = ErrorGuardMiddleware()
    rate_mw = RateLimitMiddleware()
    dp.message.middleware(error_mw)
    dp.message.middleware(rate_mw)
    dp.callback_query.middleware(error_mw)
    dp.callback_query.middleware(rate_mw)
    dp.inline_query.middleware(error_mw)

    # Register specific routers BEFORE catch-all text search router
    dp.include_router(start.router)
    dp.include_router(library.router)
    dp.include_router(discovery.router)
    dp.include_router(fx.router)
    dp.include_router(inline.router)
    dp.include_router(search.router)

    async def _health_metrics() -> dict[str, Any]:
        db_metrics = await storage.get_health_metrics()
        return {
            **db_metrics,
            "active_downloads": downloader.active_downloads,
            "sc_api_ready": music_service.sc_api.has_client_id,
            "search_cache_size": music_service.search_cache_size,
            "shazam_available": recognizer.is_available,
        }

    maint_stop = asyncio.Event()
    maint_task = asyncio.create_task(
        _maintenance_loop(storage, maint_stop), name="sqlite_maintenance"
    )

    try:
        if settings.effective_mode == "webhook":
            await run_webhook(
                bot,
                dp,
                settings,
                keep_alive=keep_alive,
                metrics_provider=_health_metrics,
            )
        else:
            await run_polling(
                bot,
                dp,
                settings,
                keep_alive=keep_alive,
                metrics_provider=_health_metrics,
            )
    finally:
        maint_stop.set()
        maint_task.cancel()
        try:
            await maint_task
        except asyncio.CancelledError:
            pass
        settings.cleanup_temp_files()
        await http_client.close()
        await storage.close()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
