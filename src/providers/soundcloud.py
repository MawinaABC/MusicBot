"""SoundCloud search provider via yt-dlp."""

from __future__ import annotations

import asyncio
import logging

import yt_dlp

from src.models import Track, make_track_key, parse_duration
from src.providers.base import MusicProvider

LOGGER = logging.getLogger(__name__)


class _QuietLogger:
    def debug(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        LOGGER.debug("yt-dlp scsearch warning: %s", msg)

    def error(self, msg: str) -> None:
        LOGGER.debug("yt-dlp scsearch error: %s", msg)


class SoundCloudProvider(MusicProvider):
    name = "soundcloud"

    def __init__(self, proxy_url: str | None = None) -> None:
        self._proxy_url = proxy_url

    def _search_sync(self, query: str, limit: int) -> list[Track]:
        fetch_limit = min(max(limit * 2, limit + 10), 40)
        ydl_opts: dict = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "extract_flat": True,
            "ignoreerrors": True,
            "socket_timeout": 15,
            "logger": _QuietLogger(),
        }
        if self._proxy_url:
            ydl_opts["proxy"] = self._proxy_url

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(f"scsearch{fetch_limit}:{query}", download=False)

        if not info or "entries" not in info:
            return []

        full_tracks: list[Track] = []
        preview_tracks: list[Track] = []
        seen_ids: set[str] = set()

        for entry in info.get("entries") or []:
            if not isinstance(entry, dict):
                continue
            raw_id = str(entry.get("id") or entry.get("url") or "").strip()
            url = str(entry.get("webpage_url") or entry.get("url") or "").strip()
            title = str(entry.get("title") or "").strip()
            if not raw_id or not url or not title or raw_id in seen_ids:
                continue

            seen_ids.add(raw_id)
            artist = str(
                entry.get("artist")
                or entry.get("uploader")
                or entry.get("channel")
                or "SoundCloud"
            ).strip()
            duration = parse_duration(entry.get("duration"))
            thumbnail_url = entry.get("thumbnail")

            track = Track(
                key=make_track_key(self.name, raw_id),
                raw_id=raw_id,
                provider=self.name,
                title=title,
                artist=artist,
                duration=duration,
                url=url,
                thumbnail_url=str(thumbnail_url) if thumbnail_url else None,
            )
            # SoundCloud Go+ previews are typically capped at 30 seconds.
            if 0 < duration <= 31:
                preview_tracks.append(track)
            else:
                full_tracks.append(track)

        combined = full_tracks if full_tracks else preview_tracks
        return combined[:limit]

    async def search(self, query: str, limit: int = 24) -> list[Track]:
        return await asyncio.to_thread(self._search_sync, query, limit)
