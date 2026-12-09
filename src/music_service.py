"""Coordinator for music search across Hitmo, YouTube Music, and SoundCloud."""

from __future__ import annotations

import logging

from src.models import Track
from src.providers.hitmo import HitmoProvider
from src.providers.soundcloud import SoundCloudProvider
from src.providers.ytmusic import YTMusicProvider
from src.storage import Storage

LOGGER = logging.getLogger(__name__)


class MusicService:
    def __init__(self, storage: Storage, proxy_url: str | None = None) -> None:
        self.storage = storage
        self.hitmo = HitmoProvider(proxy_url=proxy_url)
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

        if provider == "hitmo":
            tracks = await self.hitmo.search(clean_query, limit=limit)
            await self.storage.save_tracks(tracks)
            return tracks, "hitmo"

        if provider == "ytmusic":
            tracks = await self.ytmusic.search(clean_query, limit=limit)
            await self.storage.save_tracks(tracks)
            return tracks, "ytmusic"

        if provider == "soundcloud":
            tracks = await self.soundcloud.search(clean_query, limit=limit)
            await self.storage.save_tracks(tracks)
            return tracks, "soundcloud"

        # "auto": Hitmo (fast direct non-DRM MP3, works on Render) -> YT Music -> SoundCloud.
        for name, engine in (
            ("hitmo", self.hitmo),
            ("ytmusic", self.ytmusic),
            ("soundcloud", self.soundcloud),
        ):
            try:
                tracks = await engine.search(clean_query, limit=limit)
                if tracks:
                    await self.storage.save_tracks(tracks)
                    return tracks, name
                LOGGER.info("%s returned 0 tracks for %r, trying next provider", name, clean_query)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("%s search failed for %r: %s", name, clean_query, exc)

        return [], "hitmo"
