"""Curated Spotify editorial charts & strict SoundCloud original verifier (zero API keys)."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import math
import re
import time
import unicodedata
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import aiohttp

from src.cache import SingleFlight, TTLCache
from src.http_client import HttpClient
from src.models import Track
from src.providers.sc_api import SoundCloudApiClient
from src.providers.soundcloud import (
    _tokenize,
    count_unwanted_modifiers,
    entry_to_track,
    extract_clean_artist_title,
)

LOGGER = logging.getLogger(__name__)

_NEXT_DATA_RE = re.compile(
    r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>', re.I | re.S
)
_SPOTIFY_PLAYLIST_URL_RE = re.compile(
    r"(?:open\.spotify\.com/(?:intl-[a-z-]+/)?(?:embed/)?playlist/|spotify:playlist:)([A-Za-z0-9]{15,32})",
    re.I,
)
_BARE_SPOTIFY_ID_RE = re.compile(r"^[A-Za-z0-9]{15,32}$")

_TITLE_NOISE_PARENS_RE = re.compile(
    r"\s*[\(\[](?:"
    r"feat\.?|ft\.?|featuring|with|from|bonus|deluxe|radio|remaster\w*|"
    r"anniversary|version|explicit|official|audio|video|single|album|score"
    r")[^\)\]]*[\)\]]",
    re.I,
)
_TITLE_TRAIL_DASH_RE = re.compile(
    r"\s+[-—–]\s+(?:"
    r"\d+\s+year\s+anniversary|single|radio\s+edit|from\s+.*|"
    r"remaster.*|bonus.*|deluxe.*|\d{4}\s+remaster.*"
    r")$",
    re.I,
)
_STRICT_BAD_WORD_RE = re.compile(
    r"(?<![a-zа-яё0-9])("
    r"remix|rmx|slowed|reverb|sped\s*up|speed\s*up|nightcore|8d|mashup|bootleg|flip|"
    r"edit|mix|club|extended|cover|karaoke|instrumental|inst|instr|minus|acapella|"
    r"type\s*beat|beat|prod|demo|snippet|preview|teaser|rework|twist|fast|"
    r"hardstyle|phonk|house|techno|garage|synthwave|lofi|lo-fi|live|acoustic|concert|"
    r"unreleased|leak|tiktok|free\s*download|dj|canta|edition|version|parody|tribute|"
    r"chopped|screwed|bass\s*boost\w*|ремикс|замедлен\w*|реверб|ускорен\w*|кавер|минус\w*"
    r")(?![a-zа-яё0-9])",
    re.I,
)
_STRICT_BAD_SUBSTR_RE = re.compile(
    r"(?:remix|slowed|reverb|nightcore|mashup|bootleg|version|edition|"
    r"chainzmix|spedup|speedup|typebeat|8daudio|\.m4a|\.mp3|\.wav|\.flac)",
    re.I,
)
_MASHUP_X_RE = re.compile(r"\s+[x×]\s+", re.I)

_STOP_WORDS: frozenset[str] = frozenset(
    {
        "the",
        "a",
        "an",
        "of",
        "in",
        "on",
        "to",
        "for",
        "and",
        "or",
        "with",
        "feat",
        "ft",
        "by",
        "official",
        "audio",
        "hq",
        "hd",
        "explicit",
        "clean",
        "original",
        "from",
        "album",
        "score",
        "gtavi",
        "single",
        "song",
    }
)


@dataclass(frozen=True, slots=True)
class CuratedPlaylistSpec:
    """Descriptor for a curated Spotify playlist source."""

    playlist_id: str
    label: str
    badge: str = ""

    @property
    def effective_badge(self) -> str:
        return self.badge or f"🎵 Из подборки · {self.label}"


@dataclass(frozen=True, slots=True)
class CuratedSeedTrack:
    """Canonical track metadata extracted from a curated Spotify playlist."""

    artist: str
    title: str
    duration_sec: int
    playlist_id: str
    playlist_label: str
    badge: str
    spotify_uri: str = ""


# Verified official Spotify editorial playlists (public embed, zero API keys)
PLAYLIST_NEW_MUSIC_FRIDAY = CuratedPlaylistSpec(
    playlist_id="37i9dQZF1DX4JAvHpjipBk",
    label="New Music Friday",
    badge="🆕 Новинка недели · New Music Friday",
)
PLAYLIST_TODAYS_TOP_HITS = CuratedPlaylistSpec(
    playlist_id="37i9dQZF1DXcBWIGoYBM5M",
    label="Today's Top Hits",
    badge="🔥 Хит дня · Today's Top Hits",
)
PLAYLIST_RAP_CAVIAR = CuratedPlaylistSpec(
    playlist_id="37i9dQZF1DX0XUsuxWHRQd",
    label="RapCaviar",
    badge="🎤 Хип-хоп хит · RapCaviar",
)
PLAYLIST_POP_RISING = CuratedPlaylistSpec(
    playlist_id="37i9dQZF1DWUa8ZRTfalHk",
    label="Pop Rising",
    badge="💫 Свежий поп · Pop Rising",
)
PLAYLIST_HOT_HITS_USA = CuratedPlaylistSpec(
    playlist_id="37i9dQZF1DX0kbJZpiYdZl",
    label="Hot Hits USA",
    badge="🔥 Главный хит · Hot Hits USA",
)
PLAYLIST_MINT_DANCE = CuratedPlaylistSpec(
    playlist_id="37i9dQZF1DX4dyzvuaRJ0n",
    label="mint",
    badge="🎹 Электроника · mint",
)
PLAYLIST_ALL_NEW_ROCK = CuratedPlaylistSpec(
    playlist_id="37i9dQZF1DWZryfp6NSvtz",
    label="All New Rock",
    badge="🎸 Рок-новинка · All New Rock",
)
PLAYLIST_THE_NEW_ALT = CuratedPlaylistSpec(
    playlist_id="37i9dQZF1DX82GYcclJ3Ug",
    label="the new alt",
    badge="🎸 Альтернатива · the new alt",
)

DEFAULT_AUTOPOST_PLAYLISTS: tuple[CuratedPlaylistSpec, ...] = (
    PLAYLIST_NEW_MUSIC_FRIDAY,
    PLAYLIST_TODAYS_TOP_HITS,
    PLAYLIST_RAP_CAVIAR,
    PLAYLIST_POP_RISING,
)

KNOWN_PLAYLISTS_BY_ID: dict[str, CuratedPlaylistSpec] = {
    p.playlist_id: p
    for p in (
        PLAYLIST_NEW_MUSIC_FRIDAY,
        PLAYLIST_TODAYS_TOP_HITS,
        PLAYLIST_RAP_CAVIAR,
        PLAYLIST_POP_RISING,
        PLAYLIST_HOT_HITS_USA,
        PLAYLIST_MINT_DANCE,
        PLAYLIST_ALL_NEW_ROCK,
        PLAYLIST_THE_NEW_ALT,
    )
}

# Mapping of in-bot /charts (kind, genre_slug) -> ordered curated Spotify playlists
CHART_PLAYLIST_MAP: dict[tuple[str, str], tuple[CuratedPlaylistSpec, ...]] = {
    ("trending", "all"): (PLAYLIST_NEW_MUSIC_FRIDAY, PLAYLIST_TODAYS_TOP_HITS),
    ("top", "all"): (PLAYLIST_TODAYS_TOP_HITS, PLAYLIST_HOT_HITS_USA),
    ("trending", "hiphop"): (PLAYLIST_RAP_CAVIAR,),
    ("top", "hiphop"): (PLAYLIST_RAP_CAVIAR,),
    ("trending", "pop"): (PLAYLIST_POP_RISING, PLAYLIST_TODAYS_TOP_HITS),
    ("top", "pop"): (PLAYLIST_TODAYS_TOP_HITS, PLAYLIST_POP_RISING),
    ("trending", "elec"): (PLAYLIST_MINT_DANCE,),
    ("top", "elec"): (PLAYLIST_MINT_DANCE,),
    ("trending", "rock"): (PLAYLIST_ALL_NEW_ROCK, PLAYLIST_THE_NEW_ALT),
    ("top", "rock"): (PLAYLIST_THE_NEW_ALT, PLAYLIST_ALL_NEW_ROCK),
}


def extract_spotify_playlist_id(raw: str) -> str | None:
    """Extract Spotify playlist ID from a URL, URI, or bare ID."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    m = _SPOTIFY_PLAYLIST_URL_RE.search(cleaned)
    if m:
        return m.group(1)
    if _BARE_SPOTIFY_ID_RE.fullmatch(cleaned):
        return cleaned
    return None


