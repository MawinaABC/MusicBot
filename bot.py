"""Entrypoint for the Telegram Music Bot."""

from __future__ import annotations

import asyncio
import logging
import sys
import traceback
from typing import Any

if __name__ == "__main__":
    print("[boot] Loading MusicBot...", flush=True)

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import BotCommand, BotCommandScopeChat

from src.audio_fx import AudioFxProcessor
from src.autopost import AutoChannelPublisher
from src.cloud_db import create_cloud_db
from src.config import DEFAULT_BOT_USERNAME, load_settings
from src.downloader import Downloader
from src.ffmpeg_utils import ensure_ffmpeg
from src.handlers import admin, discovery, fx, groups, growth, inline, library, search, start
from src.http_client import HttpClient
from src.keep_alive import KeepAliveTask
from src.lyrics import LyricsService
from src.middlewares import (
    ErrorGuardMiddleware,
    PendingInputStore,
    RateLimitMiddleware,
    UserTrackingMiddleware,
)
from src.music_service import MusicService
from src.recognizer import AudioRecognizer
from src.storage import Storage
from src.web import EarlyWebServer, run_polling, run_webhook

LOGGER = logging.getLogger(__name__)

BOT_COMMANDS: list[BotCommand] = [
    BotCommand(command="start", description="🎧 Главное меню"),
    BotCommand(command="play", description="⚡ Быстро скачать трек"),
    BotCommand(command="charts", description="🔥 Чарты и тренды"),
    BotCommand(command="wave", description="🌊 Моя Волна"),
    BotCommand(command="mood", description="🎭 Музыка под настроение"),
    BotCommand(command="fav", description="❤️ Избранное"),
    BotCommand(command="playlists", description="📂 Мои плейлисты"),
    BotCommand(command="match", description="💘 Совместимость с другом"),
    BotCommand(command="invite", description="👥 Пригласить друзей"),
    BotCommand(command="lyrics", description="📝 Найти песню по словам"),
    BotCommand(command="history", description="🕘 Недавние треки"),
    BotCommand(command="stats", description="📊 Мой музыкальный профиль"),
    BotCommand(command="settings", description="⚙️ Настройки"),
    BotCommand(command="help", description="❓ Помощь"),
]

ADMIN_COMMANDS: list[BotCommand] = [
    *BOT_COMMANDS,
    BotCommand(command="admin", description="👑 Статистика бота"),
]


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
        force=True,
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


async def _warmup_runtime(music_service: MusicService) -> None:
    """Pre-warm API client_id and FFmpeg discovery in the background on startup."""
    try:
        await asyncio.gather(
            music_service.sc_api.get_client_id(),
            asyncio.to_thread(ensure_ffmpeg),
            return_exceptions=True,
        )
        LOGGER.info("Background runtime warmup complete")
    except Exception as exc:  # noqa: BLE001
        LOGGER.debug("Runtime warmup skipped: %s", exc)


