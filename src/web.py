"""aiohttp web server for Render health checks, SEO landing page, webhook, and polling modes."""

from __future__ import annotations

import asyncio
import html
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramRetryAfter
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web

from src.config import DEFAULT_AUTOPOST_CHANNEL, DEFAULT_BOT_USERNAME, Settings
from src.keep_alive import KeepAliveTask

LOGGER = logging.getLogger(__name__)

MetricsProvider = Callable[[], Awaitable[dict[str, Any]]]


def render_seo_landing_html(
    bot_username: str,
    tracks_count: int = 0,
    users_count: int = 0,
    channel_tag: str | None = DEFAULT_AUTOPOST_CHANNEL,
) -> str:
    """Render a fast, self-contained, SEO-indexed landing page for browsers & search engines."""
    clean_bot = html.escape((bot_username or DEFAULT_BOT_USERNAME).lstrip("@"))
    tg_url = f"https://t.me/{clean_bot}?start=web"
    group_url = f"https://t.me/{clean_bot}?startgroup=true"
    channel_btn = ""
    if channel_tag and channel_tag.startswith("@"):
        ch_clean = html.escape(channel_tag.lstrip("@"))
        channel_btn = f'<a class="btn btn-sec" href="https://t.me/{ch_clean}">📡 Канал @{ch_clean}</a>'

    stats_html = ""
    if tracks_count > 0 or users_count > 0:
        stat_cards: list[str] = []
        if tracks_count > 0:
            stat_cards.append(
                f"<div><b>{tracks_count:,}</b><span>треков в базе</span></div>".replace(",", " ")
            )
        if users_count > 0:
            stat_cards.append(
                f"<div><b>{users_count:,}</b><span>пользователей</span></div>".replace(",", " ")
            )
        stat_cards.append("<div><b>320</b><span>макс. качество</span></div>")
        stat_cards.append("<div><b>0 ₽</b><span>бесплатно</span></div>")
        stats_html = f'<div class="stats">{"".join(stat_cards)}</div>'

    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Музыка Бот в Telegram (@{clean_bot}) — Скачать музыку, Slowed + Reverb, Минусовка</title>
  <meta name="description" content="Бесплатный музыкальный Telegram-бот @{clean_bot}: мгновенный поиск и скачивание песен, ссылки Spotify, YouTube, Яндекс Музыка, TikTok, распознавание по голосу и видео, Slowed + Reverb, 8D, минусовки и видеокружочки.">
  <meta name="keywords" content="скачать музыку телеграм бот, музыкальный бот telegram, скачать музыку из spotify, slowed reverb бот, сделать минусовку, извлечь аудио из видео, @{clean_bot}">
  <meta property="og:type" content="website">
  <meta property="og:title" content="🎧 Музыка Бот @{clean_bot} — Любая музыка в 1 клик">
  <meta property="og:description" content="Поиск песен, плейлисты Spotify/Deezer, распознавание по видео, Slowed + Reverb, 8D, караоке-минусовки и видеокружочки прямо в Telegram.">
  <script type="application/ld+json">
  {{
    "@context": "https://schema.org",
    "@type": "SoftwareApplication",
    "name": "MusicBot @{clean_bot}",
    "applicationCategory": "MusicApplication",
    "operatingSystem": "Telegram, iOS, Android, Windows, macOS",
    "offers": {{"@type": "Offer", "price": "0", "priceCurrency": "RUB"}}
  }}
  </script>
  <style>
    :root {{ --bg:#0b0d14; --card:#141826; --accent:#6c5ce7; --accent2:#00cec9; --txt:#f4f6fb; --mut:#9aa3b8; }}
    * {{ box-sizing:border-box; margin:0; padding:0; }}
    body {{ font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif; background:radial-gradient(circle at top,#1c2138,var(--bg) 60%); color:var(--txt); min-height:100vh; line-height:1.55; }}
    .wrap {{ max-width:860px; margin:0 auto; padding:48px 20px 64px; text-align:center; }}
    .badge {{ display:inline-block; padding:6px 14px; border-radius:999px; background:rgba(108,92,231,.18); color:#b8b0ff; font-size:13px; font-weight:600; margin-bottom:18px; }}
    h1 {{ font-size:clamp(30px,5vw,48px); font-weight:800; letter-spacing:-.02em; margin-bottom:16px; }}
    .lead {{ font-size:18px; color:var(--mut); max-width:640px; margin:0 auto 28px; }}
    .cta {{ display:flex; gap:12px; justify-content:center; flex-wrap:wrap; margin-bottom:36px; }}
    .btn {{ display:inline-flex; align-items:center; gap:8px; padding:14px 26px; border-radius:14px; text-decoration:none; font-weight:700; font-size:16px; transition:transform .15s ease,opacity .15s ease; }}
    .btn:hover {{ transform:translateY(-2px); opacity:.95; }}
    .btn-primary {{ background:linear-gradient(135deg,var(--accent),var(--accent2)); color:#fff; }}
    .btn-sec {{ background:var(--card); color:var(--txt); border:1px solid rgba(255,255,255,.1); }}
    .stats {{ display:flex; justify-content:center; gap:28px; flex-wrap:wrap; margin-bottom:40px; }}
    .stats div {{ background:var(--card); padding:14px 22px; border-radius:14px; min-width:140px; border:1px solid rgba(255,255,255,.06); }}
    .stats b {{ display:block; font-size:22px; color:#fff; }}
    .stats span {{ font-size:13px; color:var(--mut); }}
    .grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(230px,1fr)); gap:16px; text-align:left; }}
    .card {{ background:var(--card); border:1px solid rgba(255,255,255,.07); border-radius:16px; padding:20px; }}
    .card h3 {{ font-size:16px; margin-bottom:6px; }}
    .card p {{ font-size:14px; color:var(--mut); }}
    footer {{ margin-top:44px; font-size:13px; color:var(--mut); }}
    footer a {{ color:#a29bfe; text-decoration:none; }}
  </style>
</head>
<body>
  <main class="wrap">
    <span class="badge">🎧 Telegram Music Bot · @{clean_bot}</span>
    <h1>Любая музыка прямо в Telegram — в одно касание</h1>
    <p class="lead">Ищи треки, вставляй ссылки из Spotify, YouTube, Яндекс Музыки и TikTok, распознавай песни по видео, делай Slowed + Reverb, минусовки и кружочки с обложкой.</p>
    <div class="cta">
      <a class="btn btn-primary" href="{tg_url}">🎧 Открыть в Telegram</a>
      <a class="btn btn-sec" href="{group_url}">➕ Добавить в группу</a>
      {channel_btn}
    </div>
    {stats_html}
    <section class="grid">
      <article class="card"><h3>🔎 Умный поиск и списки</h3><p>Пишите название, строчку из песни или сразу целый список треков — бот найдёт и пришлёт всё за секунды.</p></article>
      <article class="card"><h3>🔗 Ссылки и плейлисты</h3><p>Полная поддержка треков, альбомов и плейлистов из Spotify, Deezer, YouTube, Apple Music, Яндекс Музыки и TikTok.</p></article>
      <article class="card"><h3>🎚 Студия эффектов</h3><p>Slowed + Reverb, Sped Up, Bass Boost, 8D, Минусовка (караоке), Концерт, Lo-Fi, обрезка рингтона и видеокружочки.</p></article>
      <article class="card"><h3>🎙 Распознавание и Видео→MP3</h3><p>Отправьте голосовое или видео — бот узнает трек или извлечёт чистую звуковую дорожку.</p></article>
      <article class="card"><h3>🌊 Моя Волна и Настроения</h3><p>Персональное радио по вашему вкусу, миксы для машины, тренировки, ночи и фокуса.</p></article>
      <article class="card"><h3>💘 Совместимость с друзьями</h3><p>Проверьте, на сколько процентов совпадают ваши музыкальные вкусы, и соберите общий плейлист на двоих.</p></article>
    </section>
    <footer>Запустить бота: <a href="{tg_url}">@{clean_bot}</a></footer>
  </main>
</body>
</html>"""


def create_health_app(
    mode: str,
    started_at: float | None = None,
    metrics_provider: MetricsProvider | None = None,
    bot_username: str = "",
    public_url: str | None = None,
    channel_tag: str | None = DEFAULT_AUTOPOST_CHANNEL,
    metrics_cache_ttl_sec: float = 5.0,
    bot_username_provider: Callable[[], str] | None = None,
) -> web.Application:
    """Create an aiohttp app with / (SEO HTML for browsers, JSON for health probes), /health, /robots.txt, /sitemap.xml."""
    boot_time = started_at or time.monotonic()
    app = web.Application()
    cache_ttl = max(0.0, float(metrics_cache_ttl_sec))
    cache_lock = asyncio.Lock()
    cached_extra: dict[str, Any] | None = None
    cached_at: float = 0.0

    async def _collect_health() -> dict[str, Any]:
        nonlocal cached_extra, cached_at
        now = time.monotonic()
        uptime = int(now - boot_time)
        payload: dict[str, Any] = {
            "status": "ok",
            "mode": mode,
            "uptime_sec": uptime,
        }
        if metrics_provider is not None:
            extra: dict[str, Any] | None = None
            if (
                cache_ttl > 0.0
                and cached_extra is not None
                and (now - cached_at) < cache_ttl
            ):
                extra = cached_extra
            else:
                async with cache_lock:
                    now2 = time.monotonic()
                    if (
                        cache_ttl > 0.0
                        and cached_extra is not None
                        and (now2 - cached_at) < cache_ttl
                    ):
                        extra = cached_extra
                    else:
                        try:
                            fetched = await metrics_provider()
                            extra = dict(fetched)
                            if (
                                extra.get("db_ok") is not False
                                and not extra.get("starting")
                                and cache_ttl > 0.0
                            ):
                                cached_extra = extra
                                cached_at = now2
                        except Exception as exc:  # noqa: BLE001
                            LOGGER.debug("Health metrics collection skipped: %s", exc)
            if extra is not None:
                payload.update(extra)
                if extra.get("db_ok") is False:
                    payload["status"] = "degraded"
        return payload

    async def health_handler(_request: web.Request) -> web.Response:
        return web.json_response(await _collect_health())

    async def root_handler(request: web.Request) -> web.Response:
        accept = (request.headers.get("Accept") or "").lower()
        if "text/html" in accept and request.method == "GET":
            data = await _collect_health()
            resolved_username = (
                bot_username_provider() if bot_username_provider is not None else bot_username
            )
            page = render_seo_landing_html(
                bot_username=resolved_username,
                tracks_count=int(data.get("tracks_count") or 0),
                users_count=int(data.get("users_count") or 0),
                channel_tag=channel_tag,
            )
            return web.Response(text=page, content_type="text/html", charset="utf-8")
        return web.json_response(await _collect_health())

    async def robots_handler(request: web.Request) -> web.Response:
        base = (public_url or f"{request.scheme}://{request.host}").rstrip("/")
        body = f"User-agent: *\nAllow: /\nDisallow: /webhook/\nSitemap: {base}/sitemap.xml\n"
        return web.Response(text=body, content_type="text/plain", charset="utf-8")

    async def sitemap_handler(request: web.Request) -> web.Response:
        base = (public_url or f"{request.scheme}://{request.host}").rstrip("/")
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            f"  <url><loc>{html.escape(base)}/</loc><changefreq>daily</changefreq><priority>1.0</priority></url>\n"
            "</urlset>\n"
        )
        return web.Response(text=xml, content_type="application/xml", charset="utf-8")

    app.router.add_get("/", root_handler)
    app.router.add_get("/health", health_handler)
    app.router.add_get("/robots.txt", robots_handler)
    app.router.add_get("/sitemap.xml", sitemap_handler)
    return app


class EarlyWebServer:
    """Binds 0.0.0.0:$PORT immediately at boot so Render port scan & /health pass in <100ms.

    Live metrics and Telegram webhook dispatching are attached once storage & dispatcher
    finish initializing; any webhook POST arriving during that brief window waits cleanly.
    """

    def __init__(self, settings: Settings, *, webhook_ready_timeout_sec: float = 15.0) -> None:
        self.settings = settings
        self.mode = settings.effective_mode
        self._webhook_ready_timeout_sec = max(0.5, float(webhook_ready_timeout_sec))
        self._metrics_provider: MetricsProvider | None = None
        self._bot_username: str = DEFAULT_BOT_USERNAME
        self._webhook_handler: SimpleRequestHandler | None = None
        self._webhook_ready = asyncio.Event()
        self._stopping = False
        self._dp: Dispatcher | None = None
        self._bot: Bot | None = None
        self._dp_started = False
        self._runner: web.AppRunner | None = None
        self._started = False

        async def _dynamic_metrics() -> dict[str, Any]:
            if self._metrics_provider is None:
                return {"starting": True}
            return await self._metrics_provider()

        public_url = (
            settings.webhook_url
            if self.mode == "webhook"
            else settings.keep_alive_url
        )
        self.app = create_health_app(
            mode=self.mode,
            metrics_provider=_dynamic_metrics,
            bot_username=self._bot_username,
            bot_username_provider=lambda: self._bot_username,
            public_url=public_url,
            channel_tag=settings.autopost_channel_id,
        )
        if self.mode == "webhook":
            self.app.router.add_route("POST", settings.webhook_path, self._handle_webhook)

    async def _handle_webhook(self, request: web.Request) -> web.Response:
        if self._webhook_handler is None and not self._stopping:
            try:
                await asyncio.wait_for(
                    self._webhook_ready.wait(),
                    timeout=self._webhook_ready_timeout_sec,
                )
            except asyncio.TimeoutError:
                pass
        handler = self._webhook_handler
        if handler is None or self._stopping:
            return web.Response(text="Service starting", status=503)
        return await handler.handle(request)

    async def start(self) -> None:
        if self._started:
            return
        self._runner = web.AppRunner(self.app)
        await self._runner.setup()
        site = web.TCPSite(
            self._runner, host=self.settings.host, port=self.settings.port
        )
        await site.start()
        self._started = True
        LOGGER.info(
            "HTTP server listening on %s:%d (mode=%s)",
            self.settings.host,
            self.settings.port,
            self.mode,
        )

    def attach_runtime(
        self,
        *,
        metrics_provider: MetricsProvider | None = None,
        bot_username: str = "",
    ) -> None:
        if metrics_provider is not None:
            self._metrics_provider = metrics_provider
        if bot_username:
            self._bot_username = bot_username

    async def attach_webhook(
        self,
        bot: Bot,
        dp: Dispatcher,
        *,
        metrics_provider: MetricsProvider | None = None,
        bot_username: str = "",
    ) -> None:
        self.attach_runtime(
            metrics_provider=metrics_provider, bot_username=bot_username
        )
        self._bot = bot
        self._dp = dp
        self._webhook_handler = SimpleRequestHandler(
            dispatcher=dp,
            bot=bot,
            secret_token=self.settings.webhook_secret,
        )
        workflow_data = {
            "app": self.app,
            "dispatcher": dp,
            **dp.workflow_data,
            "bot": bot,
        }
        await dp.emit_startup(**workflow_data)
        self._dp_started = True
        self._webhook_ready.set()

    async def stop(self) -> None:
        if self._stopping:
            return
        self._stopping = True
        self._webhook_ready.set()
        if self._dp_started and self._dp is not None and self._bot is not None:
            workflow_data = {
                "app": self.app,
                "dispatcher": self._dp,
                **self._dp.workflow_data,
                "bot": self._bot,
            }
            try:
                await self._dp.emit_shutdown(**workflow_data)
            except Exception as exc:  # noqa: BLE001
                LOGGER.debug("Dispatcher shutdown hook error: %s", exc)
            self._dp_started = False
        if self._runner is not None:
            try:
                await self._runner.cleanup()
            finally:
                self._runner = None
                self._started = False


async def run_webhook(
    bot: Bot,
    dp: Dispatcher,
    settings: Settings,
    keep_alive: KeepAliveTask | None = None,
    metrics_provider: MetricsProvider | None = None,
    bot_username: str = "",
    web_server: EarlyWebServer | None = None,
) -> None:
    """Run bot in webhook mode on Render / cloud platforms."""
    assert settings.webhook_url is not None
    full_webhook_url = f"{settings.webhook_url}{settings.webhook_path}"

    runner: web.AppRunner | None = None
    if web_server is not None:
        if not web_server._started:
            await web_server.start()
        await web_server.attach_webhook(
            bot,
            dp,
            metrics_provider=metrics_provider,
            bot_username=bot_username,
        )
    else:
        app = create_health_app(
            mode="webhook",
            metrics_provider=metrics_provider,
            bot_username=bot_username,
            public_url=settings.webhook_url,
            channel_tag=settings.autopost_channel_id,
        )
        handler = SimpleRequestHandler(
            dispatcher=dp,
            bot=bot,
            secret_token=settings.webhook_secret,
        )
        handler.register(app, path=settings.webhook_path)
        setup_application(app, dp, bot=bot)

        async def on_shutdown(_app: web.Application) -> None:
            # Do NOT call bot.delete_webhook() here to prevent rolling-deploy races on Render.
            if keep_alive:
                await keep_alive.stop()

        app.on_shutdown.append(on_shutdown)

        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, host=settings.host, port=settings.port)
        await site.start()
        LOGGER.info("Webhook server listening on %s:%d", settings.host, settings.port)

    async def _register_webhook_with_retry() -> None:
        delay = 2.0
        for attempt in range(1, 6):
            try:
                await asyncio.wait_for(
                    bot.set_webhook(
                        url=full_webhook_url,
                        secret_token=settings.webhook_secret,
                        drop_pending_updates=False,
                    ),
                    timeout=15.0,
                )
                LOGGER.info("Webhook registered at %s", full_webhook_url)
                return
            except TelegramRetryAfter as exc:
                wait = max(1.0, float(exc.retry_after)) + 0.5
                LOGGER.warning(
                    "set_webhook hit TelegramRetryAfter (%ss); retrying in %.1fs (attempt %d/5)",
                    exc.retry_after,
                    wait,
                    attempt,
                )
                await asyncio.sleep(wait)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning(
                    "set_webhook failed (attempt %d/5): %s; retrying in %.1fs",
                    attempt,
                    exc,
                    delay,
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2.0, 30.0)
        LOGGER.error("Failed to register webhook at %s after 5 attempts", full_webhook_url)

    if keep_alive and settings.keep_alive_enabled:
        keep_alive.start()
    webhook_task = asyncio.create_task(
        _register_webhook_with_retry(), name="register_webhook"
    )

    try:
        await asyncio.Event().wait()
    finally:
        if not webhook_task.done():
            webhook_task.cancel()
            try:
                await webhook_task
            except asyncio.CancelledError:
                pass
        if keep_alive:
            await keep_alive.stop()
        if web_server is not None:
            await web_server.stop()
        elif runner is not None:
            await runner.cleanup()


async def run_polling(
    bot: Bot,
    dp: Dispatcher,
    settings: Settings,
    keep_alive: KeepAliveTask | None = None,
    metrics_provider: MetricsProvider | None = None,
    bot_username: str = "",
    web_server: EarlyWebServer | None = None,
) -> None:
    """Run bot in long-polling mode (local development), with optional health server."""
    runner: web.AppRunner | None = None
    if web_server is not None:
        if not web_server._started:
            await web_server.start()
        web_server.attach_runtime(
            metrics_provider=metrics_provider,
            bot_username=bot_username,
        )
    elif settings.enable_health_server:
        health_app = create_health_app(
            mode="polling",
            metrics_provider=metrics_provider,
            bot_username=bot_username,
            public_url=settings.keep_alive_url,
            channel_tag=settings.autopost_channel_id,
        )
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
        if web_server is not None:
            await web_server.stop()
        elif runner is not None:
            await runner.cleanup()
