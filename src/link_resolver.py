"""Universal music link resolver: SoundCloud, Spotify, YouTube, Apple Music, Yandex Music."""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass
from urllib.parse import quote, urlparse

import aiohttp

from src.http_client import HttpClient
from src.providers.sc_api import SoundCloudApiClient

LOGGER = logging.getLogger(__name__)

_OG_TITLE_RE = re.compile(
    r'<meta[^>]+(?:property|name)=["\'](?:og:title|twitter:title)["\'][^>]+content=["\']([^"\']+)["\']',
    re.I,
)
_OG_TITLE_REV_RE = re.compile(
    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\'](?:og:title|twitter:title)["\']',
    re.I,
)
_OG_DESC_RE = re.compile(
    r'<meta[^>]+(?:property|name)=["\'](?:og:description|description)["\'][^>]+content=["\']([^"\']+)["\']',
    re.I,
)
_HTML_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_YT_NOISE_RE = re.compile(
    r"[\(\[](?:official\s*(?:music\s*)?(?:video|audio|lyric\s*video|visualizer)|hd|4k|lyrics?|mv|m/v|клип|премьера\s*клипа)[\)\]]",
    re.I,
)
_TOPIC_SUFFIX_RE = re.compile(r"\s*-\s*Topic$", re.I)


@dataclass(frozen=True, slots=True)
class ResolvedLink:
    platform: str  # soundcloud | spotify | youtube | apple | yandex
    kind: str  # track | playlist | user | query
    label: str
    search_query: str | None = None
    sc_entries: tuple[dict, ...] = ()


def detect_music_platform(url: str) -> str | None:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return None
    if not host:
        return None
    if "soundcloud.com" in host or host == "on.soundcloud.com":
        return "soundcloud"
    if "spotify.com" in host or host in {"spotify.link", "spoti.fi"}:
        return "spotify"
    if "youtube.com" in host or host == "youtu.be":
        return "youtube"
    if "music.apple.com" in host or "itunes.apple.com" in host:
        return "apple"
    if "music.yandex." in host:
        return "yandex"
    return None


def _clean_external_query(text: str) -> str:
    cleaned = html.unescape(text or "")
    cleaned = _YT_NOISE_RE.sub("", cleaned)
    cleaned = re.sub(r"\s*[\|•·]\s*(?:Spotify|YouTube|Apple Music|Яндекс Музыка).*$", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\s*—\s*(?:Яндекс Музыка|Apple Music).*$", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -—–|·")
    return cleaned


def _extract_meta_title_desc(page_html: str) -> tuple[str, str]:
    m_title = _OG_TITLE_RE.search(page_html) or _OG_TITLE_REV_RE.search(page_html) or _HTML_TITLE_RE.search(page_html)
    m_desc = _OG_DESC_RE.search(page_html)
    title = html.unescape(m_title.group(1)).strip() if m_title else ""
    desc = html.unescape(m_desc.group(1)).strip() if m_desc else ""
    return title, desc


class LinkResolver:
    """Resolve SoundCloud links natively and external streaming links into search queries."""

    def __init__(
        self,
        http_client: HttpClient,
        sc_api: SoundCloudApiClient | None = None,
        proxy_url: str | None = None,
    ) -> None:
        self.http_client = http_client
        self.sc_api = sc_api
        self.proxy_url = proxy_url

    async def _fetch_json(self, url: str) -> dict | None:
        session = self.http_client.get_session()
        try:
            async with session.get(
                url,
                timeout=aiohttp.ClientTimeout(total=8),
                proxy=self.proxy_url,
            ) as resp:
                if resp.status == 200:
                    return await resp.json(content_type=None)
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("oEmbed JSON fetch failed for %s: %s", url, exc)
        return None

    async def _fetch_html(self, url: str) -> str:
        session = self.http_client.get_session()
        try:
            async with session.get(
                url,
                allow_redirects=True,
                timeout=aiohttp.ClientTimeout(total=8),
                proxy=self.proxy_url,
            ) as resp:
                if resp.status == 200:
                    # Only read first 128 KB (meta tags are always in <head>)
                    raw = await resp.content.read(131_072)
                    return raw.decode("utf-8", errors="ignore")
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("HTML meta fetch failed for %s: %s", url, exc)
        return ""

    async def _resolve_spotify(self, url: str) -> ResolvedLink | None:
        # 1. Try Spotify's public oEmbed API + page OG description (contains artist!)
        oembed_url = f"https://open.spotify.com/oembed?url={quote(url, safe='')}"
        oembed = await self._fetch_json(oembed_url)
        page_html = await self._fetch_html(url)
        og_title, og_desc = _extract_meta_title_desc(page_html)

        title = str((oembed or {}).get("title") or og_title or "").strip()
        # Spotify og:description format: "Artist · Song · 2023" or "Listen to Song on Spotify. Artist · Song"
        artist = ""
        if og_desc:
            # Pattern: "Artist · Song · 2021" or "Artist · Single · 2021"
            parts = [p.strip() for p in re.split(r"[·•]", og_desc) if p.strip()]
            if parts:
                first = re.sub(r"^Listen to .+ on Spotify\.\s*", "", parts[0], flags=re.I).strip()
                if first and first.lower() not in {"song", "track", "playlist", "album", "spotify"}:
                    artist = first

        if not title:
            return None
        query = f"{artist} {title}".strip() if artist and artist.lower() not in title.lower() else title
        query = _clean_external_query(query)
        if not query:
            return None
        return ResolvedLink(
            platform="spotify",
            kind="query",
            label=f"Spotify: {query}",
            search_query=query,
        )

    async def _resolve_youtube(self, url: str) -> ResolvedLink | None:
        oembed_url = f"https://www.youtube.com/oembed?url={quote(url, safe='')}&format=json"
        data = await self._fetch_json(oembed_url)
        if not data:
            return None
        raw_title = str(data.get("title") or "").strip()
        raw_author = _TOPIC_SUFFIX_RE.sub("", str(data.get("author_name") or "").strip())
        clean_title = _clean_external_query(raw_title)
        if not clean_title:
            return None
        if raw_author and " - " not in clean_title and " — " not in clean_title and raw_author.lower() not in clean_title.lower():
            query = f"{raw_author} {clean_title}"
        else:
            query = clean_title
        return ResolvedLink(
            platform="youtube",
            kind="query",
            label=f"YouTube: {query}",
            search_query=query,
        )

    async def _resolve_apple(self, url: str) -> ResolvedLink | None:
        page_html = await self._fetch_html(url)
        og_title, _og_desc = _extract_meta_title_desc(page_html)
        if not og_title:
            return None
        # Typical format: "Song Name by Artist on Apple Music" or "Песня — Исполнитель — Apple Music"
        cleaned = re.sub(r"\s+on Apple Music$", "", og_title, flags=re.I)
        cleaned = re.sub(r"\s+by\s+", " ", cleaned, count=1, flags=re.I)
        query = _clean_external_query(cleaned)
        if not query:
            return None
        return ResolvedLink(
            platform="apple",
            kind="query",
            label=f"Apple Music: {query}",
            search_query=query,
        )

    async def _resolve_yandex(self, url: str) -> ResolvedLink | None:
        page_html = await self._fetch_html(url)
        og_title, og_desc = _extract_meta_title_desc(page_html)
        raw = og_title or og_desc
        if not raw:
            return None
        # Typical Yandex Music title: "Кукушка — Кино. Слушать онлайн на Яндекс Музыке"
        cleaned = re.sub(r"\.\s*Слушать.*$", "", raw, flags=re.I)
        query = _clean_external_query(cleaned)
        if not query:
            return None
        return ResolvedLink(
            platform="yandex",
            kind="query",
            label=f"Яндекс Музыка: {query}",
            search_query=query,
        )

    async def resolve(self, url: str) -> ResolvedLink | None:
        platform = detect_music_platform(url)
        if platform is None:
            return None

        if platform == "soundcloud" and self.sc_api is not None:
            try:
                kind, entries, label = await self.sc_api.resolve_url(url)
                if entries:
                    return ResolvedLink(
                        platform="soundcloud",
                        kind=kind,
                        label=label or "SoundCloud",
                        sc_entries=tuple(entries),
                    )
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("SoundCloud link resolve failed for %s: %s", url, exc)
            return None

        if platform == "spotify":
            return await self._resolve_spotify(url)
        if platform == "youtube":
            return await self._resolve_youtube(url)
        if platform == "apple":
            return await self._resolve_apple(url)
        if platform == "yandex":
            return await self._resolve_yandex(url)
        return None
