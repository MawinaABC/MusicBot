"""Built-in background keep-alive pinger (runs every 10 minutes)."""

from __future__ import annotations

import asyncio
import logging

import aiohttp

LOGGER = logging.getLogger(__name__)


class KeepAliveTask:
    """Periodically pings /health to keep Render free instances awake."""

    def __init__(self, base_url: str | None, interval_sec: int = 600) -> None:
        self.base_url = base_url.rstrip("/") if base_url else None
        self.interval_sec = max(30, interval_sec)
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    async def _loop(self) -> None:
        assert self.base_url is not None
        health_url = f"{self.base_url}/health"
        LOGGER.info(
            "Built-in keep-alive started: pinging %s every %d sec",
            health_url,
            self.interval_sec,
        )
        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            while not self._stop_event.is_set():
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(), timeout=self.interval_sec
                    )
                    break
                except asyncio.TimeoutError:
                    pass

                try:
                    async with session.get(health_url) as resp:
                        LOGGER.info("Keep-alive ping %s -> HTTP %s", health_url, resp.status)
                except Exception as exc:  # noqa: BLE001
                    LOGGER.warning("Keep-alive ping failed for %s: %s", health_url, exc)

    def start(self) -> None:
        if not self.base_url:
            LOGGER.info("Keep-alive URL not configured; built-in self-pinger disabled.")
            return
        if self._task is None:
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
