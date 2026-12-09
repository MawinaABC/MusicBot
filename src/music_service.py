"""Coordinator for music search via SoundCloud."""

from __future__ import annotations

from src.models import Track
from src.providers.soundcloud import SoundCloudProvider
from src.storage import Storage


class MusicService:
    def __init__(self, storage: Storage, proxy_url: str | None = None) -> None:
        self.storage = storage
        self.soundcloud = SoundCloudProvider(proxy_url=proxy_url)

    async def search(
        self, query: str, limit: int = 24, provider: str = "soundcloud"
    ) -> tuple[list[Track], str]:
        """Search tracks on SoundCloud and persist them in SQLite."""
        _ = provider
        clean_query = " ".join(query.strip().split())
        if not clean_query:
            return [], "soundcloud"

        tracks = await self.soundcloud.search(clean_query, limit=limit)
        await self.storage.save_tracks(tracks)
        return tracks, "soundcloud"