def make_playlist_spec(playlist_id: str, label: str = "", badge: str = "") -> CuratedPlaylistSpec:
    """Create a CuratedPlaylistSpec, preserving known editorial labels/badges when omitted."""
    known = KNOWN_PLAYLISTS_BY_ID.get(playlist_id)
    if known is not None:
        return CuratedPlaylistSpec(
            playlist_id=playlist_id,
            label=label or known.label,
            badge=badge or known.badge,
        )
    clean_label = (label or "Spotify Playlist").strip()
    clean_badge = (badge or f"🎵 Из подборки · {clean_label}").strip()
    return CuratedPlaylistSpec(
        playlist_id=playlist_id,
        label=clean_label,
        badge=clean_badge,
    )


def clean_song_title_for_search(title: str) -> str:
    """Strip '(feat. ...)', '[From ...]', '- Single' noise for crisp SoundCloud search queries."""
    norm = unicodedata.normalize("NFKC", title or "")
    norm = _TITLE_NOISE_PARENS_RE.sub("", norm)
    norm = _TITLE_TRAIL_DASH_RE.sub("", norm)
    return " ".join(norm.split()).strip(" -—–")


def canonical_artist_key(artist: str) -> str:
    """Normalize primary artist name for artist cooldown deduplication."""
    norm = unicodedata.normalize("NFKC", artist or "").split(",")[0].strip().lower()
    norm = re.sub(r"[^a-zа-яё0-9]+", " ", norm).strip()
    if norm.startswith("the "):
        norm = norm[4:].strip()
    return norm


