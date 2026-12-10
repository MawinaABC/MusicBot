"""Lyrics fetcher (LRCLIB, no API key) and search-by-lyrics-line engine (Genius/LRCLIB)."""

from __future__ import annotations

import logging
import re

import aiohttp

from src.cache import TTLCache
from src.http_client import HttpClient
from src.models import LyricsResult

LOGGER = logging.getLogger(__name__)

_LRCLIB_BASE = "https://lrclib.net/api"
_GENIUS_MULTI_SEARCH = "https://genius.com/api/search/multi"
_LRCLIB_HEADERS = {
    "User-Agent": "MusicBot/2.0 (https://github.com/MawinaABC/MusicBot)",
    "Accept": "application/json",
}
_CLEAN_PARENS_RE = re.compile(
    r"[\(\[](?:official|audio|video|lyrics?|hd|hq|remaster\w*|slowed|reverb|remix|rmx|nightcore|sped\s*up|live|feat\.?[^\)\]]*)[\)\]]",
    re.I,
)
_FEAT_RE = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\s+.*$", re.I)


def _clean_for_lyrics(text: str) -> str:
    cleaned = _CLEAN_PARENS_RE.sub("", text or "")
    cleaned = _FEAT_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -—–")
    return cleaned


class LyricsService:
    """Async lyrics retrieval via LRCLIB + lyric-snippet-to-song lookup."""

    def __init__(self, http_client: HttpClient, proxy_url: str | None = None) -> None:
        self.http_client = http_client
        self.proxy_url = proxy_url
        self._cache: TTLCache[tuple[str, str], LyricsResult | None] = TTLCache(
            max_entries=128, ttl_sec=1800.0
        )

    async def get_lyrics(
        self, artist: str, title: str, duration: int = 0
    ) -> LyricsResult | None:
        clean_artist = _clean_for_lyrics(artist)
        clean_title = _clean_for_lyrics(title)
        cache_key = (clean_artist.lower(), clean_title.lower())
        hit, cached = self._cache.get(cache_key)
        if hit:
            return cached

        session = self.http_client.get_session()
        timeout = aiohttp.ClientTimeout(total=8)

        # 1. Exact lookup via /api/get when artist & title are clean
        if clean_artist and clean_title:
            params: dict[str, str | int] = {
                "artist_name": clean_artist,
                "track_name": clean_title,
            }
            if duration > 0:
                params["duration"] = int(duration)
            try:
                async with session.get(
                    f"{_LRCLIB_BASE}/get",
                    params=params,
                    headers=_LRCLIB_HEADERS,
                    timeout=timeout,
                    proxy=self.proxy_url,
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json(content_type=None)
                        res = self._parse_lrclib_item(data)
                        if res is not None:
                            self._cache.set(cache_key, res)
                            return res
            except Exception as exc:  # noqa: BLE001
                LOGGER.debug("LRCLIB /get failed: %s", exc)

        # 2. Fuzzy search via /api/search
        query = f"{clean_artist} {clean_title}".strip() or f"{artist} {title}".strip()
        if not query:
            return None
        try:
            async with session.get(
                f"{_LRCLIB_BASE}/search",
                params={"q": query},
                headers=_LRCLIB_HEADERS,
                timeout=timeout,
                proxy=self.proxy_url,
            ) as resp:
                if resp.status == 200:
                    items = await resp.json(content_type=None)
                    if isinstance(items, list):
                        best = self._pick_best_lrclib(items, duration)
                        self._cache.set(cache_key, best)
                        return best
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("LRCLIB /search failed: %s", exc)

        self._cache.set(cache_key, None, ttl_sec=300.0)
        return None

    @staticmethod
    def _parse_lrclib_item(item: object) -> LyricsResult | None:
        if not isinstance(item, dict):
            return None
        plain = str(item.get("plainLyrics") or "").strip()
        synced = str(item.get("syncedLyrics") or "").strip() or None
        if not plain and synced:
            # Strip [mm:ss.xx] timestamps if only synced lyrics exist
            plain = re.sub(r"^\[\d{2}:\d{2}(?:\.\d+)?\]\s*", "", synced, flags=re.M).strip()
        if not plain:
            return None
        return LyricsResult(
            track_name=str(item.get("trackName") or "").strip(),
            artist_name=str(item.get("artistName") or "").strip(),
            plain_lyrics=plain,
            synced_lyrics=synced,
            source="LRCLIB",
        )

    def _pick_best_lrclib(
        self, items: list[object], target_duration: int
    ) -> LyricsResult | None:
        candidates: list[tuple[int, LyricsResult]] = []
        for raw in items:
            parsed = self._parse_lrclib_item(raw)
            if parsed is None or not isinstance(raw, dict):
                continue
            dur = int(raw.get("duration") or 0)
            diff = abs(dur - target_duration) if (target_duration > 0 and dur > 0) else 60
            candidates.append((diff, parsed))
        if not candidates:
            return None
        candidates.sort(key=lambda pair: pair[0])
        return candidates[0][1]

    async def find_songs_by_lyrics(
        self, snippet: str, limit: int = 5
    ) -> list[tuple[str, str]]:
        """Find candidate (artist, title) songs matching a remembered lyric line."""
        clean_snippet = " ".join((snippet or "").strip().split())
        if len(clean_snippet) < 3:
            return []

        session = self.http_client.get_session()
        timeout = aiohttp.ClientTimeout(total=8)
        results: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()

        # 1. Primary: Genius public multi-search JSON (has dedicated 'lyric' hit section)
        try:
            async with session.get(
                _GENIUS_MULTI_SEARCH,
                params={"q": clean_snippet, "per_page": 5},
                timeout=timeout,
                proxy=self.proxy_url,
            ) as resp:
                if resp.status == 200:
                    payload = await resp.json(content_type=None)
                    sections = ((payload or {}).get("response") or {}).get("sections") or []
                    # Prefer lyric matches first, then top_hit/song
                    priority_order = {"lyric": 0, "top_hit": 1, "song": 2}
                    ordered_sections = sorted(
                        (s for s in sections if isinstance(s, dict) and s.get("type") in priority_order),
                        key=lambda s: priority_order[s["type"]],
                    )
                    for sec in ordered_sections:
                        for hit in sec.get("hits") or []:
                            res = (hit or {}).get("result") or {}
                            if res.get("_type") not in (None, "song"):
                                continue
                            title = str(res.get("title") or "").strip()
                            artist = str(
                                (res.get("primary_artist") or {}).get("name")
                                or res.get("artist_names")
                                or ""
                            ).strip()
                            if not title or not artist:
                                continue
                            key = (artist.lower(), title.lower())
                            if key not in seen:
                                seen.add(key)
                                results.append((artist, title))
                                if len(results) >= limit:
                                    return results
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("Genius lyric search skipped: %s", exc)

        # 2. Fallback: LRCLIB general search
        if not results:
            try:
                async with session.get(
                    f"{_LRCLIB_BASE}/search",
                    params={"q": clean_snippet},
                    headers=_LRCLIB_HEADERS,
                    timeout=timeout,
                    proxy=self.proxy_url,
                ) as resp:
                    if resp.status == 200:
                        items = await resp.json(content_type=None)
                        if isinstance(items, list):
                            for item in items:
                                if not isinstance(item, dict):
                                    continue
                                title = str(item.get("trackName") or "").strip()
                                artist = str(item.get("artistName") or "").strip()
                                if not title or not artist:
                                    continue
                                key = (artist.lower(), title.lower())
                                if key not in seen:
                                    seen.add(key)
                                    results.append((artist, title))
                                    if len(results) >= limit:
                                        break
            except Exception as exc:  # noqa: BLE001
                LOGGER.debug("LRCLIB fallback lyric search skipped: %s", exc)

        return results
