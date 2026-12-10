"""Hybrid high-speed SoundCloud downloader: direct progressive HTTP + yt-dlp + auto-DRM fallback."""

from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
import tempfile
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING

import aiohttp
import yt_dlp

from src.config import Settings
from src.ffmpeg_utils import (
    ensure_ffmpeg,
    get_audio_duration,
    get_ffmpeg_bin,
    inspect_audio_file,
    prepare_telegram_thumbnail,
    tag_audio_file,
)
from src.http_client import HttpClient
from src.models import (
    ALLOWED_QUALITIES,
    DownloadResult,
    Track,
    sanitize_filename,
)
from src.providers.soundcloud import SoundCloudProvider

if TYPE_CHECKING:
    from src.providers.sc_api import SoundCloudApiClient

LOGGER = logging.getLogger(__name__)

ProgressCallback = Callable[[float], None]
FallbackFinder = Callable[[Track], Awaitable[Track | None]]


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

    def __init__(self, max_entries: int = 32, ttl_sec: float = 180.0) -> None:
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


class _BoundedLockPool:
    """Bounded LRU pool of asyncio.Locks that evicts idle locks to prevent RAM leaks."""

    def __init__(self, max_entries: int = 256) -> None:
        self.max_entries = max(16, int(max_entries))
        self._locks: OrderedDict[tuple[str, int], asyncio.Lock] = OrderedDict()

    def get(self, key: tuple[str, int]) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is not None:
            self._locks.move_to_end(key)
            return lock

        # Evict oldest unlocked entries if at capacity
        if len(self._locks) >= self.max_entries:
            to_remove = [
                k for k, lk in self._locks.items() if not lk.locked()
            ]
            for k in to_remove[: max(1, len(self._locks) - self.max_entries + 1)]:
                self._locks.pop(k, None)

        lock = asyncio.Lock()
        self._locks[key] = lock
        return lock

    def __len__(self) -> int:
        return len(self._locks)


