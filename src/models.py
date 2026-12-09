"""Domain models and formatting helpers."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

ALLOWED_QUALITIES: tuple[int, ...] = (128, 192, 320)

QUALITY_LABELS: dict[int, str] = {
    128: "⚡ 128 kbps",
    192: "🎵 192 kbps",
    320: "🔥 320 kbps",
}

PROVIDER_LABELS: dict[str, str] = {
    "hitmo": "Hitmo",
    "muzofond": "Muzofond",
    "ytmusic": "YouTube Music",
    "soundcloud": "SoundCloud",
    "audius": "Audius",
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
    """Strip unsafe filesystem characters for clean MP3 filenames."""
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", name).strip(" ._")
    if not cleaned:
        return "track"
    return cleaned[:max_len]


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

    @property
    def display_name(self) -> str:
        if self.artist and self.artist.lower() not in self.title.lower():
            return f"{self.artist} — {self.title}"
        return self.title


@dataclass(frozen=True, slots=True)
class DownloadResult:
    file_path: Path | None = None
    audio_bytes: bytes | None = None
    direct_url: str | None = None
    filename: str = "track.mp3"
    thumbnail_bytes: bytes | None = None
    quality: int = 192
    file_size: int = 0
    duration: int = 0
    used_fallback: bool = False
    temp_dir: Path | None = None
    fallback_provider: str | None = None
