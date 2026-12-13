"""Universal music link resolver: SoundCloud, Spotify (tracks/playlists/albums), Deezer, YouTube, Apple, Yandex, Shazam, TikTok."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from dataclasses import dataclass
from typing import Any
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
_NEXT_DATA_RE = re.compile(
    r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>', re.I | re.S
)
_YT_NOISE_RE = re.compile(
    r"[\(\[](?:official\s*(?:music\s*)?(?:video|audio|lyric\s*video|visualizer)|hd|4k|lyrics?|mv|m/v|клип|премьера\s*клипа)[\)\]]",
    re.I,
)
_TOPIC_SUFFIX_RE = re.compile(r"\s*-\s*Topic$", re.I)
_SPOTIFY_ENTITY_RE = re.compile(
    r"/(track|playlist|album)/([A-Za-z0-9]{10,32})", re.I
)
_DEEZER_ENTITY_RE = re.compile(
    r"/(track|playlist|album)/(\d+)", re.I
)


@dataclass(frozen=True, slots=True)
class ResolvedLink:
    platform: str  # soundcloud | spotify | deezer | youtube | apple | yandex | shazam | tiktok
    kind: str  # track | playlist | album | user | query
    label: str
    search_query: str | None = None
    sc_entries: tuple[dict, ...] = ()
    track_queries: tuple[str, ...] = ()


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
    if "deezer.com" in host or host in {"deezer.page.link", "link.deezer.com"}:
        return "deezer"
    if "youtube.com" in host or host == "youtu.be":
        return "youtube"
    if "music.apple.com" in host or "itunes.apple.com" in host:
        return "apple"
    if "music.yandex." in host:
        return "yandex"
    if "shazam.com" in host:
        return "shazam"
    if "tiktok.com" in host:
        return "tiktok"
    return None


def _clean_external_query(text: str) -> str:
    cleaned = html.unescape(text or "")
    cleaned = _YT_NOISE_RE.sub("", cleaned)
    cleaned = re.sub(
        r"\s*[\|•·]\s*(?:Spotify|YouTube|Apple Music|Яндекс Музыка|Shazam|Deezer|TikTok).*$",
        "",
        cleaned,
        flags=re.I,
    )
    cleaned = re.sub(
        r"\s*—\s*(?:Яндекс Музыка|Apple Music|Shazam|Deezer).*$",
        "",
        cleaned,
        flags=re.I,
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -—–|·")
    return cleaned


def _extract_meta_title_desc(page_html: str) -> tuple[str, str]:
    m_title = (
        _OG_TITLE_RE.search(page_html)
        or _OG_TITLE_REV_RE.search(page_html)
        or _HTML_TITLE_RE.search(page_html)
    )
    m_desc = _OG_DESC_RE.search(page_html)
    title = html.unescape(m_title.group(1)).strip() if m_title else ""
    desc = html.unescape(m_desc.group(1)).strip() if m_desc else ""
    return title, desc


def parse_spotify_embed_tracklist(embed_html: str, max_tracks: int = 24) -> tuple[str, list[str]]:
    """Extract (collection_title, ['Artist Title', ...]) from Spotify public embed __NEXT_DATA__."""
    match = _NEXT_DATA_RE.search(embed_html or "")
    if not match:
        return "", []
    try:
        payload = json.loads(match.group(1))
    except Exception:  # noqa: BLE001
        return "", []

    # Traverse nested dict for 'entity' containing 'trackList'
    entity: dict[str, Any] | None = None
    stack: list[Any] = [payload]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            if "trackList" in cur and isinstance(cur["trackList"], list):
                entity = cur
                break
            for val in cur.values():
                if isinstance(val, (dict, list)):
                    stack.append(val)
        elif isinstance(cur, list):
            for val in cur:
                if isinstance(val, (dict, list)):
                    stack.append(val)

    if not entity:
        return "", []

    collection_title = str(entity.get("name") or entity.get("title") or "").strip()
    queries: list[str] = []
    seen: set[str] = set()
    for item in entity.get("trackList") or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or item.get("name") or "").strip()
        subtitle = str(item.get("subtitle") or "").strip()
        if not subtitle and isinstance(item.get("artists"), list):
            subtitle = ", ".join(
                str(a.get("name") or "").strip()
                for a in item["artists"]
                if isinstance(a, dict) and a.get("name")
            )
        if not title:
            continue
        # Use primary artist for cleanest search hit
        primary_artist = subtitle.split(",")[0].strip() if subtitle else ""
        q = _clean_external_query(
            f"{primary_artist} {title}".strip()
            if primary_artist and primary_artist.lower() not in title.lower()
            else title
        )
        if q and q.lower() not in seen:
            seen.add(q.lower())
            queries.append(q)
            if len(queries) >= max_tracks:
                break

    return collection_title, queries


class LinkResolver:
    """Resolve SoundCloud links natively and external streaming links into queries or tracklists."""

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
            LOGGER.debug("JSON fetch failed for %s: %s", url, exc)
        return None

    async def _fetch_html(self, url: str, max_bytes: int = 131_072) -> str:
        session = self.http_client.get_session()
        try:
            async with session.get(
                url,
                allow_redirects=True,
                timeout=aiohttp.ClientTimeout(total=8),
                proxy=self.proxy_url,
            ) as resp:
                if resp.status == 200:
                    buf = bytearray()
                    async for chunk in resp.content.iter_chunked(32_768):
                        if not chunk:
                            continue
                        buf.extend(chunk)
                        if len(buf) >= max_bytes:
                            break
                    return bytes(buf[:max_bytes]).decode("utf-8", errors="ignore")
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("HTML fetch failed for %s: %s", url, exc)
        return ""

    async def _follow_redirects(self, url: str) -> str:
        session = self.http_client.get_session()
        try:
            async with session.get(
                url,
                allow_redirects=True,
                timeout=aiohttp.ClientTimeout(total=8),
                proxy=self.proxy_url,
            ) as resp:
                return str(resp.url)
        except Exception:  # noqa: BLE001
            return url

    async def _resolve_spotify(self, url: str) -> ResolvedLink | None:
        final_url = url
        host = (urlparse(url).hostname or "").lower()
        if host in {"spotify.link", "spoti.fi"}:
            final_url = await self._follow_redirects(url)

        # Check if URL is a Spotify playlist or album -> extract full tracklist via embed page!
        m_ent = _SPOTIFY_ENTITY_RE.search(final_url)
        if m_ent and m_ent.group(1).lower() in {"playlist", "album"}:
            ent_kind = m_ent.group(1).lower()
            ent_id = m_ent.group(2)
            embed_url = f"https://open.spotify.com/embed/{ent_kind}/{ent_id}"
            embed_html = await self._fetch_html(embed_url, max_bytes=393_216)
            col_title, track_queries = parse_spotify_embed_tracklist(embed_html, max_tracks=20)
            if track_queries:
                return ResolvedLink(
                    platform="spotify",
                    kind=ent_kind,
                    label=col_title or ("Плейлист" if ent_kind == "playlist" else "Альбом"),
                    track_queries=tuple(track_queries),
                )

        # Single track: fetch Spotify oEmbed + page OG metadata concurrently (2x faster)
        oembed_url = f"https://open.spotify.com/oembed?url={quote(final_url, safe='')}"
        oembed, page_html = await asyncio.gather(
            self._fetch_json(oembed_url),
            self._fetch_html(final_url),
        )
        og_title, og_desc = _extract_meta_title_desc(page_html)

        title = str((oembed or {}).get("title") or og_title or "").strip()
        artist = ""
        if og_desc:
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
            label=query,
            search_query=query,
        )

    async def _resolve_deezer(self, url: str) -> ResolvedLink | None:
        final_url = url
        host = (urlparse(url).hostname or "").lower()
        if "page.link" in host or host == "link.deezer.com":
            final_url = await self._follow_redirects(url)

        m = _DEEZER_ENTITY_RE.search(final_url)
        if not m:
            return None
        kind, entity_id = m.group(1).lower(), m.group(2)
        data = await self._fetch_json(f"https://api.deezer.com/{kind}/{entity_id}")
        if not data or data.get("error"):
            return None

        if kind == "track":
            title = str(data.get("title") or "").strip()
            artist = str((data.get("artist") or {}).get("name") or "").strip()
            query = _clean_external_query(f"{artist} {title}".strip())
            if not query:
                return None
            return ResolvedLink(
                platform="deezer",
                kind="query",
                label=query,
                search_query=query,
            )

        # Album or Playlist
        col_title = str(data.get("title") or "").strip()
        raw_items = ((data.get("tracks") or {}).get("data") or [])[:20]
        queries: list[str] = []
        seen: set[str] = set()
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            t_title = str(item.get("title") or "").strip()
            t_artist = str((item.get("artist") or {}).get("name") or "").strip()
            q = _clean_external_query(f"{t_artist} {t_title}".strip())
            if q and q.lower() not in seen:
                seen.add(q.lower())
                queries.append(q)
        if queries:
            return ResolvedLink(
                platform="deezer",
                kind=kind,
                label=col_title or ("Плейлист" if kind == "playlist" else "Альбом"),
                track_queries=tuple(queries),
            )
        return None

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
        if (
            raw_author
            and " - " not in clean_title
            and " — " not in clean_title
            and raw_author.lower() not in clean_title.lower()
        ):
            query = f"{raw_author} {clean_title}"
        else:
            query = clean_title
        return ResolvedLink(
            platform="youtube",
            kind="query",
            label=query,
            search_query=query,
        )

    async def _resolve_apple(self, url: str) -> ResolvedLink | None:
        page_html = await self._fetch_html(url)
        og_title, _og_desc = _extract_meta_title_desc(page_html)
        if not og_title:
            return None
        cleaned = re.sub(r"\s+on Apple Music$", "", og_title, flags=re.I)
        cleaned = re.sub(r"\s+by\s+", " ", cleaned, count=1, flags=re.I)
        query = _clean_external_query(cleaned)
        if not query:
            return None
        return ResolvedLink(
            platform="apple",
            kind="query",
            label=query,
            search_query=query,
        )

    async def _resolve_yandex(self, url: str) -> ResolvedLink | None:
        page_html = await self._fetch_html(url)
        og_title, og_desc = _extract_meta_title_desc(page_html)
        raw = og_title or og_desc
        if not raw:
            return None
        cleaned = re.sub(r"\.\s*Слушать.*$", "", raw, flags=re.I)
        query = _clean_external_query(cleaned)
        if not query:
            return None
        return ResolvedLink(
            platform="yandex",
            kind="query",
            label=query,
            search_query=query,
        )

    async def _resolve_shazam(self, url: str) -> ResolvedLink | None:
        page_html = await self._fetch_html(url)
        og_title, _og_desc = _extract_meta_title_desc(page_html)
        if not og_title:
            return None
        # Shazam format: "Track Name - Artist: Song Lyrics, Music Videos & Concerts"
        cleaned = re.sub(r":\s*Song Lyrics.*$", "", og_title, flags=re.I)
        cleaned = re.sub(r"\s+by\s+", " ", cleaned, count=1, flags=re.I)
        query = _clean_external_query(cleaned)
        if not query:
            return None
        return ResolvedLink(
            platform="shazam",
            kind="query",
            label=query,
            search_query=query,
        )

    async def _resolve_tiktok(self, url: str) -> ResolvedLink | None:
        oembed_url = f"https://www.tiktok.com/oembed?url={quote(url, safe='')}"
        data = await self._fetch_json(oembed_url)
        if not data:
            return None
        raw_title = str(data.get("title") or "").strip()
        # Strip hashtags from TikTok captions to isolate song/artist keywords
        cleaned = re.sub(r"#\S+", "", raw_title).strip()
        query = _clean_external_query(cleaned)
        if len(query) < 3:
            return None
        return ResolvedLink(
            platform="tiktok",
            kind="query",
            label=query[:80],
            search_query=query[:80],
        )

    async def resolve_canonical_query(self, raw_query: str) -> str | None:
        """Use keyless public Deezer catalog search to spell-correct typos into 'Artist Title'."""
        cleaned = " ".join((raw_query or "").strip().split())
        if len(cleaned) < 3 or len(cleaned) > 100:
            return None
        data = await self._fetch_json(
            f"https://api.deezer.com/search?q={quote(cleaned, safe='')}&limit=1"
        )
        if not data:
            return None
        items = data.get("data") or []
        if not items or not isinstance(items[0], dict):
            return None
        top = items[0]
        title = str(top.get("title_short") or top.get("title") or "").strip()
        artist = str((top.get("artist") or {}).get("name") or "").strip()
        if not title:
            return None
        candidate = f"{artist} {title}".strip() if artist else title
        if candidate.lower() == cleaned.lower():
            return None
        return candidate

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
                        label=label or "Музыка по ссылке",
                        sc_entries=tuple(entries),
                    )
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("SoundCloud link resolve failed for %s: %s", url, exc)
            return None

        if platform == "spotify":
            return await self._resolve_spotify(url)
        if platform == "deezer":
            return await self._resolve_deezer(url)
        if platform == "youtube":
            return await self._resolve_youtube(url)
        if platform == "apple":
            return await self._resolve_apple(url)
        if platform == "yandex":
            return await self._resolve_yandex(url)
        if platform == "shazam":
            return await self._resolve_shazam(url)
        if platform == "tiktok":
            return await self._resolve_tiktok(url)
        return None
