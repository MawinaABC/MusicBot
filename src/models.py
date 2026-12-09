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
    "ytmusic": "YouTube Music",
    "soundcloud": "SoundCloud",
}


def make_track_key(provider: str, raw_id: str) -> str:
    """Create a deterministic 12-char hex key safe for Telegram callback_data."""
    digest = hashlib.sha256(f"{provider}:{raw_id}".encode("utf-8")).hexdigest()
    return digest[:12]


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

    @property
    def display_name(self) -> str:
        if self.artist and self.artist.lower() not in self.title.lower():
            return f"{self.artist} — {self.title}"
        return self.title


@dataclass(frozen=True, slots=True)
class DownloadResult:
    file_path: Path
    thumbnail_bytes: bytes | None
    quality: int
    file_size: int
    duration: int
    used_fallback: bool
    temp_dir: Path
    fallback_provider: str | None = None
