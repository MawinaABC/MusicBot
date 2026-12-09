"""Fast SoundCloud-only async downloader using yt-dlp native M4A/MP3 + shared HttpClient."""

from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
import tempfile
import time
from collections import OrderedDict
from pathlib import Path

import aiohttp
import yt_dlp

from src.config import Settings
from src.ffmpeg_utils import (
    ensure_ffmpeg,
    get_audio_duration,
    prepare_telegram_thumbnail,
)
from src.http_client import HttpClient
from src.models import (
    ALLOWED_QUALITIES,
    DownloadResult,
    Track,
    sanitize_filename,
)
from src.providers.soundcloud import SoundCloudProvider

LOGGER = logging.getLogger(__name__)


class DownloadError(Exception):
    """Base error for track download failures."""


class TrackDrmProtectedError(DownloadError):
    """Raised when SoundCloud track is protected by Go+ DRM."""


class TrackTooLongError(DownloadError):
    """Raised when track duration exceeds configured MAX_DURATION_SEC."""


class TrackTooLargeError(DownloadError):
    """Raised when resulting audio exceeds Telegram file size limit."""


class _YtdlpLogger:
    """Routes yt-dlp logs through Python logging without noisy stderr dumps."""

    def debug(self, msg: str) -> None:
        if msg and not msg.startswith("[debug] "):
            LOGGER.debug("yt-dlp: %s", msg)

    def warning(self, msg: str) -> None:
        LOGGER.debug("yt-dlp warning: %s", msg)

    def error(self, msg: str) -> None:
        LOGGER.debug("yt-dlp error: %s", msg)


class _ThumbnailCache:
    """Bounded LRU cache for prefetched cover thumbnails."""

    def __init__(self, max_entries: int = 16, ttl_sec: float = 120.0) -> None:
        self.max_entries = max_entries
        self.ttl_sec = ttl_sec
        self._items: OrderedDict[str, tuple[bytes | None, float]] = OrderedDict()

    def get(self, key: str) -> tuple[bool, bytes | None]:
        now = time.monotonic()
        entry = self._items.get(key)
        if entry is None:
            return False, None
        thumb, created_at = entry
        if (now - created_at) > self.ttl_sec:
            self._items.pop(key, None)
            return False, None
        self._items.move_to_end(key)
        return True, thumb

    def put(self, key: str, thumb: bytes | None) -> None:
        while len(self._items) >= self.max_entries:
            self._items.popitem(last=False)
        self._items[key] = (thumb, time.monotonic())


