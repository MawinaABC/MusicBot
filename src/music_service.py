"""Coordinator for music search across primary and fallback providers."""

from __future__ import annotations

import logging

from src.models import Track
from src.providers.soundcloud import SoundCloudProvider
from src.providers.ytmusic import YTMusicProvider
from src.storage import Storage

LOGGER = logging.getLogger(__name__)


class MusicService:
    def __init__(self, storage: Storage, proxy_url: str | None = None) -> None:
        self.storage = storage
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
            return [], "ytmusic"

        if provider == "soundcloud":
            tracks = await self.soundcloud.search(clean_query, limit=limit)
            await self.storage.save_tracks(tracks)
            return tracks, "soundcloud"

        if provider == "ytmusic":
            tracks = await self.ytmusic.search(clean_query, limit=limit)
            await self.storage.save_tracks(tracks)
            return tracks, "ytmusic"

        # "auto": YouTube Music primary, SoundCloud automatic fallback.
        try:
            tracks = await self.ytmusic.search(clean_query, limit=limit)
            if tracks:
                await self.storage.save_tracks(tracks)
                return tracks, "ytmusic"
            LOGGER.info("YTMusic returned 0 tracks for %r, trying SoundCloud", clean_query)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("YTMusic search failed for %r: %s", clean_query, exc)

        tracks = await self.soundcloud.search(clean_query, limit=limit)
        await self.storage.save_tracks(tracks)
        return tracks, "soundcloud"
