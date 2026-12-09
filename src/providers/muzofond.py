"""Muzofond (muzofond.fm) search provider with direct non-DRM MP3 links."""

from __future__ import annotations

import html
import logging
import re
from urllib.parse import quote, urljoin

import aiohttp

from src.http_client import HttpClient
from src.models import Track, make_track_key
from src.providers.base import MusicProvider

LOGGER = logging.getLogger(__name__)

MUZOFOND_BASE_URL = "https://muzofond.fm"
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
}

_SPLIT_ITEM_RE = re.compile(r'<li\s+class="item"(?=\s|>)')
_DATA_ID_RE = re.compile(r'data-id="([^"]+)"')
_DATA_DUR_RE = re.compile(r'data-duration="(\d+)"')
_DATA_IMG_RE = re.compile(r'data-img="([^"]+)"')
_PLAY_URL_RE = re.compile(r'<li\s+class="play"[^>]*data-url="([^"]+)"')
_ARTIST_RE = re.compile(r'<span\s+class="artist"[^>]*>(.*?)</span>', re.S)
_TRACK_RE = re.compile(r'<span\s+class="track"[^>]*>(.*?)</span>', re.S)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")


def _clean_text(raw: str) -> str:
    return html.unescape(_TAG_STRIP_RE.sub("", raw)).strip()


def parse_muzofond_html(
    page_html: str, base_url: str = MUZOFOND_BASE_URL, limit: int = 24
) -> list[Track]:
    """Parse Muzofond search HTML into deduplicated Tracks (grouping variant URLs)."""
    chunks = _SPLIT_ITEM_RE.split(page_html)[1:]
    tracks: list[Track] = []
    seen_ids: set[str] = set()
    fp_to_idx: dict[tuple[str, str, int], int] = {}

    for chunk in chunks:
        # Stop scanning chunk at the next list boundary if present
        chunk_head = chunk[:4000]
        url_match = _PLAY_URL_RE.search(chunk_head)
        artist_match = _ARTIST_RE.search(chunk_head)
        track_match = _TRACK_RE.search(chunk_head)
        if not url_match or not track_match:
            continue

        raw_url = url_match.group(1).strip()
        title = _clean_text(track_match.group(1))
        artist = _clean_text(artist_match.group(1)) if artist_match else ""
        if not artist:
            artist = "Unknown Artist"
        if not raw_url or not title:
            continue

        full_url = urljoin(base_url, raw_url)
        id_match = _DATA_ID_RE.search(chunk_head)
        raw_id = id_match.group(1).strip() if id_match else full_url
        if raw_id in seen_ids:
            continue
        seen_ids.add(raw_id)

        dur_match = _DATA_DUR_RE.search(chunk_head)
        duration = int(dur_match.group(1)) if dur_match else 0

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

        img_match = _DATA_IMG_RE.search(chunk_head)
        raw_img = img_match.group(1).strip() if img_match else ""
        thumbnail_url: str | None = None
        if raw_img and "no-cover" not in raw_img.lower() and "default" not in raw_img.lower():
            thumbnail_url = urljoin(base_url, raw_img)

        fp_to_idx[fp] = len(tracks)
        tracks.append(
            Track(
                key=make_track_key("muzofond", raw_id),
                raw_id=raw_id,
                provider="muzofond",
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


class MuzofondProvider(MusicProvider):
    name = "muzofond"

    def __init__(
        self,
        proxy_url: str | None = None,
        base_url: str = MUZOFOND_BASE_URL,
        http_client: HttpClient | None = None,
    ) -> None:
        self._proxy_url = proxy_url
        self._base_url = base_url.rstrip("/")
        self._http_client = http_client

    async def search(self, query: str, limit: int = 24) -> list[Track]:
        search_url = f"{self._base_url}/search/{quote(query.strip())}"
        timeout = aiohttp.ClientTimeout(total=8)

        if self._http_client is not None:
            session = self._http_client.get_session()
            async with session.get(
                search_url, headers=_HEADERS, proxy=self._proxy_url, timeout=timeout
            ) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"Muzofond search HTTP {resp.status}")
                page_html = await resp.text()
        else:
            async with aiohttp.ClientSession(timeout=timeout, headers=_HEADERS) as session:
                async with session.get(search_url, proxy=self._proxy_url) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f"Muzofond search HTTP {resp.status}")
                    page_html = await resp.text()

        return parse_muzofond_html(page_html, base_url=self._base_url, limit=limit)
