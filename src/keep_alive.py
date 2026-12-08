"""Built-in background keep-alive pinger (runs every 10 minutes)."""

from __future__ import annotations

import asyncio
import logging

import aiohttp

LOGGER = logging.getLogger(__name__)


class KeepAliveTask:
    """Periodically pings /health to keep Render free instances awake."""

    def __init__(
        self,
        base_url: str | None,
        interval_sec: int = 600,
        timeout_sec: float = 25.0,
    ) -> None:
        self.base_url = base_url.rstrip("/") if base_url else None
        self.interval_sec = max(1, int(interval_sec))
        self.timeout_sec = max(1.0, float(timeout_sec))
        self._task: asyncio.Task[None] | None = None
        self._session: aiohttp.ClientSession | None = None
        self._stop_event = asyncio.Event()

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def health_url(self) -> str | None:
        if not self.base_url:
            return None
        if self.base_url.endswith("/health"):
            return self.base_url
        return f"{self.base_url}/health"

    async def ping_once(self) -> int | None:
        url = self.health_url
        if not url:
            return None
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers={"User-Agent": "MusicBot-SelfKeepAlive/1.0"}
            )
        timeout = aiohttp.ClientTimeout(total=self.timeout_sec)
        try:
            async with self._session.get(url, timeout=timeout) as resp:
                LOGGER.info("Keep-alive ping %s -> HTTP %s", url, resp.status)
                return resp.status
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Keep-alive ping failed for %s: %s", url, exc)
            return None

    async def _loop(self) -> None:
        assert self.health_url is not None
        LOGGER.info(
            "Built-in keep-alive started: pinging %s every %d sec",
            self.health_url,
            self.interval_sec,
        )
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self.interval_sec
                )
                break
            except asyncio.TimeoutError:
                pass

            await self.ping_once()

    def start(self) -> None:
        if not self.health_url:
            LOGGER.info("Keep-alive URL not configured; built-in self-pinger disabled.")
            return
        if not self.is_running:
            self._stop_event.clear()
            self._task = asyncio.create_task(self._loop(), name="keep_alive_loop")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
