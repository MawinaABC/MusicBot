"""Direct async SoundCloud API v2 client with auto client_id rotation and DRM filtering."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING, Any

import aiohttp

from src.cache import SingleFlight, TTLCache
from src.http_client import HttpClient

if TYPE_CHECKING:
    from src.storage import Storage

LOGGER = logging.getLogger(__name__)

_API_V2_BASE = "https://api-v2.soundcloud.com"
_SOUNDCLOUD_HOME = "https://soundcloud.com/"
_SCRIPT_SRC_RE = re.compile(r'<script[^>]+src="(https://[^"]+sndcdn\.com[^"]+\.js)"')
_CLIENT_ID_RE = re.compile(r'client_id\s*:\s*"([0-9a-zA-Z]{32})"')
_ARTWORK_SIZE_RE = re.compile(r"-(?:large|t\d+x\d+|small|tiny|mini|crop)\.(jpg|png)", re.I)

_SC_HEADERS: dict[str, str] = {
    "Origin": "https://soundcloud.com",
    "Referer": "https://soundcloud.com/",
    "Accept": "application/json, text/javascript, */*; q=0.01",
}


def upgrade_artwork_url(url: str | None, size: str = "t300x300") -> str | None:
    """Upgrade SoundCloud's blurry 100x100 '-large' cover to crisp 300x300 JPEG."""
    if not url:
        return None
    if _ARTWORK_SIZE_RE.search(url):
        return _ARTWORK_SIZE_RE.sub(rf"-{size}.\1", url, count=1)
    return url


def select_best_transcodings(
    raw_track: dict[str, Any],
) -> tuple[bool, str | None, str | None, str | None]:
    """Analyze SoundCloud API v2 transcodings and pick the highest-quality playable streams.

    Returns:
        (is_drm_or_snipped, best_progressive_url, best_hls_url, best_codec_tag)
    """
    policy = str(raw_track.get("policy") or "").upper()
    if policy == "BLOCK":
        return True, None, None, None

    transcodings = (raw_track.get("media") or {}).get("transcodings") or []
    best_prog: tuple[int, str, str] | None = None
    best_hls: tuple[int, str, str] | None = None

    for tr in transcodings:
        if not isinstance(tr, dict):
            continue
        url = str(tr.get("url") or "").strip()
        if not url:
            continue
        fmt = tr.get("format") or {}
        protocol = str(fmt.get("protocol") or "").lower()
        mime = str(fmt.get("mime_type") or "").lower()
        preset = str(tr.get("preset") or "").lower()
        snipped = bool(tr.get("snipped")) or "/preview/" in url

        # Skip DRM-encrypted streams and broken ABR formats
        if protocol.startswith(("ctr-", "cbc-")) or preset.startswith("abr"):
            continue
        if snipped:
            continue

        is_aac = "aac" in preset or "mp4" in mime or "aac" in mime
        is_mp3 = "mp3" in preset or "mpeg" in mime
        is_opus = "opus" in preset or "ogg" in mime

        if protocol == "progressive":
            if "320" in preset:
                rank, tag = 95, "mp3_320"
            elif is_aac and "256" in preset:
                rank, tag = 100, "aac_256"
            elif is_aac and "160" in preset:
                rank, tag = 85, "aac_160"
            elif is_mp3:
                rank, tag = 70, "mp3_prog"
            elif is_aac:
                rank, tag = 62, "aac_prog"
            else:
                rank, tag = 50, "prog"
            if best_prog is None or rank > best_prog[0]:
                best_prog = (rank, url, tag)
        elif protocol in ("hls", "encrypted-hls") or "/hls" in url:
            if is_aac and "256" in preset:
                rank, tag = 100, "aac_256"
            elif is_mp3 and "320" in preset:
                rank, tag = 95, "mp3_320"
            elif is_aac and "160" in preset:
                rank, tag = 85, "aac_160"
            elif is_mp3:
                rank, tag = 65, "mp3_hls"
            elif is_aac:
                rank, tag = 60, "aac_hls"
            elif is_opus:
                rank, tag = 30, "opus_hls"
            else:
                rank, tag = 40, "hls"
            if best_hls is None or rank > best_hls[0]:
                best_hls = (rank, url, tag)

    prog_url = best_prog[1] if best_prog else None
    hls_url = best_hls[1] if best_hls else None

    if policy == "SNIP" and not prog_url and not hls_url:
        return True, None, None, None

    if transcodings and not prog_url and not hls_url:
        return True, None, None, None

    dur_ms = int(raw_track.get("duration") or 0)
    full_ms = int(raw_track.get("full_duration") or 0)
    if full_ms > 45_000 and 0 < dur_ms <= 31_000 and not prog_url and not hls_url:
        return True, None, None, None

    # Determine overall best codec tag comparing progressive vs HLS quality rank
    best_codec: str | None = None
    if best_hls and best_prog:
        best_codec = best_hls[2] if best_hls[0] > best_prog[0] else best_prog[2]
    elif best_hls:
        best_codec = best_hls[2]
    elif best_prog:
        best_codec = best_prog[2]

    return False, prog_url, hls_url, best_codec


