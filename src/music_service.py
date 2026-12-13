"""Coordinator for search, caching, discovery, moods, My Wave 2.0, charts, links & tracklists."""

from __future__ import annotations

import asyncio
import logging
import random
from typing import Any

from src.cache import SingleFlight, TTLCache
from src.curated_charts import CuratedChartsService, filter_quality_sc_tracks
from src.http_client import HttpClient
from src.link_resolver import LinkResolver, detect_music_platform
from src.models import (
    CHART_GENRE_MAP,
    MOOD_MIX_MAP,
    SEARCH_FILTER_KEYS,
    WAVE_MODE_KEYS,
    SearchResult,
    Track,
)
from src.providers.sc_api import SoundCloudApiClient
from src.providers.soundcloud import (
    SoundCloudProvider,
    entry_to_track,
    rank_soundcloud_entries,
)
from src.query_intel import (
    extract_first_url,
    fallback_layout_fix,
    suggest_alias_or_translit,
    suggest_layout_fix,
)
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
        self.curated_charts = CuratedChartsService(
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
        self._mood_cache: TTLCache[str, list[Track]] = TTLCache(
            max_entries=16, ttl_sec=900.0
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
        """Intelligent search supporting URLs, RU<->EN layout fix, aliases, spell-check & filters."""
        clean_query = " ".join(query.strip().split())
        if not clean_query:
            return SearchResult(tracks=[], effective_query="", filter_mode=filter_mode)

        # 1. URL handling (SoundCloud / Spotify / Deezer / YouTube / Apple / Yandex / Shazam / TikTok)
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

        # 5. Fallback phonetic artist alias / transliteration (e.g. 'билли айлиш bad guy')
        if not tracks:
            alias_fix = suggest_alias_or_translit(clean_query)
            if alias_fix and alias_fix.lower() != clean_query.lower():
                alias_tracks = await self._cached_sc_search(
                    alias_fix, limit=limit, filter_mode=filter_mode
                )
                if alias_tracks:
                    tracks = alias_tracks
                    effective_query = alias_fix
                    corrected_from = clean_query

        # 6. Smart catalog spell-correction fallback (e.g. typos like 'blinding lites')
        if not tracks:
            try:
                canonical = await self.link_resolver.resolve_canonical_query(clean_query)
            except Exception:  # noqa: BLE001
                canonical = None
            if canonical and canonical.lower() != clean_query.lower():
                spell_tracks = await self._cached_sc_search(
                    canonical, limit=limit, filter_mode=filter_mode
                )
                if spell_tracks:
                    tracks = spell_tracks
                    effective_query = canonical
                    corrected_from = clean_query

        return SearchResult(
            tracks=tracks,
            provider="soundcloud",
            effective_query=effective_query,
            corrected_from=corrected_from,
            filter_mode=filter_mode,
        )

    async def _resolve_queries_batch(
        self, queries: list[str], max_tracks: int = 20
    ) -> list[Track]:
        """Resolve multiple song queries concurrently into top-1 playable tracks preserving order."""
        sem = asyncio.Semaphore(4)

        async def _find_one(q: str) -> Track | None:
            async with sem:
                try:
                    found = await self._cached_sc_search(
                        q, limit=5, filter_mode="originals"
                    )
                    if found:
                        return found[0]
                    alias_q = suggest_alias_or_translit(q)
                    if alias_q:
                        found = await self._cached_sc_search(
                            alias_q, limit=5, filter_mode="originals"
                        )
                        if found:
                            return found[0]
                except Exception as exc:  # noqa: BLE001
                    LOGGER.debug("Batch query lookup failed for %r: %s", q, exc)
                return None

        results = await asyncio.gather(*(_find_one(q) for q in queries[:max_tracks]))
        tracks: list[Track] = []
        seen: set[str] = set()
        for tr in results:
            if tr is not None and tr.key not in seen:
                seen.add(tr.key)
                tracks.append(tr)
        if tracks:
            await self.storage.save_tracks(tracks)
        return tracks

    async def search_tracklist(
        self, lines: list[str], max_tracks: int = 12
    ) -> SearchResult:
        """Resolve a user-pasted multi-line tracklist into a downloadable batch session."""
        tracks = await self._resolve_queries_batch(lines, max_tracks=max_tracks)
        return SearchResult(
            tracks=tracks,
            provider="soundcloud",
            effective_query=f"Список ({len(tracks)} тр.)",
            source_label=f"📋 Список треков ({len(tracks)}/{len(lines[:max_tracks])})",
            allow_batch=len(tracks) > 1,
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

        # Multi-track external playlist / album (Spotify / Deezer)
        if resolved.track_queries:
            tracks = await self._resolve_queries_batch(
                list(resolved.track_queries), max_tracks=min(limit, 20)
            )
            return SearchResult(
                tracks=tracks,
                provider="soundcloud",
                effective_query=resolved.label,
                source_label=f"🔗 {resolved.label}",
                allow_batch=len(tracks) > 1,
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
        """Fetch curated Spotify charts verified on SoundCloud (with safe SC fallback)."""
        if kind == "bot":
            return await self.storage.get_top_bot_tracks(limit=limit)

        cache_key = (kind, genre_slug)
        hit, cached = self._charts_cache.get(cache_key)
        if hit and cached:
            return list(cached)[:limit]

        tracks: list[Track] = []
        # 1. Primary: Official Spotify editorial charts strictly verified on SoundCloud
        try:
            tracks = await self.curated_charts.get_chart_tracks(
                kind=kind, genre_slug=genre_slug, limit=limit
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Curated Spotify charts failed (%s/%s): %s", kind, genre_slug, exc)

        # 2. Fallback: SoundCloud charts filtered with strict anti-junk rules
        if not tracks:
            _label, urn = CHART_GENRE_MAP.get(
                genre_slug, ("🌍 Все", "soundcloud:genres:all-music")
            )
            try:
                entries = await self.sc_api.get_charts(kind=kind, genre=urn, limit=limit)
                raw_tracks = [
                    tr
                    for e in entries
                    if (tr := entry_to_track(e, query="", provider_name="soundcloud")) is not None
                ]
                tracks = filter_quality_sc_tracks(raw_tracks) or raw_tracks
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("SoundCloud charts failed (%s/%s): %s", kind, genre_slug, exc)

        # 3. Last-resort search fallback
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

    async def build_mood_mix(
        self, mood_slug: str, limit: int = 24, refresh: bool = False
    ) -> tuple[str, list[Track]]:
        """Build a curated, shuffled mood/activity mix ('drive', 'workout', 'chill', etc.)."""
        label, queries = MOOD_MIX_MAP.get(
            mood_slug, MOOD_MIX_MAP["drive"]
        )
        if not refresh:
            hit, cached = self._mood_cache.get(mood_slug)
            if hit and cached:
                out = list(cached)
                random.shuffle(out)
                return label, out[:limit]

        batches = await asyncio.gather(
            *(self._cached_sc_search(q, limit=12) for q in queries),
            return_exceptions=True,
        )
        tracks: list[Track] = []
        seen: set[str] = set()
        for batch in batches:
            if not isinstance(batch, list):
                continue
            for tr in batch:
                if tr.key not in seen:
                    seen.add(tr.key)
                    tracks.append(tr)

        random.shuffle(tracks)
        if tracks:
            self._mood_cache.set(mood_slug, list(tracks))
            await self.storage.save_tracks(tracks[:limit])
        return label, tracks[:limit]

    async def build_my_wave(
        self, user_id: int, limit: int = 24, mode: str = "taste"
    ) -> list[Track]:
        """Build a personalized 'My Wave 2.0' mix with vibe tuning ('taste'|'discover'|'energy'|'chill')."""
        safe_mode = mode if mode in WAVE_MODE_KEYS else "taste"
        favs, hist = await asyncio.gather(
            self.storage.get_favorites(user_id, limit=25),
            self.storage.get_user_history(user_id, limit=20),
        )
        pool: list[Track] = []
        seen_seed: set[str] = set()
        for t in [*favs, *hist]:
            if t.key not in seen_seed:
                seen_seed.add(t.key)
                pool.append(t)

        if not pool:
            if safe_mode == "energy":
                _, mix = await self.build_mood_mix("workout", limit=limit)
                return mix
            if safe_mode == "chill":
                _, mix = await self.build_mood_mix("chill", limit=limit)
                return mix
            return await self.get_charts(kind="trending", genre_slug="all", limit=limit)

        # Pick up to 3 artist-diverse seeds (prioritizing favorites and numeric IDs)
        numeric_favs = [t for t in favs if t.raw_id.isdigit()]
        numeric_all = [t for t in pool if t.raw_id.isdigit()]
        candidate_pool = (numeric_favs * 2 + numeric_all) if numeric_all else pool

        seeds: list[Track] = []
        used_artists: set[str] = set()
        shuffled_candidates = list(candidate_pool)
        random.shuffle(shuffled_candidates)
        for cand in shuffled_candidates:
            art_k = (cand.artist or "").lower()
            if cand.key in {s.key for s in seeds}:
                continue
            if art_k and art_k in used_artists and len(shuffled_candidates) > 3:
                continue
            seeds.append(cand)
            if art_k:
                used_artists.add(art_k)
            if len(seeds) >= 3:
                break
        if not seeds:
            seeds = random.sample(pool, k=min(3, len(pool)))

        coros: list[Any] = [self.get_similar_tracks(seed, limit=12) for seed in seeds]
        if safe_mode == "energy":
            coros.append(self._cached_sc_search("energetic hits phonk dance", limit=12))
        elif safe_mode == "chill":
            coros.append(self._cached_sc_search("chill lofi night ambient", limit=12))

        batches = await asyncio.gather(*coros, return_exceptions=True)
        known_keys = {t.key for t in pool}
        known_artists = {(t.artist or "").strip().lower() for t in pool if t.artist}

        wave: list[Track] = []
        seen_out: set[str] = set()
        for batch in batches:
            if not isinstance(batch, list):
                continue
            for tr in batch:
                if tr.key in known_keys or tr.key in seen_out:
                    continue
                if safe_mode == "discover" and tr.artist and tr.artist.strip().lower() in known_artists:
                    continue
                seen_out.add(tr.key)
                wave.append(tr)

        random.shuffle(wave)
        if len(wave) < 6:
            extra = await self.get_charts(kind="trending", genre_slug="all", limit=18)
            for tr in extra:
                if tr.key not in seen_out and tr.key not in known_keys:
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
