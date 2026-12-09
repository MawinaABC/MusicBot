"""Audius official public v1 API provider (cloud-native, zero DRM, zero API key)."""

from __future__ import annotations

import logging

import aiohttp

from src.http_client import DEFAULT_HEADERS, HttpClient
from src.models import Track, make_track_key
from src.providers.base import MusicProvider

LOGGER = logging.getLogger(__name__)

AUDIUS_API_URL = "https://api.audius.co"
AUDIUS_APP_NAME = "MusicBot"


def parse_audius_tracks(
    payload: dict, base_url: str = AUDIUS_API_URL, limit: int = 24
) -> list[Track]:
    """Parse Audius /v1/tracks/search JSON into Track objects."""
    items = payload.get("data") or []
    tracks: list[Track] = []
    seen_ids: set[str] = set()

    for item in items:
        if not isinstance(item, dict):
            continue
        raw_id = str(item.get("id") or "").strip()
        title = str(item.get("title") or "").strip()
        if not raw_id or not title or raw_id in seen_ids:
            continue
        if item.get("is_stream_gated"):
            continue
        seen_ids.add(raw_id)

        user = item.get("user") or {}
        artist = str(user.get("name") or "Audius").strip() or "Audius"
        duration = max(0, int(item.get("duration") or 0))
        if duration <= 0:
            continue

        artwork = item.get("artwork") or {}
        thumb = (
            artwork.get("480x480")
            or artwork.get("150x150")
            or artwork.get("1000x1000")
        )
        stream_url = f"{base_url.rstrip('/')}/v1/tracks/{raw_id}/stream?app_name={AUDIUS_APP_NAME}"

        tracks.append(
            Track(
                key=make_track_key("audius", raw_id),
                raw_id=raw_id,
                provider="audius",
                title=title,
                artist=artist,
                duration=duration,
                url=stream_url,
                thumbnail_url=str(thumb) if thumb else None,
            )
        )
        if len(tracks) >= limit:
            break

    return tracks


class AudiusProvider(MusicProvider):
    name = "audius"

    def __init__(
        self,
        proxy_url: str | None = None,
        base_url: str = AUDIUS_API_URL,
        http_client: HttpClient | None = None,
    ) -> None:
        self._proxy_url = proxy_url
        self._base_url = base_url.rstrip("/")
        self._http_client = http_client

    async def search(self, query: str, limit: int = 24) -> list[Track]:
        url = f"{self._base_url}/v1/tracks/search"
        params = {"query": query.strip(), "app_name": AUDIUS_APP_NAME}
        timeout = aiohttp.ClientTimeout(total=8)

        if self._http_client is not None:
            session = self._http_client.get_session()
            async with session.get(
                url,
                params=params,
                headers=DEFAULT_HEADERS,
                proxy=self._proxy_url,
                timeout=timeout,
            ) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"Audius search HTTP {resp.status}")
                payload = await resp.json()
        else:
            async with aiohttp.ClientSession(
                timeout=timeout, headers=DEFAULT_HEADERS
            ) as session:
                async with session.get(url, params=params, proxy=self._proxy_url) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f"Audius search HTTP {resp.status}")
                    payload = await resp.json()

        return parse_audius_tracks(payload, base_url=self._base_url, limit=limit)