def canonical_song_fingerprint(artist: str, title: str) -> str:
    """Stable 16-char hash of canonical (artist, clean_title) for cross-ID deduplication."""
    art = re.sub(r"[^a-zа-яё0-9]+", "", canonical_artist_key(artist))
    ttl = re.sub(
        r"[^a-zа-яё0-9]+", "", clean_song_title_for_search(title).lower()
    )
    raw = f"{art}|{ttl}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def parse_spotify_embed_seeds(
    embed_html: str,
    playlist_id: str,
    *,
    fallback_label: str = "",
    badge: str = "",
    max_tracks: int = 100,
) -> tuple[str, list[CuratedSeedTrack]]:
    """Parse Spotify public embed __NEXT_DATA__ into (playlist_title, [CuratedSeedTrack, ...])."""
    match = _NEXT_DATA_RE.search(embed_html or "")
    if not match:
        return fallback_label, []
    try:
        payload = json.loads(match.group(1))
    except Exception:  # noqa: BLE001
        return fallback_label, []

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
        return fallback_label, []

    raw_name = unicodedata.normalize(
        "NFKC", str(entity.get("name") or entity.get("title") or "")
    ).strip()
    playlist_title = raw_name or fallback_label or "Spotify"
    eff_badge = badge or f"🎵 Из подборки · {playlist_title}"

    seeds: list[CuratedSeedTrack] = []
    seen_fps: set[str] = set()
    for item in entity.get("trackList") or []:
        if not isinstance(item, dict):
            continue
        title = unicodedata.normalize(
            "NFKC", str(item.get("title") or item.get("name") or "")
        ).strip()
        subtitle = unicodedata.normalize(
            "NFKC", str(item.get("subtitle") or "")
        ).strip()
        if not subtitle and isinstance(item.get("artists"), list):
            subtitle = ", ".join(
                unicodedata.normalize("NFKC", str(a.get("name") or "")).strip()
                for a in item["artists"]
                if isinstance(a, dict) and a.get("name")
            )
        primary_artist = subtitle.split(",")[0].strip() if subtitle else ""
        if not title or not primary_artist:
            continue

        dur_raw = int(item.get("duration") or 0)
        dur_sec = int(round(dur_raw / 1000.0)) if dur_raw > 1000 else max(0, dur_raw)
        fp = canonical_song_fingerprint(primary_artist, title)
        if fp in seen_fps:
            continue
        seen_fps.add(fp)
        seeds.append(
            CuratedSeedTrack(
                artist=primary_artist,
                title=title,
                duration_sec=dur_sec,
                playlist_id=playlist_id,
                playlist_label=playlist_title,
                badge=eff_badge,
                spotify_uri=str(item.get("uri") or "").strip(),
            )
        )
        if len(seeds) >= max_tracks:
            break

    return playlist_title, seeds


