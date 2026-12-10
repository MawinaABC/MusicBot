"""aiohttp web server for Render health checks, live diagnostics, webhook, and polling modes."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web

from src.config import Settings
from src.keep_alive import KeepAliveTask

LOGGER = logging.getLogger(__name__)

MetricsProvider = Callable[[], Awaitable[dict[str, Any]]]


def create_health_app(
    mode: str,
    started_at: float | None = None,
    metrics_provider: MetricsProvider | None = None,
) -> web.Application:
    """Create an aiohttp app with / and /health endpoints (GET & HEAD)."""
    boot_time = started_at or time.monotonic()
    app = web.Application()

    async def health_handler(_request: web.Request) -> web.Response:
        uptime = int(time.monotonic() - boot_time)
        payload: dict[str, Any] = {
            "status": "ok",
            "mode": mode,
            "uptime_sec": uptime,
        }
        if metrics_provider is not None:
            try:
                extra = await metrics_provider()
                payload.update(extra)
                if extra.get("db_ok") is False:
                    payload["status"] = "degraded"
            except Exception as exc:  # noqa: BLE001
                LOGGER.debug("Health metrics collection skipped: %s", exc)
        return web.json_response(payload)

    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)
    return app


async def run_webhook(
    bot: Bot,
    dp: Dispatcher,
    settings: Settings,
    keep_alive: KeepAliveTask | None = None,
    metrics_provider: MetricsProvider | None = None,
) -> None:
    """Run bot in webhook mode on Render / cloud platforms."""
    assert settings.webhook_url is not None
    full_webhook_url = f"{settings.webhook_url}{settings.webhook_path}"

    app = create_health_app(mode="webhook", metrics_provider=metrics_provider)
    handler = SimpleRequestHandler(
        dispatcher=dp,
        bot=bot,
        secret_token=settings.webhook_secret,
    )
    handler.register(app, path=settings.webhook_path)
    setup_application(app, dp, bot=bot)

    async def on_startup(_app: web.Application) -> None:
        await bot.set_webhook(
            url=full_webhook_url,
            secret_token=settings.webhook_secret,
            drop_pending_updates=False,
        )
        LOGGER.info("Webhook registered at %s", full_webhook_url)
        if keep_alive and settings.keep_alive_enabled:
            keep_alive.start()

    async def on_shutdown(_app: web.Application) -> None:
        # Do NOT call bot.delete_webhook() here to prevent rolling-deploy races on Render.
        if keep_alive:
            await keep_alive.stop()

    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host=settings.host, port=settings.port)
    await site.start()
    LOGGER.info("Webhook server listening on %s:%d", settings.host, settings.port)

    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()


async def run_polling(
    bot: Bot,
    dp: Dispatcher,
    settings: Settings,
    keep_alive: KeepAliveTask | None = None,
    metrics_provider: MetricsProvider | None = None,
) -> None:
    """Run bot in long-polling mode (local development), with optional health server."""
    runner: web.AppRunner | None = None
    if settings.enable_health_server:
        health_app = create_health_app(mode="polling", metrics_provider=metrics_provider)
        runner = web.AppRunner(health_app)
        await runner.setup()
        site = web.TCPSite(runner, host=settings.host, port=settings.port)
        await site.start()
        LOGGER.info("Health server listening on %s:%d", settings.host, settings.port)

    await bot.delete_webhook(drop_pending_updates=True)
    if keep_alive and settings.keep_alive_enabled and settings.keep_alive_url:
        keep_alive.start()

    LOGGER.info("Starting long polling...")
    try:
        await dp.start_polling(bot)
    finally:
        if keep_alive:
            await keep_alive.stop()
        if runner is not None:
            await runner.cleanup()
