"""Domain models, constants, and formatting helpers."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

ALLOWED_QUALITIES: tuple[int, ...] = (128, 192, 320)

QUALITY_LABELS: dict[int, str] = {
    128: "⚡ 128 kbps",
    192: "🎵 192 kbps",
    320: "🔥 320 kbps",
}

PROVIDER_LABELS: dict[str, str] = {
    "soundcloud": "SoundCloud",
}

SEARCH_FILTERS: tuple[tuple[str, str], ...] = (
    ("originals", "🎵 Оригиналы"),
    ("remixes", "🎛 Ремиксы"),
    ("slowed", "🌙 Slowed"),
    ("sets", "🎧 Сеты"),
)

SEARCH_FILTER_KEYS: frozenset[str] = frozenset(k for k, _ in SEARCH_FILTERS)

CHART_GENRES: tuple[tuple[str, str, str], ...] = (
    ("all", "🌍 Все", "soundcloud:genres:all-music"),
    ("hiphop", "🎤 Hip-Hop", "soundcloud:genres:hiphoprap"),
    ("pop", "💫 Pop", "soundcloud:genres:pop"),
    ("elec", "🎹 Electronic", "soundcloud:genres:electronic"),
    ("rock", "🎸 Rock", "soundcloud:genres:rock"),
)

CHART_GENRE_MAP: dict[str, tuple[str, str]] = {
    slug: (label, urn) for slug, label, urn in CHART_GENRES
}

FX_PRESETS: dict[str, tuple[str, str]] = {
    "slowed": ("🌙 Slowed + Reverb", "Slowed + Reverb"),
    "nightcore": ("⚡ Nightcore / Sped Up", "Nightcore"),
    "bass": ("🔊 Bass Boost", "Bass Boost"),
    "8d": ("🎧 8D Audio", "8D Audio"),
    "voice": ("🎤 В голосовое (OGG)", "Voice"),
    "trim30": ("✂️ Рингтон 0:00–0:30", "Ringtone 0:00-0:30"),
    "trimmid": ("✂️ Рингтон (середина 30с)", "Ringtone Mid 30s"),
}

_FP_NOISE_RE = re.compile(
    r"[\(\[](?:official\s*(?:audio|video|music\s*video|lyric\s*video)?|lyrics?|hd|4k|audio|visualizer)[\)\]]",
    re.I,
)


def make_track_key(provider: str, raw_id: str) -> str:
    """Create a deterministic 12-char hex key safe for Telegram callback_data."""
    digest = hashlib.sha256(f"{provider}:{raw_id}".encode("utf-8")).hexdigest()
    return digest[:12]


def make_track_fingerprint(artist: str, title: str, duration: int) -> str:
    """Create a cross-provider fingerprint for reusing Telegram file_id across sources."""
    clean_artist = re.sub(r"[^a-zа-яё0-9]+", "", artist.lower())
    clean_title = re.sub(
        r"[^a-zа-яё0-9]+", "", _FP_NOISE_RE.sub("", title).lower()
    )
    dur_bucket = max(0, int(duration)) // 10 if duration and duration > 0 else 0
    raw = f"{clean_artist}|{clean_title}|{dur_bucket}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def format_duration(seconds: int | None) -> str:
    """Format duration in seconds as M:SS or H:MM:SS."""
    if not seconds or seconds <= 0:
        return "?:??"
    total = int(seconds)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def parse_duration(value: object) -> int:
    """Parse ytmusicapi/yt-dlp duration values (int, float, or 'MM:SS') into seconds."""
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return 0
        if text.isdigit():
            return int(text)
        parts = text.split(":")
        if all(part.isdigit() for part in parts):
            total = 0
            for part in parts:
                total = total * 60 + int(part)
            return total
    return 0


def sanitize_filename(name: str, max_len: int = 80) -> str:
    """Strip unsafe filesystem characters for clean audio filenames."""
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", name).strip(" ._")
    if not cleaned:
        return "track"
    return cleaned[:max_len]


def format_compact_count(count: int) -> str:
    """Format large play/like counts cleanly (e.g. 1.2M, 45.3K)."""
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1_000:
        return f"{count / 1_000:.1f}K"
    return str(count)


def render_progress_bar(fraction: float, width: int = 10) -> str:
    """Render a sleek unicode progress bar for Telegram status messages."""
    clamped = max(0.0, min(1.0, fraction))
    filled = int(round(clamped * width))
    return "█" * filled + "░" * (width - filled)


@dataclass(frozen=True, slots=True)
class Track:
    key: str
    raw_id: str
    provider: str
    title: str
    artist: str
    duration: int
    url: str
    thumbnail_url: str | None = None
    album: str | None = None
    extra_urls: tuple[str, ...] = ()
    artist_id: str | None = None
    genre: str | None = None
    play_count: int = 0
    like_count: int = 0
    stream_url: str | None = None
    is_drm: bool = False

    @property
    def display_name(self) -> str:
        if self.artist and self.artist.lower() not in self.title.lower():
            return f"{self.artist} — {self.title}"
        return self.title


@dataclass(frozen=True, slots=True)
class DownloadResult:
    file_path: Path | None = None
    audio_bytes: bytes | None = None
    filename: str = "track.mp3"
    thumbnail_bytes: bytes | None = None
    quality: int = 192
    file_size: int = 0
    duration: int = 0
    temp_dir: Path | None = None
    actual_bitrate: int = 0
    codec: str = ""
    fallback_note: str | None = None


@dataclass(frozen=True, slots=True)
class UserSettings:
    user_id: int
    quality: int = 192
    auto_clean: bool = True
    quick_download: bool = False
    show_track_actions: bool = True


@dataclass(frozen=True, slots=True)
class Playlist:
    id: int
    share_code: str
    user_id: int
    name: str
    track_count: int = 0
    created_at: int = 0


@dataclass(frozen=True, slots=True)
class SearchResult:
    tracks: list[Track]
    provider: str = "soundcloud"
    effective_query: str = ""
    corrected_from: str | None = None
    filter_mode: str = "originals"
    source_label: str | None = None
    allow_batch: bool = False


@dataclass(frozen=True, slots=True)
class LyricsResult:
    track_name: str
    artist_name: str
    plain_lyrics: str
    synced_lyrics: str | None = None
    source: str = "LRCLIB"


@dataclass(frozen=True, slots=True)
class UserStats:
    total_downloads: int = 0
    unique_tracks: int = 0
    favorites_count: int = 0
    playlists_count: int = 0
    top_artists: tuple[tuple[str, int], ...] = field(default_factory=tuple)
    total_cached_tracks: int = 0
