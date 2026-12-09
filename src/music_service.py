"""Coordinator for music search across Hitmo, Muzofond, YouTube Music, and SoundCloud."""

from __future__ import annotations

import asyncio
import logging

from src.http_client import HttpClient
from src.models import Track
from src.providers.hitmo import HitmoProvider
from src.providers.muzofond import MuzofondProvider
from src.providers.soundcloud import SoundCloudProvider
from src.providers.ytmusic import YTMusicProvider
from src.storage import Storage

LOGGER = logging.getLogger(__name__)


class MusicService:
    def __init__(
        self,
        storage: Storage,
        proxy_url: str | None = None,
        http_client: HttpClient | None = None,
    ) -> None:
        self.storage = storage
        self.hitmo = HitmoProvider(proxy_url=proxy_url, http_client=http_client)
        self.muzofond = MuzofondProvider(proxy_url=proxy_url, http_client=http_client)
        self.ytmusic = YTMusicProvider()
        self.soundcloud = SoundCloudProvider(proxy_url=proxy_url)

    async def search(
        self, query: str, limit: int = 24, provider: str = "auto"
    ) -> tuple[list[Track], str]:
        """Search tracks and persist them in SQLite.

        Returns (tracks, actual_provider_used).
        """
        clean_query = " ".join(query.strip().split())
        if not clean_query:
            return [], "hitmo"

        explicit_engines = {
            "hitmo": self.hitmo,
            "muzofond": self.muzofond,
            "ytmusic": self.ytmusic,
            "soundcloud": self.soundcloud,
        }
        if provider in explicit_engines:
            tracks = await explicit_engines[provider].search(clean_query, limit=limit)
            await self.storage.save_tracks(tracks)
            return tracks, provider

        # "auto": Hitmo -> Muzofond -> YouTube Music -> SoundCloud with fast timeouts.
        cascade = (
            ("hitmo", self.hitmo, 4.5),
            ("muzofond", self.muzofond, 4.5),
            ("ytmusic", self.ytmusic, 7.0),
            ("soundcloud", self.soundcloud, 7.0),
        )
        for name, engine, timeout_sec in cascade:
            try:
                tracks = await asyncio.wait_for(
                    engine.search(clean_query, limit=limit), timeout=timeout_sec
                )
                if tracks:
                    await self.storage.save_tracks(tracks)
                    return tracks, name
                LOGGER.info(
                    "%s returned 0 tracks for %r, trying next provider", name, clean_query
                )
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("%s search failed for %r: %s", name, clean_query, exc)

        return [], "hitmo"