def is_strict_soundcloud_original(
    seed: CuratedSeedTrack,
    sc_entry: dict[str, Any],
    *,
    fresh_release: bool = False,
) -> bool:
    """Return True iff `sc_entry` is a verified playable non-DRM original matching `seed`."""
    if not isinstance(sc_entry, dict):
        return False
    if sc_entry.get("is_drm"):
        return False
    if not sc_entry.get("stream_url") and not sc_entry.get("hls_url"):
        return False

    sc_dur = int(sc_entry.get("duration") or 0)
    if not (75 <= sc_dur <= 480):
        return False
    if seed.duration_sec > 30 and abs(sc_dur - seed.duration_sec) > 8:
        return False

    sc_raw_title = unicodedata.normalize("NFKC", str(sc_entry.get("title") or "")).strip()
    sc_uploader = unicodedata.normalize("NFKC", str(sc_entry.get("uploader") or "")).strip()
    sc_artist = unicodedata.normalize("NFKC", str(sc_entry.get("artist") or "")).strip()
    if not sc_raw_title:
        return False

    ref_t_norm = unicodedata.normalize("NFKC", seed.title).strip()
    ref_a_norm = unicodedata.normalize("NFKC", seed.artist).strip()

    ref_hay = f"{ref_a_norm} {ref_t_norm}"
    sc_hay = f"{sc_raw_title} {sc_uploader}"

    # 1. Reject unwanted modifiers / glued suffixes / mashup 'x' unless official title has them
    ref_mods = {m.group(1).lower() for m in _STRICT_BAD_WORD_RE.finditer(ref_hay)}
    sc_mods = {m.group(1).lower() for m in _STRICT_BAD_WORD_RE.finditer(sc_hay)}
    if sc_mods - ref_mods:
        return False

    ref_sub = {m.group(0).lower() for m in _STRICT_BAD_SUBSTR_RE.finditer(ref_hay)}
    sc_sub = {m.group(0).lower() for m in _STRICT_BAD_SUBSTR_RE.finditer(sc_hay)}
    if sc_sub - ref_sub:
        return False

    if _MASHUP_X_RE.search(sc_raw_title) and not _MASHUP_X_RE.search(ref_t_norm):
        return False

    # 2. Artist recall >= 85%
    a_tokens = [t for t in _tokenize(ref_a_norm) if t != "the" and len(t) >= 2]
    if not a_tokens:
        a_tokens = _tokenize(ref_a_norm)
    sc_all_tokens = set(_tokenize(f"{sc_raw_title} {sc_artist} {sc_uploader}"))
    if a_tokens:
        artist_recall = sum(1 for t in a_tokens if t in sc_all_tokens) / len(a_tokens)
        if artist_recall < 0.85:
            return False

    # 3. Title recall >= 85% AND precision (<= 2 extra non-stopword tokens)
    clean_ref_t = clean_song_title_for_search(ref_t_norm)
    ref_t_tokens = [t for t in _tokenize(clean_ref_t) if len(t) >= 2] or _tokenize(clean_ref_t)
    if not ref_t_tokens:
        return False

    sc_raw_t_tokens = set(_tokenize(clean_song_title_for_search(sc_raw_title)))
    title_recall = sum(1 for t in ref_t_tokens if t in sc_raw_t_tokens) / len(ref_t_tokens)
    if title_recall < 0.85:
        return False

    _sc_ca, sc_ct = extract_clean_artist_title(sc_raw_title, sc_artist or sc_uploader)
    sc_ct_tokens = set(_tokenize(clean_song_title_for_search(sc_ct)))
    allowed_tokens = set(_tokenize(ref_t_norm)) | set(_tokenize(ref_a_norm)) | _STOP_WORDS
    extra_tokens = [t for t in sc_ct_tokens if t not in allowed_tokens and len(t) >= 2]
    if len(extra_tokens) > 2:
        return False

    # 4. Traction floor to block 0-play spam/scam uploads
    plays = int(sc_entry.get("view_count") or 0)
    likes = int(sc_entry.get("like_count") or 0)
    if plays >= 1000 or likes >= 25:
        return True

    # Allow genuine brand-new Friday drops when uploaded by the matching artist/label
    if fresh_release and (plays >= 300 or likes >= 10):
        uploader_tokens = set(_tokenize(f"{sc_artist} {sc_uploader}"))
        if a_tokens and all(t in uploader_tokens for t in a_tokens):
            return True

    return False


def _score_verified_candidate(seed: CuratedSeedTrack, sc_entry: dict[str, Any]) -> float:
    """Rank verified SoundCloud candidates for the same seed (exact duration + quality + plays)."""
    sc_dur = int(sc_entry.get("duration") or 0)
    dur_penalty = abs(sc_dur - seed.duration_sec) * 2.5 if seed.duration_sec > 30 else 0.0

    codec = str(sc_entry.get("stream_codec") or "").lower()
    codec_bonus = {
        "aac_256": 8.0,
        "mp3_320": 7.5,
        "aac_160": 6.0,
        "mp3_prog": 4.0,
    }.get(codec, 1.0)

    plays = max(0, int(sc_entry.get("view_count") or 0))
    likes = max(0, int(sc_entry.get("like_count") or 0))
    traction = 4.5 * math.log10(plays + 1) + 2.0 * math.log10(likes + 1)

    # Bonus if SoundCloud uploader/artist matches the official artist
    ref_a = canonical_artist_key(seed.artist)
    sc_a = canonical_artist_key(str(sc_entry.get("artist") or sc_entry.get("uploader") or ""))
    artist_bonus = 6.0 if (ref_a and sc_a and (ref_a in sc_a or sc_a in ref_a)) else 0.0

    return traction + codec_bonus + artist_bonus - dur_penalty


def build_canonical_track(seed: CuratedSeedTrack, sc_entry: dict[str, Any]) -> Track | None:
    """Convert verified SoundCloud entry to Track with clean studio Spotify artist/title."""
    track = entry_to_track(
        sc_entry,
        query=f"{seed.artist} {clean_song_title_for_search(seed.title)}",
        provider_name="soundcloud",
    )
    if track is None:
        return None
    return dataclasses.replace(
        track,
        artist=seed.artist,
        title=seed.title,
    )


def filter_quality_sc_tracks(tracks: list[Track], *, min_plays: int = 0) -> list[Track]:
    """Quality-gate fallback SoundCloud tracks (used only when Spotify is unavailable)."""
    out: list[Track] = []
    for tr in tracks:
        if tr.is_drm:
            continue
        if not (75 <= (tr.duration or 0) <= 480):
            continue
        if count_unwanted_modifiers("", tr.title, tr.artist) > 0:
            continue
        hay = unicodedata.normalize("NFKC", f"{tr.artist} {tr.title}")
        if _STRICT_BAD_WORD_RE.search(hay) or _STRICT_BAD_SUBSTR_RE.search(hay):
            continue
        if min_plays > 0 and tr.play_count < min_plays:
            continue
        out.append(tr)
    out.sort(key=lambda t: (t.play_count, t.like_count), reverse=True)
    return out


@dataclass(slots=True)
class _PlaylistScanState:
    """Incremental scan state for one Spotify playlist (avoids scanning all 100 tracks upfront)."""

    playlist_title: str
    seeds: list[CuratedSeedTrack]
    verified: list[Track]
    scanned_index: int
    created_at: float


