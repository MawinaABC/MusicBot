"""YouTube Music search provider via ytmusicapi."""

from __future__ import annotations

import asyncio
import logging

from ytmusicapi import YTMusic

from src.models import Track, make_track_key, parse_duration
from src.providers.base import MusicProvider

LOGGER = logging.getLogger(__name__)


class YTMusicProvider(MusicProvider):
    name = "ytmusic"

    def __init__(self) -> None:
        self._client = YTMusic()

    @staticmethod
    def _pick_thumbnail(thumbnails: list[dict] | None) -> str | None:
        if not thumbnails:
            return None
        best = max(
            thumbnails,
            key=lambda item: (item.get("width") or 0) * (item.get("height") or 0),
        )
        url = best.get("url")
        return str(url) if url else None

    @classmethod
    def _parse_item(cls, item: dict) -> Track | None:
        video_id = item.get("videoId")
        if not video_id:
            return None

        title = str(item.get("title") or "").strip()
        if not title:
            return None

        artists_raw = item.get("artists") or []
        artist_names = [
            str(a.get("name")).strip()
            for a in artists_raw
            if isinstance(a, dict) and a.get("name")
        ]
        artist = ", ".join(artist_names) if artist_names else "Unknown Artist"

        duration = parse_duration(item.get("duration_seconds") or item.get("duration"))
        if duration <= 0:
            return None

        album_info = item.get("album")
        album = (
            str(album_info.get("name")).strip()
            if isinstance(album_info, dict) and album_info.get("name")
            else None
        )

        return Track(
            key=make_track_key(cls.name, str(video_id)),
            raw_id=str(video_id),
            provider=cls.name,
            title=title,
            artist=artist,
            duration=duration,
            url=f"https://music.youtube.com/watch?v={video_id}",
            thumbnail_url=cls._pick_thumbnail(item.get("thumbnails")),
            album=album,
        )

    def _search_sync(self, query: str, limit: int) -> list[Track]:
        tracks: list[Track] = []
        seen_ids: set[str] = set()

        song_items = self._client.search(query, filter="songs", limit=limit) or []
        for item in song_items:
            track = self._parse_item(item)
            if track and track.raw_id not in seen_ids:
                seen_ids.add(track.raw_id)
                tracks.append(track)

        if len(tracks) < min(5, limit):
            video_items = self._client.search(query, filter="videos", limit=limit) or []
            for item in video_items:
                track = self._parse_item(item)
                if track and track.raw_id not in seen_ids:
                    seen_ids.add(track.raw_id)
                    tracks.append(track)
                if len(tracks) >= limit:
                    break

        return tracks[:limit]

    async def search(self, query: str, limit: int = 24) -> list[Track]:
        return await asyncio.to_thread(self._search_sync, query, limit)