class Downloader:
    def __init__(
        self,
        settings: Settings,
        soundcloud: SoundCloudProvider | None = None,
        http_client: HttpClient | None = None,
    ) -> None:
        self.settings = settings
        self.soundcloud = soundcloud or SoundCloudProvider(proxy_url=settings.proxy_url)
        self.http_client = http_client or HttpClient()
        self._semaphore = asyncio.Semaphore(3)
        self._track_locks: dict[tuple[str, int], asyncio.Lock] = {}
        self._thumb_cache = _ThumbnailCache()
        self._inflight_thumbs: dict[str, asyncio.Task[None]] = {}

    def get_track_lock(self, track_key: str, quality: int) -> asyncio.Lock:
        pair = (track_key, quality)
        lock = self._track_locks.get(pair)
        if lock is None:
            lock = asyncio.Lock()
            self._track_locks[pair] = lock
        return lock

    async def _fetch_thumbnail(self, url: str | None) -> bytes | None:
        if not url:
            return None
        try:
            session = self.http_client.get_session()
            timeout = aiohttp.ClientTimeout(total=8)
            async with session.get(url, timeout=timeout) as resp:
                if resp.status == 200:
                    raw = await resp.read()
                    return await prepare_telegram_thumbnail(raw)
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("Failed to fetch thumbnail %s: %s", url, exc)
        return None

    async def _prefetch_thumb_worker(self, track: Track) -> None:
        try:
            thumb = await self._fetch_thumbnail(track.thumbnail_url)
            self._thumb_cache.put(track.key, thumb)
        finally:
            self._inflight_thumbs.pop(track.key, None)

    def prefetch_thumbnail(self, track: Track) -> None:
        """Warm cover art in RAM while user selects 128/192/320 kbps."""
        if not track.thumbnail_url:
            return
        hit, _ = self._thumb_cache.get(track.key)
        if hit or track.key in self._inflight_thumbs:
            return
        try:
            task = asyncio.create_task(
                self._prefetch_thumb_worker(track), name=f"thumb_{track.key}"
            )
            self._inflight_thumbs[track.key] = task
        except RuntimeError:
            pass

    def _download_sync(self, track: Track, quality: int, out_dir: Path) -> Path:
        ffmpeg_dir = ensure_ffmpeg()
        safe_stem = sanitize_filename(f"{track.artist} - {track.title}")
        out_template = str(out_dir / f"{safe_stem}.%(ext)s")

        # Prefer Telegram-native M4A/MP3 streams to avoid slow LAME re-encoding on Render 0.1 vCPU.
        fmt = (
            "bestaudio[ext=m4a][abr<=135]/bestaudio[ext=mp3][abr<=135]/bestaudio[ext=m4a]/bestaudio/best"
            if quality <= 128
            else "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio/best"
        )

        ydl_opts: dict = {
            "format": fmt,
            "outtmpl": out_template,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "logger": _YtdlpLogger(),
            "socket_timeout": 20,
            "retries": 2,
            "concurrent_fragment_downloads": 8,
            "ffmpeg_location": ffmpeg_dir,
        }

        if self.settings.proxy_url:
            ydl_opts["proxy"] = self.settings.proxy_url
        if self.settings.cookies_file and Path(self.settings.cookies_file).is_file():
            ydl_opts["cookiefile"] = self.settings.cookies_file

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([track.url])
        except Exception as exc:
            if "drm protected" in str(exc).lower():
                raise TrackDrmProtectedError(
                    "Этот трек защищён SoundCloud Go+ (DRM)."
                ) from exc
            raise

        candidates = [
            p
            for p in out_dir.iterdir()
            if p.is_file() and not p.name.endswith((".part", ".ytdl"))
        ]
        if not candidates:
            raise DownloadError("yt-dlp did not produce an audio file.")
        downloaded = max(candidates, key=lambda p: p.stat().st_size)

        # Native .m4a and .mp3 play directly in Telegram without CPU-heavy re-encoding.
        if downloaded.suffix.lower() in {".m4a", ".mp3"}:
            return downloaded

        # Convert .opus/.webm/.ogg etc. to MP3 using fast LAME compression_level 9.
        mp3_out = out_dir / f"{safe_stem}.mp3"
        ffmpeg_bin = str(
            Path(ffmpeg_dir)
            / ("ffmpeg.exe" if (Path(ffmpeg_dir) / "ffmpeg.exe").exists() else "ffmpeg")
        )
        if not Path(ffmpeg_bin).exists():
            ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"

        subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(downloaded),
                "-vn",
                "-c:a",
                "libmp3lame",
                "-b:a",
                f"{quality}k",
                "-compression_level",
                "9",
                "-metadata",
                f"title={track.title}",
                "-metadata",
                f"artist={track.artist}",
                str(mp3_out),
            ],
            check=True,
            capture_output=True,
            timeout=120,
        )
        downloaded.unlink(missing_ok=True)
        return mp3_out

    async def download(self, track: Track, quality: int) -> DownloadResult:
        if quality not in ALLOWED_QUALITIES:
            quality = self.settings.default_quality

        if track.duration and track.duration > self.settings.max_duration_sec:
            max_min = self.settings.max_duration_sec // 60
            raise TrackTooLongError(
                f"Трек слишком длинный (лимит {max_min} мин)."
            )

        temp_dir = Path(tempfile.mkdtemp(prefix="musicbot_"))
        try:
            async with self._semaphore:
                hit, cached_thumb = self._thumb_cache.get(track.key)
                thumb_task = (
                    None
                    if hit
                    else asyncio.create_task(self._fetch_thumbnail(track.thumbnail_url))
                )
                try:
                    file_path = await asyncio.to_thread(
                        self._download_sync, track, quality, temp_dir
                    )
                except TrackDrmProtectedError:
                    if thumb_task is not None:
                        thumb_task.cancel()
                    raise
                except Exception as exc:
                    if thumb_task is not None:
                        thumb_task.cancel()
                    raise DownloadError(str(exc)) from exc

                thumbnail_bytes = cached_thumb if hit else await thumb_task  # type: ignore[misc]

            file_size = file_path.stat().st_size
            if file_size > self.settings.max_file_size_bytes:
                raise TrackTooLargeError(
                    f"Файл получился {file_size / (1024 * 1024):.1f} МБ "
                    f"(лимит Telegram {self.settings.max_file_size_mb} МБ). "
                    f"Попробуйте качество 128 kbps."
                )

            actual_duration = track.duration or await get_audio_duration(file_path)
            filename = f"{sanitize_filename(f'{track.artist} - {track.title}')}{file_path.suffix}"

            return DownloadResult(
                file_path=file_path,
                filename=filename,
                thumbnail_bytes=thumbnail_bytes,
                quality=quality,
                file_size=file_size,
                duration=actual_duration,
                temp_dir=temp_dir,
            )
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise
