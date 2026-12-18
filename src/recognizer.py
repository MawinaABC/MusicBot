"""Audio/Voice/VideoNote Shazam recognition powered by shazamio (no API key required)."""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from src.ffmpeg_utils import communicate_with_timeout, get_ffmpeg_bin

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RecognizedTrack:
    artist: str
    title: str
    album: str | None = None
    cover_url: str | None = None

    @property
    def search_query(self) -> str:
        return f"{self.artist} {self.title}".strip()


class AudioRecognizer:
    """Recognizes songs from short voice notes, audio files, or video notes."""

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self._semaphore = asyncio.Semaphore(2)
        self._shazam: object | None = None

    @property
    def is_available(self) -> bool:
        if not self.enabled:
            return False
        try:
            return importlib.util.find_spec("shazamio") is not None
        except Exception:  # noqa: BLE001
            return False

    async def _extract_sample_wav(self, src_path: Path, dst_path: Path) -> Path:
        """Extract first 8 seconds as mono 44.1kHz WAV for fast, accurate fingerprinting."""
        ffmpeg_bin = get_ffmpeg_bin()
        proc = await asyncio.create_subprocess_exec(
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(src_path),
            "-t",
            "8",
            "-vn",
            "-ac",
            "1",
            "-ar",
            "44100",
            str(dst_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _out, stderr = await communicate_with_timeout(proc, timeout=20)
        if proc.returncode != 0 or not dst_path.is_file():
            err = stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"FFmpeg sample extraction failed: {err}")
        return dst_path

    async def recognize_file(self, input_path: Path) -> RecognizedTrack | None:
        """Recognize music from an audio/video file path."""
        if not self.enabled:
            return None
        try:
            from shazamio import Shazam
        except ImportError:
            LOGGER.warning("shazamio is not installed; voice recognition unavailable.")
            return None

        temp_dir = Path(tempfile.mkdtemp(prefix="musicbot_shazam_"))
        try:
            async with self._semaphore:
                sample_wav = temp_dir / "sample.wav"
                await self._extract_sample_wav(input_path, sample_wav)
                if self._shazam is None:
                    self._shazam = Shazam()
                result = await asyncio.wait_for(
                    self._shazam.recognize(str(sample_wav)), timeout=15.0  # type: ignore[attr-defined]
                )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Shazam recognition failed: %s", exc)
            return None
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

        if not isinstance(result, dict):
            return None
        track = result.get("track")
        if not isinstance(track, dict):
            return None

        title = str(track.get("title") or "").strip()
        artist = str(track.get("subtitle") or "").strip()
        if not title or not artist:
            return None

        images = track.get("images") or {}
        cover_url = str(images.get("coverart") or images.get("background") or "").strip() or None

        album: str | None = None
        for sec in track.get("sections") or []:
            if isinstance(sec, dict) and sec.get("type") == "SONG":
                for meta in sec.get("metadata") or []:
                    if isinstance(meta, dict) and str(meta.get("title") or "").lower() == "album":
                        album = str(meta.get("text") or "").strip() or None
                        break

        return RecognizedTrack(
            artist=artist,
            title=title,
            album=album,
            cover_url=cover_url,
        )
