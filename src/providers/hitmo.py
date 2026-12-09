"""Hitmo (rus.hitmotop.com) search provider with direct non-DRM MP3 links."""

from __future__ import annotations

import html
import json
import logging
import re
from urllib.parse import urljoin

import aiohttp

from src.http_client import HttpClient
from src.models import Track, make_track_key, parse_duration
from src.providers.base import MusicProvider

LOGGER = logging.getLogger(__name__)

HITMO_BASE_URL = "https://rus.hitmotop.com"
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
}

_ITEM_RE = re.compile(
    r'<li[^>]*class="[^"]*tracks__item[^"]*"[^>]*data-musmeta=\'([^\']+)\'[^>]*>(.*?)</li>',
    re.S,
)
_DUR_RE = re.compile(r'class="track__fulltime">\s*([0-9:]+)\s*<')


def parse_hitmo_html(
    page_html: str, base_url: str = HITMO_BASE_URL, limit: int = 24
) -> list[Track]:
    """Parse Hitmo search results HTML into deduplicated Track instances with variant URLs."""
    tracks: list[Track] = []
    seen_ids: set[str] = set()
    fp_to_idx: dict[tuple[str, str, int], int] = {}

    for meta_raw, body in _ITEM_RE.findall(page_html):
        try:
            meta = json.loads(html.unescape(meta_raw))
        except json.JSONDecodeError:
            continue

        raw_url = str(meta.get("url") or "").strip()
        title = html.unescape(str(meta.get("title") or "")).strip()
        artist = html.unescape(str(meta.get("artist") or "")).strip() or "Unknown Artist"
        if not raw_url or not title:
            continue

        full_url = urljoin(base_url, raw_url)
        raw_id = str(meta.get("id") or full_url).strip()
        if raw_id in seen_ids:
            continue
        seen_ids.add(raw_id)

        dur_match = _DUR_RE.search(body)
        duration = parse_duration(dur_match.group(1)) if dur_match else 0

        # Group identical artist+title+~duration entries, keeping up to 2 alternate bitrate URLs.
        fp = (artist.lower(), title.lower(), duration // 3)
        if fp in fp_to_idx:
            existing_idx = fp_to_idx[fp]
            existing = tracks[existing_idx]
            if (
                full_url != existing.url
                and full_url not in existing.extra_urls
                and len(existing.extra_urls) < 2
            ):
                tracks[existing_idx] = Track(
                    key=existing.key,
                    raw_id=existing.raw_id,
                    provider=existing.provider,
                    title=existing.title,
                    artist=existing.artist,
                    duration=existing.duration,
                    url=existing.url,
                    thumbnail_url=existing.thumbnail_url,
                    album=existing.album,
                    extra_urls=(*existing.extra_urls, full_url),
                )
            continue

        raw_img = str(meta.get("img") or "").strip()
        thumbnail_url: str | None = None
        if raw_img and "no-cover" not in raw_img.lower():
            thumbnail_url = urljoin(base_url, raw_img)

        fp_to_idx[fp] = len(tracks)
        tracks.append(
            Track(
                key=make_track_key("hitmo", raw_id),
                raw_id=raw_id,
                provider="hitmo",
                title=title,
                artist=artist,
                duration=duration,
                url=full_url,
                thumbnail_url=thumbnail_url,
            )
        )
        if len(tracks) >= limit:
            break

    return tracks


class HitmoProvider(MusicProvider):
    name = "hitmo"

    def __init__(
        self,
        proxy_url: str | None = None,
        base_url: str = HITMO_BASE_URL,
        http_client: HttpClient | None = None,
    ) -> None:
        self._proxy_url = proxy_url
        self._base_url = base_url.rstrip("/")
        self._http_client = http_client

    async def search(self, query: str, limit: int = 24) -> list[Track]:
        timeout = aiohttp.ClientTimeout(total=8)
        if self._http_client is not None:
            session = self._http_client.get_session()
            async with session.get(
                f"{self._base_url}/search",
                params={"q": query},
                headers=_HEADERS,
                proxy=self._proxy_url,
                timeout=timeout,
            ) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"Hitmo search HTTP {resp.status}")
                page_html = await resp.text()
        else:
            async with aiohttp.ClientSession(timeout=timeout, headers=_HEADERS) as session:
                async with session.get(
                    f"{self._base_url}/search",
                    params={"q": query},
                    proxy=self._proxy_url,
                ) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f"Hitmo search HTTP {resp.status}")
                    page_html = await resp.text()
        return parse_hitmo_html(page_html, base_url=self._base_url, limit=limit)
