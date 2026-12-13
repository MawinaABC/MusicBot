"""Shared aiohttp ClientSession with connection pooling and DNS caching."""

from __future__ import annotations

import ssl

import aiohttp

try:
    import certifi as _certifi
except ImportError:  # pragma: no cover - optional fallback
    _certifi = None


def _build_ssl_context() -> ssl.SSLContext | bool:
    """Use certifi CA bundle when available so Spotify/HTTPS verify cleanly on Windows & Linux."""
    if _certifi is not None:
        try:
            return ssl.create_default_context(cafile=_certifi.where())
        except Exception:  # noqa: BLE001
            return True
    return True

DEFAULT_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "*/*",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
}


class HttpClient:
    """Manages a single reusable aiohttp.ClientSession across the bot lifetime."""

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None

    def get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(
                limit=60,
                limit_per_host=20,
                ttl_dns_cache=600,
                keepalive_timeout=60,
                ssl=_build_ssl_context(),
            )
            timeout = aiohttp.ClientTimeout(total=30)
            self._session = aiohttp.ClientSession(
                connector=connector,
                timeout=timeout,
                headers=DEFAULT_HEADERS,
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