async def _setup_bot_commands(bot: Bot, admin_ids: frozenset[int]) -> None:
    """Register Telegram bot command menus in the background so port binding is never delayed."""
    try:
        await asyncio.wait_for(bot.set_my_commands(BOT_COMMANDS), timeout=15.0)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Failed to set Telegram bot commands menu: %s", exc)

    for admin_id in admin_ids:
        try:
            await asyncio.wait_for(
                bot.set_my_commands(
                    ADMIN_COMMANDS, scope=BotCommandScopeChat(chat_id=admin_id)
                ),
                timeout=10.0,
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("Admin command scope skipped for %s: %s", admin_id, exc)


async def main() -> None:
    setup_logging()
    settings = load_settings(require_token=True)
    LOGGER.info(
        "Booting MusicBot (mode=%s, host=%s, port=%d)",
        settings.effective_mode,
        settings.host,
        settings.port,
    )

    web_server: EarlyWebServer | None = None
    http_client: HttpClient | None = None
    bot: Bot | None = None
    storage: Storage | None = None
    maint_stop = asyncio.Event()
    maint_task: asyncio.Task[None] | None = None
    warmup_task: asyncio.Task[None] | None = None
    commands_task: asyncio.Task[None] | None = None
    autopost_task: asyncio.Task[None] | None = None

    try:
        # Bind 0.0.0.0:$PORT immediately before any DB/network init so Render port scan & /health pass right away.
        if settings.effective_mode == "webhook" or settings.enable_health_server:
            web_server = EarlyWebServer(settings)
            await web_server.start()

        http_client = HttpClient()
        bot = Bot(
            token=settings.bot_token,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )

        cloud_db = create_cloud_db(settings, http_client, bot=bot)
        storage = Storage(settings.db_path, cloud_db=cloud_db)
        await storage.init(cloud_init_wait_sec=5.0)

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

        try:
            me = await asyncio.wait_for(bot.get_me(), timeout=3.0)
            bot_username = me.username or DEFAULT_BOT_USERNAME
        except Exception:  # noqa: BLE001
            bot_username = DEFAULT_BOT_USERNAME

        commands_task = asyncio.create_task(
            _setup_bot_commands(bot, settings.admin_ids), name="setup_bot_commands"
        )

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

        # Register middlewares: UserTracking (outermost, 0ms) -> ErrorGuard -> RateLimit
        track_mw = UserTrackingMiddleware(storage=storage)
        error_mw = ErrorGuardMiddleware()
        rate_mw = RateLimitMiddleware()
        dp.message.middleware(track_mw)
        dp.message.middleware(error_mw)
        dp.message.middleware(rate_mw)
        dp.callback_query.middleware(track_mw)
        dp.callback_query.middleware(error_mw)
        dp.callback_query.middleware(rate_mw)
        dp.inline_query.middleware(track_mw)
        dp.inline_query.middleware(error_mw)

        # Register specific routers BEFORE catch-all text search router
        dp.include_router(admin.router)
        dp.include_router(groups.router)
        dp.include_router(start.router)
        dp.include_router(growth.router)
        dp.include_router(library.router)
        dp.include_router(discovery.router)
        dp.include_router(fx.router)
        dp.include_router(inline.router)
        dp.include_router(search.router)

        async def _health_metrics() -> dict[str, Any]:
            assert storage is not None
            db_metrics = await storage.get_health_metrics()
            return {
                **db_metrics,
                "active_downloads": downloader.active_downloads,
                "sc_api_ready": music_service.sc_api.has_client_id,
                "search_cache_size": music_service.search_cache_size,
                "shazam_available": recognizer.is_available,
            }

        maint_task = asyncio.create_task(
            _maintenance_loop(storage, maint_stop), name="sqlite_maintenance"
        )
        warmup_task = asyncio.create_task(
            _warmup_runtime(music_service), name="runtime_warmup"
        )
        autoposter = AutoChannelPublisher(
            bot=bot,
            storage=storage,
            music_service=music_service,
            downloader=downloader,
            settings=settings,
            bot_username=bot_username,
        )
        dp.workflow_data["autoposter"] = autoposter
        autopost_task = (
            asyncio.create_task(
                autoposter.run_forever(maint_stop), name="auto_channel_publisher"
            )
            if autoposter.enabled
            else None
        )

        if settings.effective_mode == "webhook":
            await run_webhook(
                bot,
                dp,
                settings,
                keep_alive=keep_alive,
                metrics_provider=_health_metrics,
                bot_username=bot_username,
                web_server=web_server,
            )
        else:
            await run_polling(
                bot,
                dp,
                settings,
                keep_alive=keep_alive,
                metrics_provider=_health_metrics,
                bot_username=bot_username,
                web_server=web_server,
            )
    finally:
        if web_server is not None:
            await web_server.stop()
        maint_stop.set()
        bg_tasks = [
            t
            for t in (maint_task, warmup_task, commands_task, autopost_task)
            if t is not None
        ]
        for task in bg_tasks:
            task.cancel()
        for task in bg_tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        await admin.cancel_active_broadcasts()
        settings.cleanup_temp_files()
        # Close storage (and flush cloud DB sync queue) BEFORE closing shared http_client!
        if storage is not None:
            await storage.close()
        if http_client is not None:
            await http_client.close()
        if bot is not None:
            await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
    except BaseException:
        traceback.print_exc(file=sys.stderr)
        sys.stderr.flush()
        raise