class CuratedChartsService:
    """Fetches official Spotify editorial playlists (zero API keys) & verifies originals on SoundCloud."""

    def __init__(
        self,
        http_client: HttpClient,
        sc_api: SoundCloudApiClient,
        proxy_url: str | None = None,
        seed_ttl_sec: float = 6 * 3600.0,
        scan_ttl_sec: float = 3 * 3600.0,
    ) -> None:
        self.http_client = http_client
        self.sc_api = sc_api
        self.proxy_url = proxy_url
        self._seed_ttl_sec = seed_ttl_sec
        self._scan_ttl_sec = scan_ttl_sec
        self._seed_cache: TTLCache[str, tuple[str, list[CuratedSeedTrack]]] = TTLCache(
            max_entries=32, ttl_sec=seed_ttl_sec
        )
        self._seed_sf: SingleFlight[str, tuple[str, list[CuratedSeedTrack]]] = SingleFlight()
        self._scan_states: dict[str, _PlaylistScanState] = {}
        self._scan_locks: dict[str, asyncio.Lock] = {}
        self._chart_cache: TTLCache[tuple[str, str], list[Track]] = TTLCache(
            max_entries=24, ttl_sec=scan_ttl_sec
        )
        self._chart_sf: SingleFlight[tuple[str, str], list[Track]] = SingleFlight()

    def clear_cache(self) -> None:
        self._seed_cache.clear()
        self._scan_states.clear()
        self._chart_cache.clear()

    def _get_scan_lock(self, playlist_id: str) -> asyncio.Lock:
        lock = self._scan_locks.get(playlist_id)
        if lock is None:
            lock = asyncio.Lock()
            self._scan_locks[playlist_id] = lock
        return lock

    async def _follow_short_spotify_url(self, url: str) -> str:
        try:
            host = (urlparse(url).hostname or "").lower()
        except Exception:  # noqa: BLE001
            return url
        if host not in {"spotify.link", "spoti.fi"}:
            return url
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

    async def _fetch_embed_html(self, playlist_id: str, max_bytes: int = 524_288) -> str:
        session = self.http_client.get_session()
        url = f"https://open.spotify.com/embed/playlist/{playlist_id}"
        for attempt in range(2):
            try:
                async with session.get(
                    url,
                    allow_redirects=True,
                    timeout=aiohttp.ClientTimeout(total=12),
                    proxy=self.proxy_url,
                ) as resp:
                    if resp.status != 200:
                        if resp.status in (429, 500, 502, 503, 504) and attempt == 0:
                            await asyncio.sleep(0.5)
                            continue
                        LOGGER.warning(
                            "Spotify embed returned HTTP %s for playlist %s",
                            resp.status,
                            playlist_id,
                        )
                        return ""
                    buf = bytearray()
                    async for chunk in resp.content.iter_chunked(32_768):
                        if not chunk:
                            continue
                        buf.extend(chunk)
                        if len(buf) >= max_bytes:
                            break
                    return bytes(buf[:max_bytes]).decode("utf-8", errors="ignore")
            except Exception as exc:  # noqa: BLE001
                if attempt == 0:
                    await asyncio.sleep(0.4)
                    continue
                LOGGER.warning("Spotify embed fetch failed for %s: %s", playlist_id, exc)
        return ""

    async def fetch_playlist_seeds(
        self, spec: CuratedPlaylistSpec, *, force_refresh: bool = False
    ) -> tuple[str, list[CuratedSeedTrack]]:
        """Fetch and cache canonical track seeds from a Spotify playlist embed."""
        if not force_refresh:
            hit, cached = self._seed_cache.get(spec.playlist_id)
            if hit and cached is not None:
                return cached[0], list(cached[1])

        async def _load() -> tuple[str, list[CuratedSeedTrack]]:
            html_body = await self._fetch_embed_html(spec.playlist_id)
            if not html_body:
                return spec.label, []
            title, seeds = parse_spotify_embed_seeds(
                html_body,
                spec.playlist_id,
                fallback_label=spec.label,
                badge=spec.badge,
                max_tracks=100,
            )
            if seeds:
                self._seed_cache.set(spec.playlist_id, (title, seeds))
            return title, list(seeds)

        return await self._seed_sf.do(spec.playlist_id, _load)

    async def validate_spotify_playlist(
        self, url_or_id: str
    ) -> tuple[CuratedPlaylistSpec, int] | None:
        """Validate a user/admin-supplied Spotify playlist URL or ID live."""
        raw = (url_or_id or "").strip()
        if not raw:
            return None
        pid = extract_spotify_playlist_id(raw)
        if pid is None and ("spotify.link" in raw.lower() or "spoti.fi" in raw.lower()):
            resolved = await self._follow_short_spotify_url(raw)
            pid = extract_spotify_playlist_id(resolved)
        if not pid:
            return None

        spec = make_playlist_spec(pid)
        title, seeds = await self.fetch_playlist_seeds(spec, force_refresh=True)
        if not seeds:
            return None
        final_spec = make_playlist_spec(pid, label=title)
        return final_spec, len(seeds)

    async def _resolve_seed_strict(
        self, seed: CuratedSeedTrack, *, fresh_release: bool = False
    ) -> Track | None:
        """Search SoundCloud for a seed and return the highest-ranked verified original."""
        clean_t = clean_song_title_for_search(seed.title)
        query = f"{seed.artist} {clean_t}".strip()
        if not query:
            return None
        try:
            entries = await self.sc_api.search_tracks(query, limit=25)
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("SC lookup failed for curated seed %r: %s", query, exc)
            return None

        best_entry: dict[str, Any] | None = None
        best_score = -1e9
        for entry in entries:
            if not is_strict_soundcloud_original(
                seed, entry, fresh_release=fresh_release
            ):
                continue
            sc_score = _score_verified_candidate(seed, entry)
            if best_entry is None or sc_score > best_score:
                best_entry = entry
                best_score = sc_score

        if best_entry is None:
            return None
        return build_canonical_track(seed, best_entry)

    async def _ensure_playlist_scanned(
        self,
        spec: CuratedPlaylistSpec,
        *,
        min_verified: int,
        max_seeds_to_scan: int = 100,
        skip_keys: set[str] | None = None,
        skip_fps: set[str] | None = None,
        batch_size: int = 6,
    ) -> tuple[str, list[Track]]:
        """Incrementally resolve verified tracks from a Spotify playlist with early stopping."""
        lock = self._get_scan_lock(spec.playlist_id)
        async with lock:
            now = time.monotonic()
            state = self._scan_states.get(spec.playlist_id)
            if state is not None and (now - state.created_at) > self._scan_ttl_sec:
                state = None
                self._scan_states.pop(spec.playlist_id, None)

            if state is None:
                title, seeds = await self.fetch_playlist_seeds(spec)
                if not seeds:
                    return title, []
                state = _PlaylistScanState(
                    playlist_title=title,
                    seeds=seeds,
                    verified=[],
                    scanned_index=0,
                    created_at=now,
                )
                self._scan_states[spec.playlist_id] = state

            is_fresh = spec.playlist_id == PLAYLIST_NEW_MUSIC_FRIDAY.playlist_id
            seen_keys = {t.key for t in state.verified}
            seen_fps = {canonical_song_fingerprint(t.artist, t.title) for t in state.verified}
            excluded_keys = skip_keys or set()
            excluded_fps = skip_fps or set()

            def _usable_count() -> int:
                if not excluded_fps and not excluded_keys:
                    return len(state.verified)
                return sum(
                    1
                    for t in state.verified
                    if t.key not in excluded_keys
                    and canonical_song_fingerprint(t.artist, t.title) not in excluded_fps
                )

            cap = min(len(state.seeds), max_seeds_to_scan)
            sem = asyncio.Semaphore(4)

            async def _worker(seed: CuratedSeedTrack) -> Track | None:
                async with sem:
                    return await self._resolve_seed_strict(seed, fresh_release=is_fresh)

            while _usable_count() < min_verified and state.scanned_index < cap:
                batch_seeds: list[CuratedSeedTrack] = []
                while len(batch_seeds) < batch_size and state.scanned_index < cap:
                    seed = state.seeds[state.scanned_index]
                    state.scanned_index += 1
                    fp = canonical_song_fingerprint(seed.artist, seed.title)
                    if fp in seen_fps:
                        continue
                    batch_seeds.append(seed)

                if not batch_seeds:
                    break

                results = await asyncio.gather(*(_worker(s) for s in batch_seeds))
                for tr in results:
                    if tr is None or tr.key in seen_keys:
                        continue
                    fp = canonical_song_fingerprint(tr.artist, tr.title)
                    if fp in seen_fps:
                        continue
                    seen_keys.add(tr.key)
                    seen_fps.add(fp)
                    state.verified.append(tr)

            return state.playlist_title, list(state.verified)

    async def get_chart_tracks(
        self, kind: str = "top", genre_slug: str = "all", limit: int = 24
    ) -> list[Track]:
        """Return verified original chart tracks for in-bot /charts by kind & genre."""
        cache_key = (kind, genre_slug)
        hit, cached = self._chart_cache.get(cache_key)
        if hit and cached:
            return list(cached)[:limit]

        async def _build() -> list[Track]:
            specs = CHART_PLAYLIST_MAP.get(
                (kind, genre_slug),
                (PLAYLIST_TODAYS_TOP_HITS, PLAYLIST_NEW_MUSIC_FRIDAY),
            )
            collected: list[Track] = []
            seen_keys: set[str] = set()
            seen_fps: set[str] = set()
            for spec in specs:
                need = max(1, limit - len(collected))
                try:
                    _title, tracks = await self._ensure_playlist_scanned(
                        spec,
                        min_verified=min(need + 2, limit),
                        max_seeds_to_scan=55,
                        batch_size=6,
                    )
                except Exception as exc:  # noqa: BLE001
                    LOGGER.warning("Curated chart scan failed for %s: %s", spec.label, exc)
                    continue
                for tr in tracks:
                    fp = canonical_song_fingerprint(tr.artist, tr.title)
                    if tr.key in seen_keys or fp in seen_fps:
                        continue
                    seen_keys.add(tr.key)
                    seen_fps.add(fp)
                    collected.append(tr)
                    if len(collected) >= limit:
                        break
                if len(collected) >= limit:
                    break

            if collected:
                self._chart_cache.set(cache_key, list(collected))
            return list(collected)

        out = await self._chart_sf.do(cache_key, _build)
        return out[:limit]

    async def pick_autopost_candidate(
        self,
        playlists: list[CuratedPlaylistSpec],
        *,
        recent_keys: set[str],
        recent_fps: set[str],
        skipped_keys: set[str],
        recent_artists: list[str] | None = None,
        prefer_secondary: bool = False,
    ) -> tuple[Track, CuratedPlaylistSpec] | None:
        """Pick the next verified, unposted, unskipped original track across prioritized playlists.

        - Morning / primary slot (`prefer_secondary=False`): strictly follows playlist order
          (New Music Friday first, cascading into Today's Top Hits / RapCaviar / Pop Rising).
        - Evening slot (`prefer_secondary=True`): prioritizes secondary playlists first for
          variety, then falls back to the primary playlist if needed.
        - Avoids repeating any of the last few posted artists when another artist is available.
        """
        if not playlists:
            return None

        ordered = list(playlists)
        if prefer_secondary and len(ordered) > 1:
            ordered = [*ordered[1:], ordered[0]]

        excluded_keys = recent_keys | skipped_keys
        excluded_fps = set(recent_fps) | set(skipped_keys)
        cool_artists = {canonical_artist_key(a) for a in (recent_artists or []) if a}

        deferred_cooldown: tuple[Track, CuratedPlaylistSpec] | None = None

        for spec in ordered:
            try:
                resolved_title, tracks = await self._ensure_playlist_scanned(
                    spec,
                    min_verified=2,
                    max_seeds_to_scan=100,
                    skip_keys=excluded_keys,
                    skip_fps=excluded_fps,
                    batch_size=6,
                )
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Autopost curated scan failed for %s: %s", spec.label, exc)
                continue

            eff_spec = make_playlist_spec(
                spec.playlist_id,
                label=resolved_title or spec.label,
                badge=spec.badge,
            )
            for tr in tracks:
                fp = canonical_song_fingerprint(tr.artist, tr.title)
                if tr.key in excluded_keys or fp in excluded_fps:
                    continue
                art_k = canonical_artist_key(tr.artist)
                if art_k and art_k in cool_artists:
                    if deferred_cooldown is None:
                        deferred_cooldown = (tr, eff_spec)
                    continue
                return tr, eff_spec

        return deferred_cooldown
