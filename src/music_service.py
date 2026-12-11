"""Coordinator for SoundCloud API v2 search, caching, discovery, radio, charts, and links."""

from __future__ import annotations

import asyncio
import logging
import random
from typing import Any

from src.cache import SingleFlight, TTLCache
from src.http_client import HttpClient
from src.link_resolver import LinkResolver, detect_music_platform
from src.models import (
    CHART_GENRE_MAP,
    SEARCH_FILTER_KEYS,
    SearchResult,
    Track,
)
from src.providers.sc_api import SoundCloudApiClient
from src.providers.soundcloud import (
    SoundCloudProvider,
    entry_to_track,
    rank_soundcloud_entries,
)
from src.query_intel import extract_first_url, fallback_layout_fix, suggest_layout_fix
from src.storage import Storage

LOGGER = logging.getLogger(__name__)


class MusicService:
    def __init__(
        self,
        storage: Storage,
        proxy_url: str | None = None,
        http_client: HttpClient | None = None,
    ) -> None:
        self.storage = storage
        self.http_client = http_client or HttpClient()
        self.sc_api = SoundCloudApiClient(
            http_client=self.http_client,
            storage=storage,
            proxy_url=proxy_url,
        )
        self.soundcloud = SoundCloudProvider(
            proxy_url=proxy_url,
            api_client=self.sc_api,
        )
        self.link_resolver = LinkResolver(
            http_client=self.http_client,
            sc_api=self.sc_api,
            proxy_url=proxy_url,
        )
        self._search_cache: TTLCache[tuple[str, str, int], list[Track]] = TTLCache(
            max_entries=256, ttl_sec=600.0
        )
        self._search_sf: SingleFlight[tuple[str, str, int], list[Track]] = SingleFlight()
        self._charts_cache: TTLCache[tuple[str, str], list[Track]] = TTLCache(
            max_entries=32, ttl_sec=900.0
        )

    @property
    def search_cache_size(self) -> int:
        return len(self._search_cache)

    def get_cached_search_if_ready(
        self, query: str, limit: int = 24, filter_mode: str = "originals"
    ) -> SearchResult | None:
        """Return an instant RAM-cached SearchResult when available (zero-flicker UX)."""
        clean_query = " ".join((query or "").strip().split())
        if not clean_query or extract_first_url(clean_query):
            return None
        mode = filter_mode if filter_mode in SEARCH_FILTER_KEYS else "originals"
        hit, cached = self._search_cache.get((clean_query.lower(), mode, limit))
        if hit and cached:
            return SearchResult(
                tracks=list(cached),
                provider="soundcloud",
                effective_query=clean_query,
                filter_mode=mode,
            )
        return None

    async def _cached_sc_search(
        self, query: str, limit: int, filter_mode: str = "originals"
    ) -> list[Track]:
        mode = filter_mode if filter_mode in SEARCH_FILTER_KEYS else "originals"
        cache_key = (query.lower(), mode, limit)
        hit, cached = self._search_cache.get(cache_key)
        if hit and cached is not None:
            return list(cached)

        async def _run() -> list[Track]:
            tracks = await self.soundcloud.search(
                query, limit=limit, filter_mode=mode
            )
            if tracks:
                self._search_cache.set(cache_key, tracks)
                await self.storage.save_tracks(tracks)
            return tracks

        return list(await self._search_sf.do(cache_key, _run))

    async def search(
        self,
        query: str,
        limit: int = 24,
        provider: str = "soundcloud",
        filter_mode: str = "originals",
    ) -> tuple[list[Track], str]:
        """Backward-compatible search returning (tracks, provider)."""
        _ = provider
        clean_query = " ".join(query.strip().split())
        if not clean_query:
            return [], "soundcloud"

        tracks = await self._cached_sc_search(
            clean_query, limit=limit, filter_mode=filter_mode
        )
        return tracks, "soundcloud"

    async def search_rich(
        self,
        query: str,
        limit: int = 24,
        filter_mode: str = "originals",
    ) -> SearchResult:
        """Intelligent search supporting URLs, RU<->EN layout auto-fix, and filters."""
        clean_query = " ".join(query.strip().split())
        if not clean_query:
            return SearchResult(tracks=[], effective_query="", filter_mode=filter_mode)

        # 1. URL handling (SoundCloud / Spotify / YouTube / Apple Music / Yandex Music)
        url = extract_first_url(clean_query)
        if url and detect_music_platform(url):
            resolved = await self.resolve_link(url, limit=limit)
            if resolved is not None:
                return resolved

        # 2. Proactive RU <-> EN wrong-keyboard-layout fix
        corrected_from: str | None = None
        effective_query = clean_query
        proactive_fix = suggest_layout_fix(clean_query)
        if proactive_fix and proactive_fix.lower() != clean_query.lower():
            fixed_tracks = await self._cached_sc_search(
                proactive_fix, limit=limit, filter_mode=filter_mode
            )
            if fixed_tracks:
                return SearchResult(
                    tracks=fixed_tracks,
                    provider="soundcloud",
                    effective_query=proactive_fix,
                    corrected_from=clean_query,
                    filter_mode=filter_mode,
                )

        # 3. Primary search
        tracks = await self._cached_sc_search(
            effective_query, limit=limit, filter_mode=filter_mode
        )

        # 4. Fallback layout conversion if primary search returned nothing
        if not tracks:
            fallback_fix = fallback_layout_fix(clean_query)
            if fallback_fix and fallback_fix.lower() != clean_query.lower():
                fixed_tracks = await self._cached_sc_search(
                    fallback_fix, limit=limit, filter_mode=filter_mode
                )
                if fixed_tracks:
                    tracks = fixed_tracks
                    effective_query = fallback_fix
                    corrected_from = clean_query

        return SearchResult(
            tracks=tracks,
            provider="soundcloud",
            effective_query=effective_query,
            corrected_from=corrected_from,
            filter_mode=filter_mode,
        )

    async def resolve_link(self, url: str, limit: int = 30) -> SearchResult | None:
        resolved = await self.link_resolver.resolve(url)
        if resolved is None:
            return None

        if resolved.platform == "soundcloud" and resolved.sc_entries:
            tracks: list[Track] = []
            for entry in resolved.sc_entries[: max(limit, 30)]:
                tr = entry_to_track(entry, query="", provider_name="soundcloud")
                if tr is not None:
                    tracks.append(tr)
            if tracks:
                await self.storage.save_tracks(tracks)
            is_collection = resolved.kind in {"playlist", "user"} and len(tracks) > 1
            return SearchResult(
                tracks=tracks,
                provider="soundcloud",
                effective_query=resolved.label,
                source_label=f"🔗 {resolved.label}",
                allow_batch=is_collection,
            )

        if resolved.search_query:
            tracks = await self._cached_sc_search(
                resolved.search_query, limit=min(limit, 18), filter_mode="originals"
            )
            return SearchResult(
                tracks=tracks,
                provider="soundcloud",
                effective_query=resolved.search_query,
                source_label=f"🔗 {resolved.label}",
                allow_batch=False,
            )

        return None

    async def get_similar_tracks(
        self, track: Track, limit: int = 24
    ) -> list[Track]:
        """Track Radio: fetch SoundCloud related tracks with smart fallback."""
        tracks: list[Track] = []
        if track.raw_id.isdigit():
            try:
                entries = await self.sc_api.get_related_tracks(track.raw_id, limit=limit)
                tracks = [
                    tr
                    for e in entries
                    if (tr := entry_to_track(e, query="", provider_name="soundcloud")) is not None
                    and tr.raw_id != track.raw_id
                ]
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Related tracks API failed for %s: %s", track.raw_id, exc)

        if not tracks and track.artist:
            fallback = await self._cached_sc_search(track.artist, limit=limit)
            tracks = [t for t in fallback if t.key != track.key]

        if tracks:
            await self.storage.save_tracks(tracks)
        return tracks[:limit]

    async def get_artist_tracks(
        self, track: Track, limit: int = 24
    ) -> list[Track]:
        """Browse an artist's tracks using SoundCloud user ID or clean artist search."""
        tracks: list[Track] = []
        if track.artist_id and track.artist_id.isdigit():
            try:
                entries = await self.sc_api.get_user_tracks(track.artist_id, limit=limit)
                tracks = [
                    tr
                    for e in entries
                    if (tr := entry_to_track(e, query=track.artist, provider_name="soundcloud")) is not None
                ]
                tracks.sort(key=lambda t: t.play_count, reverse=True)
            except Exception as exc:  # noqa: BLE001
                LOGGER.debug("Artist tracks API failed for %s: %s", track.artist_id, exc)

        if len(tracks) < 3 and track.artist:
            searched = await self._cached_sc_search(track.artist, limit=limit)
            seen = {t.key for t in tracks}
            for t in searched:
                if t.key not in seen:
                    seen.add(t.key)
                    tracks.append(t)

        if tracks:
            await self.storage.save_tracks(tracks)
        return tracks[:limit]

    async def get_charts(
        self, kind: str = "top", genre_slug: str = "all", limit: int = 24
    ) -> list[Track]:
        """Fetch live SoundCloud charts by kind ('top'|'trending') and genre."""
        if kind == "bot":
            return await self.storage.get_top_bot_tracks(limit=limit)

        cache_key = (kind, genre_slug)
        hit, cached = self._charts_cache.get(cache_key)
        if hit and cached:
            return list(cached)

        _label, urn = CHART_GENRE_MAP.get(
            genre_slug, ("🌍 Все", "soundcloud:genres:all-music")
        )
        tracks: list[Track] = []
        try:
            entries = await self.sc_api.get_charts(kind=kind, genre=urn, limit=limit)
            tracks = [
                tr
                for e in entries
                if (tr := entry_to_track(e, query="", provider_name="soundcloud")) is not None
            ]
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("SoundCloud charts failed (%s/%s): %s", kind, genre_slug, exc)

        # Fallback if SoundCloud charts endpoint returns empty
        if not tracks:
            fallback_query = {
                "hiphop": "hip hop hits",
                "pop": "pop hits",
                "elec": "electronic dance hits",
                "rock": "rock hits",
            }.get(genre_slug, "top hits 2026")
            tracks = await self._cached_sc_search(fallback_query, limit=limit)

        if tracks:
            self._charts_cache.set(cache_key, tracks)
            await self.storage.save_tracks(tracks)
        return tracks[:limit]

    async def build_my_wave(self, user_id: int, limit: int = 24) -> list[Track]:
        """Build a personalized 'My Wave' recommendation mix from favorites & history."""
        favs, hist = await asyncio.gather(
            self.storage.get_favorites(user_id, limit=20),
            self.storage.get_user_history(user_id, limit=15),
        )
        pool: list[Track] = []
        seen_seed: set[str] = set()
        for t in [*favs, *hist]:
            if t.key not in seen_seed:
                seen_seed.add(t.key)
                pool.append(t)

        if not pool:
            return await self.get_charts(kind="trending", genre_slug="all", limit=limit)

        # Pick up to 3 diverse seeds (favoring numeric SoundCloud track IDs)
        numeric_seeds = [t for t in pool if t.raw_id.isdigit()]
        chosen_pool = numeric_seeds or pool
        seeds = random.sample(chosen_pool, k=min(3, len(chosen_pool)))

        batches = await asyncio.gather(
            *(self.get_similar_tracks(seed, limit=12) for seed in seeds),
            return_exceptions=True,
        )
        known_keys = {t.key for t in pool}
        wave: list[Track] = []
        seen_out: set[str] = set()
        for batch in batches:
            if not isinstance(batch, list):
                continue
            for tr in batch:
                if tr.key not in known_keys and tr.key not in seen_out:
                    seen_out.add(tr.key)
                    wave.append(tr)

        random.shuffle(wave)
        if len(wave) < 6:
            extra = await self.get_charts(kind="trending", genre_slug="all", limit=18)
            for tr in extra:
                if tr.key not in seen_out:
                    seen_out.add(tr.key)
                    wave.append(tr)

        if wave:
            await self.storage.save_tracks(wave[:limit])
        return wave[:limit]

    async def find_non_drm_alternative(
        self, track: Track
    ) -> Track | None:
        """Auto-DRM fallback: search SoundCloud for a playable twin of the same song."""
        query = f"{track.artist} {track.title}".strip()
        try:
            entries = await self.sc_api.search_tracks(query, limit=30)
        except Exception:  # noqa: BLE001
            return None

        playable = [
            e
            for e in entries
            if not e.get("is_drm") and str(e.get("id") or "") != track.raw_id
        ]
        if not playable:
            return None

        ranked = rank_soundcloud_entries(query, playable, limit=6)
        for cand in ranked:
            if cand.key == track.key or cand.is_drm:
                continue
            # Prefer similar duration (+/- 20s) to avoid wrong remix/clip
            if track.duration > 30 and cand.duration > 30:
                if abs(cand.duration - track.duration) <= 20:
                    return cand
            elif cand.duration > 40:
                return cand
        return ranked[0] if ranked else None