def classify_transcodings(raw_track: dict[str, Any]) -> tuple[bool, str | None, bool]:
    """Analyze SoundCloud API v2 track playability BEFORE downloading.

    Returns:
        (is_drm_or_snipped, progressive_mp3_locator_url, has_full_hls)
    """
    is_drm, prog_url, hls_url, _codec = select_best_transcodings(raw_track)
    return is_drm, prog_url, bool(hls_url)


def normalize_api_track(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Convert raw SoundCloud API v2 track JSON into normalized entry dict."""
    if not isinstance(raw, dict):
        return None
    if raw.get("kind") not in (None, "track"):
        return None

    raw_id = str(raw.get("id") or "").strip()
    url = str(raw.get("permalink_url") or "").strip()
    title = str(raw.get("title") or "").strip()
    if not raw_id or not url or not title:
        return None

    user = raw.get("user") or {}
    pub = raw.get("publisher_metadata") or {}
    uploader = str(user.get("username") or "").strip()
    pub_artist = str(pub.get("artist") or "").strip()
    artist_id = str(user.get("id") or "").strip() or None

    dur_ms = int(raw.get("duration") or 0)
    duration_sec = max(0, int(round(dur_ms / 1000.0)))

    artwork = raw.get("artwork_url") or user.get("avatar_url")
    thumb = upgrade_artwork_url(str(artwork), "t300x300") if artwork else None

    is_drm, progressive_url, hls_url, stream_codec = select_best_transcodings(raw)

    return {
        "id": raw_id,
        "webpage_url": url,
        "title": title,
        "uploader": uploader,
        "artist": pub_artist or uploader,
        "artist_id": artist_id,
        "duration": duration_sec,
        "view_count": int(raw.get("playback_count") or 0),
        "like_count": int(raw.get("likes_count") or raw.get("favoritings_count") or 0),
        "thumbnail": thumb,
        "genre": str(raw.get("genre") or "").strip() or None,
        "album": str(pub.get("album_title") or "").strip() or None,
        "stream_url": progressive_url,
        "hls_url": hls_url,
        "stream_codec": stream_codec,
        "is_drm": is_drm,
    }


class SoundCloudApiError(Exception):
    """Raised when SoundCloud API v2 fails."""


class SoundCloudApiClient:
    """Async SoundCloud API v2 client using shared aiohttp pool and auto client_id discovery."""

    def __init__(
        self,
        http_client: HttpClient,
        storage: Storage | None = None,
        proxy_url: str | None = None,
    ) -> None:
        self.http_client = http_client
        self.storage = storage
        self.proxy_url = proxy_url
        self._client_id: str | None = None
        self._id_lock = asyncio.Lock()
        self._stream_url_cache: TTLCache[str, str] = TTLCache(
            max_entries=128, ttl_sec=90.0
        )
        self._stream_url_sf: SingleFlight[str, str | None] = SingleFlight()

    @property
    def has_client_id(self) -> bool:
        return bool(self._client_id)

    async def _discover_client_id(self) -> str:
        """Fetch SoundCloud home page and scan JS bundles in reverse for client_id."""
        session = self.http_client.get_session()
        timeout = aiohttp.ClientTimeout(total=12)
        async with session.get(
            _SOUNDCLOUD_HOME, timeout=timeout, proxy=self.proxy_url
        ) as resp:
            if resp.status != 200:
                raise SoundCloudApiError(f"SoundCloud homepage returned HTTP {resp.status}")
            html_body = await resp.text(errors="ignore")

        scripts = _SCRIPT_SRC_RE.findall(html_body)
        if not scripts:
            # Broader script fallback
            scripts = re.findall(r'<script[^>]+src="(https?://[^"]+\.js[^"]*)"', html_body)

        async def _probe_script(src: str) -> str | None:
            try:
                async with session.get(
                    src, timeout=aiohttp.ClientTimeout(total=10), proxy=self.proxy_url
                ) as sresp:
                    if sresp.status != 200:
                        return None
                    body = await sresp.text(errors="ignore")
                    match = _CLIENT_ID_RE.search(body)
                    return match.group(1) if match else None
            except Exception:  # noqa: BLE001
                return None

        # SoundCloud's app bundle with client_id is almost always among the last few scripts;
        # race batches of 6 and cancel remaining requests as soon as one finds a valid client_id.
        rev_scripts = list(reversed(scripts))
        for i in range(0, min(len(rev_scripts), 12), 6):
            batch = rev_scripts[i : i + 6]
            tasks = [asyncio.create_task(_probe_script(u)) for u in batch]
            try:
                for fut in asyncio.as_completed(tasks):
                    found = await fut
                    if found:
                        LOGGER.info("Discovered fresh SoundCloud API v2 client_id")
                        return found
            finally:
                for t in tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

        raise SoundCloudApiError("Unable to extract SoundCloud client_id from JS assets")

    async def get_client_id(self, force_refresh: bool = False) -> str:
        if self._client_id and not force_refresh:
            return self._client_id

        async with self._id_lock:
            if self._client_id and not force_refresh:
                return self._client_id

            if not force_refresh and self.storage is not None:
                try:
                    cached = await self.storage.get_kv("sc_client_id")
                    if cached and len(cached) == 32:
                        self._client_id = cached
                        return cached
                except Exception:  # noqa: BLE001
                    pass

            fresh = await self._discover_client_id()
            self._client_id = fresh
            if self.storage is not None:
                try:
                    await self.storage.set_kv("sc_client_id", fresh)
                except Exception:  # noqa: BLE001
                    pass
            return fresh

    async def _api_get(
        self,
        path_or_url: str,
        params: dict[str, Any] | None = None,
        timeout_sec: float = 10.0,
    ) -> dict[str, Any]:
        url = (
            path_or_url
            if path_or_url.startswith("http")
            else f"{_API_V2_BASE}{path_or_url}"
        )
        session = self.http_client.get_session()

        for attempt in range(3):
            client_id = await self.get_client_id(force_refresh=(attempt == 1))
            req_params = dict(params or {})
            req_params["client_id"] = client_id
            timeout = aiohttp.ClientTimeout(total=timeout_sec)

            try:
                async with session.get(
                    url,
                    params=req_params,
                    headers=_SC_HEADERS,
                    timeout=timeout,
                    proxy=self.proxy_url,
                ) as resp:
                    if resp.status in (401, 403) and attempt == 0:
                        LOGGER.info(
                            "SoundCloud client_id rejected (HTTP %s); rotating...",
                            resp.status,
                        )
                        self._client_id = None
                        continue
                    if resp.status in (429, 500, 502, 503, 504) and attempt < 2:
                        await asyncio.sleep(0.35 * (attempt + 1))
                        continue
                    if resp.status != 200:
                        raise SoundCloudApiError(
                            f"SoundCloud API v2 returned HTTP {resp.status} for {path_or_url}"
                        )
                    return await resp.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                if attempt < 2:
                    await asyncio.sleep(0.35 * (attempt + 1))
                    continue
                raise SoundCloudApiError(f"SoundCloud API v2 network error: {exc}") from exc

        raise SoundCloudApiError("SoundCloud API v2 auth failed after refresh")

    async def search_tracks(self, query: str, limit: int = 45) -> list[dict[str, Any]]:
        data = await self._api_get(
            "/search/tracks",
            params={"q": query, "limit": max(10, min(limit, 50)), "offset": 0},
        )
        raw_items = data.get("collection") or []
        entries: list[dict[str, Any]] = []
        for item in raw_items:
            norm = normalize_api_track(item)
            if norm is not None:
                entries.append(norm)
        return entries

    async def get_related_tracks(
        self, track_id: str, limit: int = 24
    ) -> list[dict[str, Any]]:
        data = await self._api_get(
            f"/tracks/{track_id}/related",
            params={"limit": max(10, min(limit, 40)), "offset": 0},
        )
        raw_items = data.get("collection") or []
        return [
            norm
            for item in raw_items
            if (norm := normalize_api_track(item)) is not None and not norm.get("is_drm")
        ]

    async def get_user_tracks(
        self, user_id: str, limit: int = 24
    ) -> list[dict[str, Any]]:
        data = await self._api_get(
            f"/users/{user_id}/tracks",
            params={"limit": max(10, min(limit, 40))},
        )
        raw_items = data.get("collection") or []
        return [
            norm
            for item in raw_items
            if (norm := normalize_api_track(item)) is not None and not norm.get("is_drm")
        ]

    async def _hydrate_playlist_tracks(
        self, raw_tracks: list[Any], limit: int = 30
    ) -> list[dict[str, Any]]:
        """Hydrate SoundCloud playlist track entries (full objects + stub IDs) preserving order."""
        full_by_id: dict[str, dict[str, Any]] = {}
        stub_ids: list[int] = []
        order: list[str] = []

        for item in raw_tracks[: max(limit * 2, 40)]:
            if not isinstance(item, dict):
                continue
            tid = str(item.get("id") or "").strip()
            if not tid:
                continue
            order.append(tid)
            if item.get("title") and item.get("permalink_url"):
                norm = normalize_api_track(item)
                if norm is not None:
                    full_by_id[tid] = norm
            elif tid.isdigit():
                stub_ids.append(int(tid))

        if stub_ids:
            fetched = await self._fetch_tracks_by_ids(stub_ids[:50])
            for e in fetched:
                full_by_id[e["id"]] = e

        entries: list[dict[str, Any]] = []
        seen: set[str] = set()
        for tid in order:
            if tid in seen:
                continue
            e = full_by_id.get(tid)
            if e is not None and not e.get("is_drm"):
                seen.add(tid)
                entries.append(e)
                if len(entries) >= limit:
                    break
        return entries

    async def get_charts(
        self,
        kind: str = "top",
        genre: str = "soundcloud:genres:all-music",
        limit: int = 24,
    ) -> list[dict[str, Any]]:
        """Fetch live SoundCloud charts from API v2 mixed-selections (trending & curated)."""
        genre_lower = genre.lower()
        if "hiphop" in genre_lower:
            target_tokens = ("hip-hop", "hip hop", "trap", "rap")
        elif "pop" in genre_lower:
            target_tokens = ("pop",)
        elif "electronic" in genre_lower:
            target_tokens = ("electronic", "house", "techno", "edm", "dubstep")
        elif "rock" in genre_lower:
            target_tokens = ("rock", "indie", "metal")
        else:
            target_tokens = ("all-genres", "all genres")

        data = await self._api_get("/mixed-selections", params={"limit": 10})
        selections = data.get("collection") or []

        # Trending uses 'trending-by-genre-playlists' (48-50 tracks inline);
        # Top prefers 'buzzing' / 'curated' playlists first, falling back to trending-by-genre.
        preferred_urns = (
            ("buzzing", "curated", "trending-by-genre")
            if kind == "top"
            else ("trending-by-genre", "buzzing", "curated")
        )

        ordered_sels = sorted(
            (s for s in selections if isinstance(s, dict)),
            key=lambda s: next(
                (i for i, p in enumerate(preferred_urns) if p in str(s.get("urn") or "").lower()),
                99,
            ),
        )

        chosen_item: dict[str, Any] | None = None
        for sel in ordered_sels:
            items = ((sel.get("items") or {}).get("collection") or [])
            for item in items:
                if not isinstance(item, dict):
                    continue
                haystack = f"{item.get('urn') or ''} {item.get('title') or ''}".lower()
                if any(tok in haystack for tok in target_tokens):
                    chosen_item = item
                    break
            if chosen_item is not None:
                break

        # Fallback: first playlist in trending-by-genre
        if chosen_item is None:
            for sel in ordered_sels:
                items = ((sel.get("items") or {}).get("collection") or [])
                if items and isinstance(items[0], dict):
                    chosen_item = items[0]
                    break

        if chosen_item is None:
            return []

        raw_tracks = chosen_item.get("tracks") or []
        if not raw_tracks and chosen_item.get("id"):
            pl_id = str(chosen_item["id"])
            if pl_id.isdigit():
                pl_data = await self._api_get(f"/playlists/{pl_id}")
                raw_tracks = pl_data.get("tracks") or []

        return await self._hydrate_playlist_tracks(raw_tracks, limit=limit)

    async def resolve_stream_url(self, transcoding_url: str) -> str | None:
        """Resolve a SoundCloud transcoding locator URL into a signed CDN download URL (TTL cached)."""
        if not transcoding_url:
            return None
        hit, cached = self._stream_url_cache.get(transcoding_url)
        if hit and cached:
            return cached

        async def _resolve() -> str | None:
            try:
                data = await self._api_get(transcoding_url, timeout_sec=8.0)
                signed = str(data.get("url") or "").strip()
                if signed:
                    self._stream_url_cache.set(transcoding_url, signed)
                    return signed
            except Exception as exc:  # noqa: BLE001
                LOGGER.debug("Failed to resolve transcoding URL: %s", exc)
            return None

        return await self._stream_url_sf.do(transcoding_url, _resolve)

    async def _follow_short_redirect(self, url: str) -> str:
        lower = url.lower()
        if "on.soundcloud.com" not in lower and "soundcloud.app.goo.gl" not in lower:
            return url
        try:
            session = self.http_client.get_session()
            async with session.get(
                url,
                allow_redirects=True,
                timeout=aiohttp.ClientTimeout(total=8),
                proxy=self.proxy_url,
            ) as resp:
                return str(resp.url)
        except Exception:  # noqa: BLE001
            return url

    async def _fetch_tracks_by_ids(self, track_ids: list[int | str]) -> list[dict[str, Any]]:
        if not track_ids:
            return []
        entries: list[dict[str, Any]] = []
        for i in range(0, len(track_ids), 50):
            chunk = ",".join(str(tid) for tid in track_ids[i : i + 50])
            data = await self._api_get("/tracks", params={"ids": chunk})
            items = data if isinstance(data, list) else []
            for raw in items:
                norm = normalize_api_track(raw)
                if norm is not None:
                    entries.append(norm)
        return entries

    async def resolve_url(self, url: str) -> tuple[str, list[dict[str, Any]], str]:
        """Resolve a SoundCloud URL (track, playlist/set, or user profile).

        Returns:
            (kind, normalized_track_entries, label)
        """
        final_url = await self._follow_short_redirect(url.strip())
        data = await self._api_get("/resolve", params={"url": final_url}, timeout_sec=12.0)
        kind = str(data.get("kind") or "").lower()

        if kind == "track":
            norm = normalize_api_track(data)
            return "track", ([norm] if norm else []), str(data.get("title") or "Трек")

        if kind == "playlist":
            title = str(data.get("title") or "Плейлист").strip()
            raw_tracks = data.get("tracks") or []
            full_entries: list[dict[str, Any]] = []
            stub_ids: list[int] = []
            for item in raw_tracks:
                if not isinstance(item, dict):
                    continue
                if item.get("title") and item.get("permalink_url"):
                    norm = normalize_api_track(item)
                    if norm is not None:
                        full_entries.append(norm)
                elif item.get("id"):
                    stub_ids.append(int(item["id"]))

            if stub_ids:
                # Fetch missing stub track metadata in batches (cap at 50 for fast response)
                fetched = await self._fetch_tracks_by_ids(stub_ids[:50])
                by_id = {e["id"]: e for e in fetched}
                # Preserve playlist order where possible
                ordered: list[dict[str, Any]] = []
                full_by_id = {e["id"]: e for e in full_entries}
                for item in raw_tracks:
                    tid = str(item.get("id") or "")
                    if tid in full_by_id:
                        ordered.append(full_by_id[tid])
                    elif tid in by_id:
                        ordered.append(by_id[tid])
                full_entries = ordered

            playable = [e for e in full_entries if not e.get("is_drm")]
            return "playlist", (playable or full_entries), title

        if kind == "user":
            uid = str(data.get("id") or "")
            username = str(data.get("username") or "Исполнитель").strip()
            if uid:
                entries = await self.get_user_tracks(uid, limit=24)
                return "user", entries, username

        return "unknown", [], ""