class Downloader:
    def __init__(
        self,
        settings: Settings,
        soundcloud: SoundCloudProvider | None = None,
        http_client: HttpClient | None = None,
        sc_api: SoundCloudApiClient | None = None,
    ) -> None:
        self.settings = settings
        self.soundcloud = soundcloud or SoundCloudProvider(proxy_url=settings.proxy_url)
        self.http_client = http_client or HttpClient()
        self.sc_api = sc_api or getattr(self.soundcloud, "api_client", None)
        self._semaphore = asyncio.Semaphore(3)
        self._active_downloads = 0
        self._track_locks = _BoundedLockPool(max_entries=256)
        self._thumb_cache = _ThumbnailCache()
        self._inflight_thumbs: dict[str, asyncio.Task[None]] = {}

    @property
    def active_downloads(self) -> int:
        return self._active_downloads

    def get_track_lock(self, track_key: str, quality: int) -> asyncio.Lock:
        return self._track_locks.get((track_key, quality))

    async def _fetch_thumbnail(self, url: str | None) -> bytes | None:
        if not url:
            return None
        try:
            session = self.http_client.get_session()
            timeout = aiohttp.ClientTimeout(total=8)
            async with session.get(
                url, timeout=timeout, proxy=self.settings.proxy_url
            ) as resp:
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

    async def _download_progressive_http(
        self,
        track: Track,
        out_dir: Path,
        progress_cb: ProgressCallback | None = None,
    ) -> Path | None:
        """Fast-path direct HTTP MP3 stream via aiohttp (3-5x faster than yt-dlp)."""
        if not track.stream_url or self.sc_api is None:
            return None

        signed_url = await self.sc_api.resolve_stream_url(track.stream_url)
        if not signed_url:
            return None

        safe_stem = sanitize_filename(f"{track.artist} - {track.title}")
        out_path = out_dir / f"{safe_stem}.mp3"

        session = self.http_client.get_session()
        timeout = aiohttp.ClientTimeout(total=self.settings.download_timeout_sec)
        max_bytes = self.settings.max_file_size_bytes

        try:
            async with session.get(
                signed_url, timeout=timeout, proxy=self.settings.proxy_url
            ) as resp:
                if resp.status != 200:
                    return None
                total = int(resp.headers.get("Content-Length") or 0)
                if total and total > max_bytes:
                    raise TrackTooLargeError(
                        f"Файл {total / (1024 * 1024):.1f} МБ превышает лимит "
                        f"Telegram ({self.settings.max_file_size_mb} МБ)."
                    )
                downloaded = 0
                with out_path.open("wb") as handle:
                    async for chunk in resp.content.iter_chunked(65_536):
                        if not chunk:
                            continue
                        downloaded += len(chunk)
                        if downloaded > max_bytes:
                            raise TrackTooLargeError(
                                f"Файл превышает лимит Telegram ({self.settings.max_file_size_mb} МБ)."
                            )
                        handle.write(chunk)
                        if progress_cb and total > 0:
                            progress_cb(min(0.99, downloaded / total))
            if out_path.stat().st_size < 4096:
                out_path.unlink(missing_ok=True)
                return None
            if progress_cb:
                progress_cb(1.0)
            return out_path
        except TrackTooLargeError:
            out_path.unlink(missing_ok=True)
            raise
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("Progressive fast-path failed for %s: %s", track.key, exc)
            out_path.unlink(missing_ok=True)
            return None

    def _download_sync(
        self,
        track: Track,
        quality: int,
        out_dir: Path,
        progress_cb: ProgressCallback | None = None,
    ) -> Path:
        ffmpeg_dir = ensure_ffmpeg()
        safe_stem = sanitize_filename(f"{track.artist} - {track.title}")
        out_template = str(out_dir / f"{safe_stem}.%(ext)s")

        # Prefer Telegram-native M4A/MP3 streams to avoid slow LAME re-encoding on Render 0.1 vCPU.
        fmt = (
            "bestaudio[ext=m4a][abr<=135]/bestaudio[ext=mp3][abr<=135]/bestaudio[ext=m4a]/bestaudio/best"
            if quality <= 128
            else "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio/best"
        )

        def _hook(status: dict) -> None:
            if not progress_cb:
                return
            st = status.get("status")
            if st == "downloading":
                total = status.get("total_bytes") or status.get("total_bytes_estimate") or 0
                dl = status.get("downloaded_bytes") or 0
                if total > 0:
                    progress_cb(min(0.98, dl / total))
                else:
                    frag_idx = status.get("fragment_index") or 0
                    frag_cnt = status.get("fragment_count") or 0
                    if frag_cnt > 0:
                        progress_cb(min(0.98, frag_idx / frag_cnt))
            elif st == "finished":
                progress_cb(1.0)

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
            "progress_hooks": [_hook],
        }

        if self.settings.proxy_url:
            ydl_opts["proxy"] = self.settings.proxy_url
        if self.settings.cookies_file and Path(self.settings.cookies_file).is_file():
            ydl_opts["cookiefile"] = self.settings.cookies_file

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([track.url])
        except Exception as exc:
            err_lower = str(exc).lower()
            if "drm protected" in err_lower or "this video is drm" in err_lower:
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

        # Convert .opus/.webm/.ogg/.wav to MP3 using fast LAME compression_level 9.
        mp3_out = out_dir / f"{safe_stem}.mp3"
        ffmpeg_bin = get_ffmpeg_bin()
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

    async def _download_single(
        self,
        track: Track,
        quality: int,
        progress_cb: ProgressCallback | None = None,
        fallback_note: str | None = None,
    ) -> DownloadResult:
        temp_dir = Path(tempfile.mkdtemp(prefix="musicbot_"))
        try:
            async with self._semaphore:
                self._active_downloads += 1
                try:
                    hit, cached_thumb = self._thumb_cache.get(track.key)
                    thumb_task = (
                        None
                        if hit
                        else asyncio.create_task(self._fetch_thumbnail(track.thumbnail_url))
                    )
                    file_path: Path | None = None
                    try:
                        # Fast path: progressive MP3 direct HTTP when quality <= 128
                        # (for 192/320, yt-dlp grabs higher-fidelity 160k-256k AAC/M4A if available)
                        if quality <= 128 and track.stream_url and self.sc_api is not None:
                            file_path = await self._download_progressive_http(
                                track, temp_dir, progress_cb=progress_cb
                            )

                        if file_path is None:
                            file_path = await asyncio.wait_for(
                                asyncio.to_thread(
                                    self._download_sync,
                                    track,
                                    quality,
                                    temp_dir,
                                    progress_cb,
                                ),
                                timeout=float(self.settings.download_timeout_sec),
                            )
                    except (TrackDrmProtectedError, TrackTooLargeError):
                        if thumb_task is not None:
                            thumb_task.cancel()
                        raise
                    except asyncio.TimeoutError as exc:
                        if thumb_task is not None:
                            thumb_task.cancel()
                        raise DownloadError(
                            "Превышено время ожидания загрузки с SoundCloud."
                        ) from exc
                    except Exception as exc:
                        if thumb_task is not None:
                            thumb_task.cancel()
                        raise DownloadError(str(exc)) from exc

                    thumbnail_bytes = cached_thumb if hit else await thumb_task  # type: ignore[misc]
                finally:
                    self._active_downloads -= 1

            file_size = file_path.stat().st_size
            if file_size > self.settings.max_file_size_bytes:
                raise TrackTooLargeError(
                    f"Файл получился {file_size / (1024 * 1024):.1f} МБ "
                    f"(лимит Telegram {self.settings.max_file_size_mb} МБ). "
                    f"Попробуйте качество 128 kbps."
                )

            # Embed clean ID3v2.3 / MP4 metadata and JPEG cover art (~3ms, zero re-encode)
            await asyncio.to_thread(
                tag_audio_file,
                file_path,
                track.title,
                track.artist,
                track.album,
                thumbnail_bytes,
            )

            probed_dur, actual_bitrate, codec = await asyncio.to_thread(
                inspect_audio_file, file_path
            )
            actual_duration = (
                probed_dur or track.duration or await get_audio_duration(file_path)
            )
            filename = f"{sanitize_filename(f'{track.artist} - {track.title}')}{file_path.suffix}"

            return DownloadResult(
                file_path=file_path,
                filename=filename,
                thumbnail_bytes=thumbnail_bytes,
                quality=quality,
                file_size=file_size,
                duration=actual_duration,
                temp_dir=temp_dir,
                actual_bitrate=actual_bitrate,
                codec=codec,
                fallback_note=fallback_note,
            )
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise

    async def download(
        self,
        track: Track,
        quality: int,
        progress_cb: ProgressCallback | None = None,
        fallback_finder: FallbackFinder | None = None,
    ) -> DownloadResult:
        if quality not in ALLOWED_QUALITIES:
            quality = self.settings.default_quality

        if track.duration and track.duration > self.settings.max_duration_sec:
            max_min = self.settings.max_duration_sec // 60
            raise TrackTooLongError(
                f"Трек слишком длинный (лимит {max_min} мин)."
            )

        try:
            return await self._download_single(
                track, quality, progress_cb=progress_cb
            )
        except TrackDrmProtectedError:
            if fallback_finder is None:
                raise
            alt = await fallback_finder(track)
            if alt is None:
                raise
            LOGGER.info(
                "Auto-DRM fallback: %s -> %s (%s)", track.raw_id, alt.raw_id, alt.url
            )
            return await self._download_single(
                alt,
                quality,
                progress_cb=progress_cb,
                fallback_note="⚡ Загружена открытая версия трека без DRM",
            )
