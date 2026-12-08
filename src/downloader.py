"""Async audio downloader using yt-dlp + ffmpeg with quality selection and fallback."""

from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
from pathlib import Path

import aiohttp
import yt_dlp

from src.config import Settings
from src.ffmpeg_utils import ensure_ffmpeg, prepare_telegram_thumbnail
from src.models import ALLOWED_QUALITIES, DownloadResult, Track, sanitize_filename
from src.providers.soundcloud import SoundCloudProvider

LOGGER = logging.getLogger(__name__)


class DownloadError(Exception):
    """Base error for track download failures."""


class TrackTooLongError(DownloadError):
    """Raised when track duration exceeds configured MAX_DURATION_SEC."""


class TrackTooLargeError(DownloadError):
    """Raised when resulting MP3 exceeds Telegram file size limit."""


class Downloader:
    def __init__(self, settings: Settings, soundcloud: SoundCloudProvider) -> None:
        self.settings = settings
        self.soundcloud = soundcloud
        self._semaphore = asyncio.Semaphore(3)
        self._track_locks: dict[tuple[str, int], asyncio.Lock] = {}

    def get_track_lock(self, track_key: str, quality: int) -> asyncio.Lock:
        pair = (track_key, quality)
        lock = self._track_locks.get(pair)
        if lock is None:
            lock = asyncio.Lock()
            self._track_locks[pair] = lock
        return lock

    def _download_sync(self, track: Track, quality: int, out_dir: Path) -> Path:
        ffmpeg_dir = ensure_ffmpeg()
        safe_stem = sanitize_filename(f"{track.artist} - {track.title}")
        out_template = str(out_dir / f"{safe_stem}.%(ext)s")

        ydl_opts: dict = {
            "format": "bestaudio/best",
            "outtmpl": out_template,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "ffmpeg_location": ffmpeg_dir,
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": str(quality),
                },
                {"key": "FFmpegMetadata", "add_metadata": True},
            ],
        }

        if self.settings.proxy_url:
            ydl_opts["proxy"] = self.settings.proxy_url
        if self.settings.cookies_file and Path(self.settings.cookies_file).is_file():
            ydl_opts["cookiefile"] = self.settings.cookies_file

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([track.url])

        mp3_files = sorted(
            out_dir.glob("*.mp3"), key=lambda p: p.stat().st_size, reverse=True
        )
        if not mp3_files:
            raise DownloadError("FFmpeg did not produce an MP3 file.")
        return mp3_files[0]

    async def _fetch_thumbnail(self, url: str | None) -> bytes | None:
        if not url:
            return None
        try:
            timeout = aiohttp.ClientTimeout(total=12)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url) as resp:
                    if resp.status == 200:
                        raw = await resp.read()
                        return await prepare_telegram_thumbnail(raw)
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("Failed to fetch thumbnail %s: %s", url, exc)
        return None

    async def _find_soundcloud_fallback(self, track: Track) -> Track | None:
        query = f"{track.artist} {track.title}".strip()
        candidates = await self.soundcloud.search(query, limit=6)
        if not candidates:
            return None

        # Prefer full-length tracks (>45s) when original >60s, closest in duration.
        if track.duration > 60:
            full = [c for c in candidates if c.duration == 0 or c.duration > 45]
            pool = full if full else candidates
        else:
            pool = candidates

        return min(
            pool,
            key=lambda c: abs((c.duration or track.duration) - track.duration),
        )

    async def download(self, track: Track, quality: int) -> DownloadResult:
        if quality not in ALLOWED_QUALITIES:
            quality = self.settings.default_quality

        if track.duration and track.duration > self.settings.max_duration_sec:
            max_min = self.settings.max_duration_sec // 60
            raise TrackTooLongError(
                f"Трек слишком длинный (лимит {max_min} мин)."
            )

        temp_dir = Path(tempfile.mkdtemp(prefix="musicbot_"))
        used_fallback = False

        try:
            async with self._semaphore:
                thumb_task = asyncio.create_task(
                    self._fetch_thumbnail(track.thumbnail_url)
                )
                try:
                    file_path = await asyncio.to_thread(
                        self._download_sync, track, quality, temp_dir
                    )
                except Exception as primary_exc:
                    if track.provider != "ytmusic":
                        thumb_task.cancel()
                        raise DownloadError(str(primary_exc)) from primary_exc

                    LOGGER.warning(
                        "Primary YTMusic download failed for %s (%s), trying SoundCloud fallback",
                        track.raw_id,
                        primary_exc,
                    )
                    fallback_track = await self._find_soundcloud_fallback(track)
                    if not fallback_track:
                        thumb_task.cancel()
                        raise DownloadError(str(primary_exc)) from primary_exc

                    used_fallback = True
                    file_path = await asyncio.to_thread(
                        self._download_sync, fallback_track, quality, temp_dir
                    )

                thumbnail_bytes = await thumb_task

            file_size = file_path.stat().st_size
            if file_size > self.settings.max_file_size_bytes:
                raise TrackTooLargeError(
                    f"Файл получился {file_size / (1024 * 1024):.1f} МБ "
                    f"(лимит Telegram {self.settings.max_file_size_mb} МБ). "
                    f"Попробуйте качество 128 kbps."
                )

            return DownloadResult(
                file_path=file_path,
                thumbnail_bytes=thumbnail_bytes,
                quality=quality,
                file_size=file_size,
                duration=track.duration,
                used_fallback=used_fallback,
                temp_dir=temp_dir,
            )
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise
