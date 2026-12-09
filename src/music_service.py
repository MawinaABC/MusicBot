"""Coordinator for music search across Hitmo, Muzofond, YouTube Music, SoundCloud, and Audius."""

from __future__ import annotations

import asyncio
import logging
import time

from src.http_client import HttpClient
from src.models import Track
from src.providers.audius import AudiusProvider
from src.providers.hitmo import HitmoProvider
from src.providers.muzofond import MuzofondProvider
from src.providers.soundcloud import SoundCloudProvider
from src.providers.ytmusic import YTMusicProvider
from src.storage import Storage

LOGGER = logging.getLogger(__name__)


class ProviderCooldown:
    """Short-circuits providers that return HTTP 403/451 from datacenter IPs."""

    def __init__(self, default_cooldown_sec: float = 1800.0) -> None:
        self.default_cooldown_sec = default_cooldown_sec
        self._blocked_until: dict[str, float] = {}

    def is_blocked(self, provider: str) -> bool:
        until = self._blocked_until.get(provider)
        if until is None:
            return False
        if time.monotonic() >= until:
            self._blocked_until.pop(provider, None)
            return False
        return True

    def mark_blocked(self, provider: str, seconds: float | None = None) -> None:
        ttl = self.default_cooldown_sec if seconds is None else max(1.0, seconds)
        self._blocked_until[provider] = time.monotonic() + ttl
        LOGGER.info(
            "Provider %s cooled down for %.0fs due to HTTP 403/451", provider, ttl
        )

    def clear(self, provider: str) -> None:
        self._blocked_until.pop(provider, None)

    @staticmethod
    def is_block_error(exc: Exception) -> bool:
        msg = str(exc).lower()
        return "http 403" in msg or "http 451" in msg or "403 forbidden" in msg


class MusicService:
    def __init__(
        self,
        storage: Storage,
        proxy_url: str | None = None,
        http_client: HttpClient | None = None,
        cooldown: ProviderCooldown | None = None,
    ) -> None:
        self.storage = storage
        self.cooldown = cooldown or ProviderCooldown()
        self.hitmo = HitmoProvider(proxy_url=proxy_url, http_client=http_client)
        self.muzofond = MuzofondProvider(proxy_url=proxy_url, http_client=http_client)
        self.ytmusic = YTMusicProvider()
        self.soundcloud = SoundCloudProvider(proxy_url=proxy_url)
        self.audius = AudiusProvider(proxy_url=proxy_url, http_client=http_client)

    async def search(
        self, query: str, limit: int = 24, provider: str = "auto"
    ) -> tuple[list[Track], str]:
        """Search tracks and persist them in SQLite.

        Returns (tracks, actual_provider_used).
        """
        clean_query = " ".join(query.strip().split())
        if not clean_query:
            return [], "ytmusic"

        explicit_engines = {
            "hitmo": self.hitmo,
            "muzofond": self.muzofond,
            "ytmusic": self.ytmusic,
            "soundcloud": self.soundcloud,
            "audius": self.audius,
        }
        if provider in explicit_engines:
            tracks = await explicit_engines[provider].search(clean_query, limit=limit)
            self.cooldown.clear(provider)
            await self.storage.save_tracks(tracks)
            return tracks, provider

        # "auto": Hitmo -> Muzofond -> YouTube Music -> SoundCloud -> Audius.
        # Providers returning 403/451 on datacenter IPs are skipped in 0ms for 30 min.
        cascade = (
            ("hitmo", self.hitmo, 4.5),
            ("muzofond", self.muzofond, 4.5),
            ("ytmusic", self.ytmusic, 7.0),
            ("soundcloud", self.soundcloud, 7.0),
            ("audius", self.audius, 6.0),
        )
        for name, engine, timeout_sec in cascade:
            if self.cooldown.is_blocked(name):
                continue
            try:
                tracks = await asyncio.wait_for(
                    engine.search(clean_query, limit=limit), timeout=timeout_sec
                )
                if tracks:
                    self.cooldown.clear(name)
                    await self.storage.save_tracks(tracks)
                    return tracks, name
                LOGGER.info(
                    "%s returned 0 tracks for %r, trying next provider", name, clean_query
                )
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("%s search failed for %r: %s", name, clean_query, exc)
                if ProviderCooldown.is_block_error(exc):
                    self.cooldown.mark_blocked(name)

        return [], "ytmusic"
