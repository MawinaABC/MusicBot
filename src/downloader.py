"""High-speed hybrid async downloader: direct RAM progressive HTTP + concurrent HLS + yt-dlp fallback."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urljoin

import aiohttp
import yt_dlp

from src.config import Settings
from src.ffmpeg_utils import (
    communicate_with_timeout,
    ensure_ffmpeg,
    get_audio_duration,
    get_ffmpeg_bin,
    inspect_audio_file,
    inspect_mp3_bytes,
    prepare_telegram_thumbnail,
    tag_audio_file,
    tag_mp3_bytes,
)
from src.http_client import HttpClient
from src.models import (
    TARGET_QUALITY,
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

_HLS_MAP_URI_RE = re.compile(r'URI="([^"]+)"', re.I)
_HLS_BANDWIDTH_RE = re.compile(r"BANDWIDTH=(\d+)", re.I)


class DownloadError(Exception):
    """Base error for track download failures."""


class TrackDrmProtectedError(DownloadError):
    """Raised when a track is restricted by rights holders."""


class TrackTooLongError(DownloadError):
    """Raised when track duration exceeds configured MAX_DURATION_SEC."""


class TrackTooLargeError(DownloadError):
    """Raised when resulting audio exceeds Telegram file size limit."""


class _DownloadCancelledError(DownloadError):
    """Internal signal raised inside yt-dlp worker thread when download times out."""


_AUDIO_EXTENSIONS: frozenset[str] = frozenset(
    {".m4a", ".mp3", ".opus", ".webm", ".ogg", ".wav", ".flac", ".aac", ".mp4", ".mkv"}
)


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

    def __init__(self, max_entries: int = 64, ttl_sec: float = 300.0) -> None:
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


class _RecentAudioCache:
    """Short-TTL bounded RAM buffer of recently downloaded audio for 0ms FX reuse."""

    def __init__(
        self,
        max_entries: int = 4,
        max_total_bytes: int = 35 * 1024 * 1024,
        ttl_sec: float = 180.0,
    ) -> None:
        self.max_entries = max(1, max_entries)
        self.max_total_bytes = max(1024 * 1024, max_total_bytes)
        self.ttl_sec = max(10.0, ttl_sec)
        self._items: OrderedDict[str, tuple[bytes, str, bytes | None, float]] = OrderedDict()
        self._total_bytes = 0

    def _evict_expired(self, now: float) -> None:
        expired = [k for k, v in self._items.items() if (now - v[3]) > self.ttl_sec]
        for k in expired:
            entry = self._items.pop(k, None)
            if entry is not None:
                self._total_bytes = max(0, self._total_bytes - len(entry[0]))

    def get(self, key: str) -> tuple[bytes, str, bytes | None] | None:
        now = time.monotonic()
        entry = self._items.get(key)
        if entry is None:
            return None
        data, suffix, thumb, created_at = entry
        if (now - created_at) > self.ttl_sec:
            self._items.pop(key, None)
            self._total_bytes = max(0, self._total_bytes - len(data))
            return None
        self._items.move_to_end(key)
        return data, suffix, thumb

    def put(
        self, key: str, data: bytes, suffix: str, thumb: bytes | None = None
    ) -> None:
        size = len(data)
        if size <= 0 or size > 20 * 1024 * 1024 or size > self.max_total_bytes:
            return
        now = time.monotonic()
        self._evict_expired(now)
        prev = self._items.pop(key, None)
        if prev is not None:
            self._total_bytes = max(0, self._total_bytes - len(prev[0]))
        while self._items and (
            len(self._items) >= self.max_entries
            or (self._total_bytes + size) > self.max_total_bytes
        ):
            _, evicted = self._items.popitem(last=False)
            self._total_bytes = max(0, self._total_bytes - len(evicted[0]))
        self._items[key] = (data, suffix, thumb, now)
        self._total_bytes += size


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

        if len(self._locks) >= self.max_entries:
            to_remove = [k for k, lk in self._locks.items() if not lk.locked()]
            for k in to_remove[: max(1, len(self._locks) - self.max_entries + 1)]:
                self._locks.pop(k, None)

        lock = asyncio.Lock()
        self._locks[key] = lock
        return lock

    def __len__(self) -> int:
        return len(self._locks)


def parse_hls_playlist(
    text: str, base_url: str
) -> tuple[str, str | None, list[str]]:
    """Parse an M3U8 playlist into (kind, init_or_variant_url, media_segment_urls).

    kind is one of: 'encrypted' | 'master' | 'media'.
    """
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    init_url: str | None = None
    segments: list[str] = []
    variants: list[tuple[int, str]] = []
    pending_bw: int | None = None

    for line in lines:
        if line.startswith("#EXT-X-KEY"):
            upper = line.upper()
            if "METHOD=" in upper and "METHOD=NONE" not in upper:
                return "encrypted", None, []
            continue
        if line.startswith("#EXT-X-MAP:"):
            m = _HLS_MAP_URI_RE.search(line)
            if m:
                init_url = urljoin(base_url, m.group(1))
            continue
        if line.startswith("#EXT-X-STREAM-INF:"):
            m_bw = _HLS_BANDWIDTH_RE.search(line)
            pending_bw = int(m_bw.group(1)) if m_bw else 0
            continue
        if line.startswith("#"):
            continue

        resolved = urljoin(base_url, line)
        if pending_bw is not None:
            variants.append((pending_bw, resolved))
            pending_bw = None
        else:
            segments.append(resolved)

    if variants and not segments:
        variants.sort(key=lambda pair: pair[0], reverse=True)
        return "master", variants[0][1], []

    return "media", init_url, segments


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
        self._semaphore = asyncio.Semaphore(5)
        self._transcode_semaphore = asyncio.Semaphore(2)
        self._active_downloads = 0
        self._track_locks = _BoundedLockPool(max_entries=256)
        self._thumb_cache = _ThumbnailCache()
        self._recent_audio = _RecentAudioCache()
        self._inflight_thumbs: dict[str, asyncio.Task[None]] = {}

    @property
    def active_downloads(self) -> int:
        return self._active_downloads

    def get_track_lock(self, track_key: str, quality: int = TARGET_QUALITY) -> asyncio.Lock:
        return self._track_locks.get((track_key, quality))

    def get_recent_audio(self, track_key: str) -> tuple[bytes, str, bytes | None] | None:
        """Return (audio_bytes, suffix, thumbnail_bytes) if recently downloaded."""
        return self._recent_audio.get(track_key)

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
        """Warm cover art in RAM asynchronously."""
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

    async def _download_progressive_http_bytes(
        self,
        track: Track,
        progress_cb: ProgressCallback | None = None,
    ) -> bytes | None:
        """Fast-path direct HTTP MP3 stream straight into RAM (0 disk writes, 0 FFmpeg)."""
        if not track.stream_url or self.sc_api is None:
            return None

        signed_url = await self.sc_api.resolve_stream_url(track.stream_url)
        if not signed_url:
            return None

        session = self.http_client.get_session()
        timeout = aiohttp.ClientTimeout(total=self.settings.download_timeout_sec)
        max_bytes = self.settings.max_file_size_bytes

        for attempt in range(2):
            try:
                async with session.get(
                    signed_url, timeout=timeout, proxy=self.settings.proxy_url
                ) as resp:
                    if resp.status != 200:
                        return None
                    total = int(resp.headers.get("Content-Length") or 0)
                    if total and total > max_bytes:
                        raise TrackTooLargeError(
                            "Трек слишком большой для отправки в Telegram."
                        )
                    buf = bytearray()
                    async for chunk in resp.content.iter_chunked(65_536):
                        if not chunk:
                            continue
                        buf.extend(chunk)
                        if len(buf) > max_bytes:
                            raise TrackTooLargeError(
                                "Трек слишком большой для отправки в Telegram."
                            )
                        if progress_cb and total > 0:
                            progress_cb(min(0.99, len(buf) / total))
                if len(buf) < 4096:
                    return None
                if progress_cb:
                    progress_cb(1.0)
                return bytes(buf)
            except TrackTooLargeError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                if attempt == 0:
                    await asyncio.sleep(0.3)
                    continue
                LOGGER.debug("Progressive RAM fast-path failed for %s: %s", track.key, exc)
                return None
            except Exception as exc:  # noqa: BLE001
                LOGGER.debug("Progressive RAM fast-path failed for %s: %s", track.key, exc)
                return None
        return None

    async def _remux_to_m4a(self, raw_path: Path, out_m4a: Path) -> bool:
        """Stream-copy AAC/fMP4/TS bytes into Telegram-ready M4A with zero re-encoding."""
        ffmpeg_bin = get_ffmpeg_bin()
        for extra_args in ([], ["-bsf:a", "aac_adtstoasc"]):
            cmd = [
                ffmpeg_bin,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(raw_path),
                "-vn",
                "-c:a",
                "copy",
                *extra_args,
                "-movflags",
                "+faststart",
                str(out_m4a),
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await communicate_with_timeout(proc, timeout=30)
            if proc.returncode == 0 and out_m4a.is_file() and out_m4a.stat().st_size > 2048:
                return True
            out_m4a.unlink(missing_ok=True)
        return False

    async def _download_hls_async(
        self,
        track: Track,
        out_dir: Path,
        progress_cb: ProgressCallback | None = None,
    ) -> tuple[Path | None, bytes | None]:
        """Pure-async concurrent HLS downloader (12x parallel segments over pooled aiohttp).

        Returns (file_path, audio_bytes) where exactly one is non-None on success,
        or (None, None) to fall back cleanly.
        """
        if not track.hls_url or self.sc_api is None:
            return None, None

        signed_m3u8 = await self.sc_api.resolve_stream_url(track.hls_url)
        if not signed_m3u8:
            return None, None

        session = self.http_client.get_session()
        seg_timeout = aiohttp.ClientTimeout(total=15)
        max_bytes = self.settings.max_file_size_bytes

        try:
            playlist_url = signed_m3u8
            async with session.get(
                playlist_url, timeout=seg_timeout, proxy=self.settings.proxy_url
            ) as resp:
                if resp.status != 200:
                    return None, None
                playlist_text = await resp.text(errors="ignore")

            kind, init_or_variant, segments = parse_hls_playlist(
                playlist_text, playlist_url
            )
            if kind == "encrypted":
                return None, None
            if kind == "master" and init_or_variant:
                playlist_url = init_or_variant
                async with session.get(
                    playlist_url, timeout=seg_timeout, proxy=self.settings.proxy_url
                ) as vresp:
                    if vresp.status != 200:
                        return None, None
                    playlist_text = await vresp.text(errors="ignore")
                kind, init_or_variant, segments = parse_hls_playlist(
                    playlist_text, playlist_url
                )
                if kind != "media":
                    return None, None

            if not segments:
                return None, None

            init_url = init_or_variant
            all_urls = ([init_url] if init_url else []) + segments
            total_segs = len(all_urls)
            results: list[bytes | None] = [None] * total_segs
            seg_sem = asyncio.Semaphore(12)
            done_count = 0
            total_bytes = 0
            abort_error: Exception | None = None

            async def _fetch_one(idx: int, url: str) -> None:
                nonlocal done_count, total_bytes, abort_error
                if abort_error is not None:
                    return
                async with seg_sem:
                    if abort_error is not None:
                        return
                    last_exc: Exception | None = None
                    for _attempt in range(2):
                        try:
                            async with session.get(
                                url,
                                timeout=seg_timeout,
                                proxy=self.settings.proxy_url,
                            ) as sresp:
                                if sresp.status != 200:
                                    last_exc = RuntimeError(f"HTTP {sresp.status}")
                                    continue
                                data = await sresp.read()
                                total_bytes += len(data)
                                if total_bytes > max_bytes:
                                    abort_error = TrackTooLargeError(
                                        "Трек слишком большой для отправки в Telegram."
                                    )
                                    return
                                results[idx] = data
                                done_count += 1
                                if progress_cb:
                                    progress_cb(min(0.96, done_count / total_segs))
                                return
                        except Exception as exc:  # noqa: BLE001
                            last_exc = exc
                    if last_exc is not None and abort_error is None:
                        abort_error = last_exc

            await asyncio.gather(*(_fetch_one(i, u) for i, u in enumerate(all_urls)))

            if isinstance(abort_error, TrackTooLargeError):
                raise abort_error
            if abort_error is not None or any(chunk is None for chunk in results):
                return None, None

            joined = b"".join(chunk for chunk in results if chunk is not None)
            if len(joined) < 4096:
                return None, None

            codec_hint = (track.stream_codec or "").lower()
            sample_seg = segments[0].lower()
            is_mp3 = (
                init_url is None
                and ("mp3" in codec_hint or ".mp3" in sample_seg or "mp3" in track.hls_url.lower())
            )
            is_opus = "opus" in codec_hint or ".opus" in sample_seg or "opus" in track.hls_url.lower()

            if is_mp3:
                if progress_cb:
                    progress_cb(1.0)
                return None, joined

            safe_stem = sanitize_filename(f"{track.artist} - {track.title}")
            hls_work_dir = out_dir / "_hls_tmp"
            hls_work_dir.mkdir(exist_ok=True)
            try:
                raw_path = hls_work_dir / "_hls_raw.bin"
                raw_path.write_bytes(joined)

                if is_opus:
                    mp3_tmp = hls_work_dir / f"{safe_stem}.mp3"
                    ffmpeg_bin = get_ffmpeg_bin()
                    async with self._transcode_semaphore:
                        proc = await asyncio.create_subprocess_exec(
                            ffmpeg_bin,
                            "-y",
                            "-hide_banner",
                            "-loglevel",
                            "error",
                            "-i",
                            str(raw_path),
                            "-vn",
                            "-c:a",
                            "libmp3lame",
                            "-b:a",
                            f"{TARGET_QUALITY}k",
                            "-compression_level",
                            "9",
                            str(mp3_tmp),
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                        )
                        await communicate_with_timeout(proc, timeout=120)
                    if proc.returncode == 0 and mp3_tmp.is_file() and mp3_tmp.stat().st_size > 2048:
                        mp3_out = out_dir / f"{safe_stem}.mp3"
                        shutil.move(str(mp3_tmp), str(mp3_out))
                        if progress_cb:
                            progress_cb(1.0)
                        return mp3_out, None
                    return None, None

                # AAC / fMP4 / MPEG-TS -> lossless stream-copy remux to M4A (~40ms)
                m4a_tmp = hls_work_dir / f"{safe_stem}.m4a"
                ok = await self._remux_to_m4a(raw_path, m4a_tmp)
                if ok and m4a_tmp.is_file():
                    m4a_out = out_dir / f"{safe_stem}.m4a"
                    shutil.move(str(m4a_tmp), str(m4a_out))
                    if progress_cb:
                        progress_cb(1.0)
                    return m4a_out, None
                return None, None
            finally:
                shutil.rmtree(hls_work_dir, ignore_errors=True)
        except TrackTooLargeError:
            raise
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("Async HLS fast-path failed for %s: %s", track.key, exc)
            return None, None

    def _download_sync(
        self,
        track: Track,
        quality: int,
        out_dir: Path,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> Path:
        def _check_cancelled() -> None:
            if cancel_event is not None and cancel_event.is_set():
                raise _DownloadCancelledError("Download cancelled.")
            if deadline is not None and time.monotonic() >= deadline:
                raise _DownloadCancelledError("Download timed out.")

        _check_cancelled()
        ffmpeg_dir = ensure_ffmpeg()
        safe_stem = sanitize_filename(f"{track.artist} - {track.title}")
        out_template = str(out_dir / f"{safe_stem}.%(ext)s")

        # Always select the highest available native audio stream (up to 320 kbps)
        fmt = "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio/best"

        def _hook(status: dict) -> None:
            _check_cancelled()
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

        socket_timeout = 20
        if deadline is not None:
            remaining = deadline - time.monotonic()
            socket_timeout = min(20, max(5, int(remaining)))

        ydl_opts: dict = {
            "format": fmt,
            "outtmpl": out_template,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "logger": _YtdlpLogger(),
            "socket_timeout": socket_timeout,
            "retries": 2,
            "concurrent_fragment_downloads": 12,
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
        except _DownloadCancelledError:
            raise
        except Exception as exc:
            err_lower = str(exc).lower()
            if "drm protected" in err_lower or "this video is drm" in err_lower:
                raise TrackDrmProtectedError(
                    "Этот трек ограничен правообладателем."
                ) from exc
            raise

        _check_cancelled()
        candidates = [
            p
            for p in out_dir.iterdir()
            if p.is_file()
            and not p.name.startswith("_")
            and not p.name.endswith((".part", ".ytdl", ".tmp", ".bin"))
            and p.suffix.lower() in _AUDIO_EXTENSIONS
        ]
        preferred = [
            p for p in candidates if p.stem == safe_stem or p.name.startswith(safe_stem)
        ]
        pool = preferred or candidates
        if not pool:
            raise DownloadError("Не удалось получить аудиофайл.")
        downloaded = max(pool, key=lambda p: p.stat().st_size)

        # Native .m4a and .mp3 play directly in Telegram at original max fidelity
        if downloaded.suffix.lower() in {".m4a", ".mp3"}:
            return downloaded

        # Transcode non-native formats (.opus/.webm/.ogg/.wav/.flac) to 320 kbps MP3
        _check_cancelled()
        mp3_out = out_dir / f"{safe_stem}.mp3"
        ffmpeg_bin = get_ffmpeg_bin()
        target_q = TARGET_QUALITY if quality >= TARGET_QUALITY else TARGET_QUALITY
        proc = subprocess.Popen(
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
                f"{target_q}k",
                "-compression_level",
                "9",
                "-metadata",
                f"title={track.title}",
                "-metadata",
                f"artist={track.artist}",
                str(mp3_out),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        ff_deadline = min(
            time.monotonic() + 120.0,
            deadline if deadline is not None else time.monotonic() + 120.0,
        )
        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    proc.kill()
                    proc.wait(timeout=5)
                    raise _DownloadCancelledError("Transcode cancelled.")
                if time.monotonic() >= ff_deadline:
                    proc.kill()
                    proc.wait(timeout=5)
                    raise _DownloadCancelledError("Transcode timed out.")
                try:
                    _out, stderr = proc.communicate(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    continue
        except BaseException:
            if proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except Exception:  # noqa: BLE001
                    pass
            mp3_out.unlink(missing_ok=True)
            raise

        if proc.returncode != 0 or not mp3_out.is_file():
            err_msg = stderr.decode("utf-8", errors="replace").strip()
            mp3_out.unlink(missing_ok=True)
            raise DownloadError(f"FFmpeg transcode failed: {err_msg}")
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
                    audio_bytes: bytes | None = None
                    try:
                        prefer_hq_hls = (
                            (track.stream_codec or "") in {"aac_256", "aac_160", "mp3_320"}
                            and bool(track.hls_url)
                            and self.sc_api is not None
                        )

                        # 1. If a high-bitrate HLS stream (160k/256k AAC) exists, grab it first!
                        if prefer_hq_hls:
                            file_path, audio_bytes = await self._download_hls_async(
                                track, temp_dir, progress_cb=progress_cb
                            )

                        # 2. Direct progressive HTTP stream straight into RAM (~0.5s, 0 FFmpeg)
                        if file_path is None and audio_bytes is None and track.stream_url and self.sc_api is not None:
                            audio_bytes = await self._download_progressive_http_bytes(
                                track, progress_cb=progress_cb
                            )

                        # 3. General pure-async HLS stream (MP3/AAC/Opus) without yt-dlp
                        if (
                            file_path is None
                            and audio_bytes is None
                            and track.hls_url
                            and self.sc_api is not None
                            and not prefer_hq_hls
                        ):
                            file_path, audio_bytes = await self._download_hls_async(
                                track, temp_dir, progress_cb=progress_cb
                            )

                        # 4. Last-resort yt-dlp fallback (isolated subdir + cancellable timeout)
                        if file_path is None and audio_bytes is None:
                            ytdlp_dir = temp_dir / "ytdlp"
                            ytdlp_dir.mkdir(exist_ok=True)
                            cancel_ev = threading.Event()
                            timeout_sec = float(self.settings.download_timeout_sec)
                            deadline = time.monotonic() + timeout_sec

                            def _invoke_sync() -> Path:
                                if (
                                    getattr(self._download_sync, "__func__", None)
                                    is Downloader._download_sync
                                ):
                                    return self._download_sync(
                                        track,
                                        quality,
                                        ytdlp_dir,
                                        progress_cb,
                                        cancel_event=cancel_ev,
                                        deadline=deadline,
                                    )
                                return self._download_sync(
                                    track, quality, ytdlp_dir, progress_cb
                                )

                            dl_task = asyncio.create_task(
                                asyncio.to_thread(_invoke_sync)
                            )
                            try:
                                file_path = await asyncio.wait_for(
                                    asyncio.shield(dl_task), timeout=timeout_sec
                                )
                            except BaseException:
                                cancel_ev.set()
                                try:
                                    await asyncio.wait_for(dl_task, timeout=3.0)
                                except BaseException:
                                    dl_task.add_done_callback(
                                        lambda _f, d=temp_dir: shutil.rmtree(
                                            d, ignore_errors=True
                                        )
                                    )
                                raise
                    except (TrackDrmProtectedError, TrackTooLargeError):
                        if thumb_task is not None:
                            thumb_task.cancel()
                        raise
                    except (asyncio.TimeoutError, _DownloadCancelledError) as exc:
                        if thumb_task is not None:
                            thumb_task.cancel()
                        raise DownloadError(
                            "Трек загружается слишком долго. Попробуйте ещё раз."
                        ) from exc
                    except Exception as exc:
                        if thumb_task is not None:
                            thumb_task.cancel()
                        raise DownloadError(str(exc)) from exc

                    thumbnail_bytes = cached_thumb if hit else await thumb_task  # type: ignore[misc]
                    if not hit and thumbnail_bytes is not None:
                        self._thumb_cache.put(track.key, thumbnail_bytes)
                finally:
                    self._active_downloads -= 1

            # Fast in-memory MP3 delivery (zero temp disk I/O!)
            if audio_bytes is not None:
                shutil.rmtree(temp_dir, ignore_errors=True)
                if len(audio_bytes) > self.settings.max_file_size_bytes:
                    raise TrackTooLargeError(
                        "Трек слишком большой для отправки в Telegram."
                    )
                tagged = await asyncio.to_thread(
                    tag_mp3_bytes,
                    audio_bytes,
                    track.title,
                    track.artist,
                    track.album,
                    thumbnail_bytes,
                )
                probed_dur, actual_bitrate = inspect_mp3_bytes(tagged)
                actual_duration = probed_dur or track.duration
                filename = f"{sanitize_filename(f'{track.artist} - {track.title}')}.mp3"
                self._recent_audio.put(track.key, tagged, ".mp3", thumbnail_bytes)
                return DownloadResult(
                    file_path=None,
                    audio_bytes=tagged,
                    filename=filename,
                    thumbnail_bytes=thumbnail_bytes,
                    quality=TARGET_QUALITY,
                    file_size=len(tagged),
                    duration=actual_duration,
                    temp_dir=None,
                    actual_bitrate=actual_bitrate,
                    codec="MP3",
                    fallback_note=fallback_note,
                )

            assert file_path is not None
            file_size = file_path.stat().st_size
            if file_size > self.settings.max_file_size_bytes:
                raise TrackTooLargeError(
                    "Трек слишком большой для отправки в Telegram."
                )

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

            # Keep compact files in short-TTL RAM cache for instant FX processing
            if file_size <= 20 * 1024 * 1024:
                try:
                    raw_disk = await asyncio.to_thread(file_path.read_bytes)
                    self._recent_audio.put(
                        track.key, raw_disk, file_path.suffix.lower(), thumbnail_bytes
                    )
                except OSError:
                    pass

            return DownloadResult(
                file_path=file_path,
                filename=filename,
                thumbnail_bytes=thumbnail_bytes,
                quality=TARGET_QUALITY,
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

    def _validate_duration(self, track: Track) -> None:
        if track.duration and track.duration > self.settings.max_duration_sec:
            max_min = self.settings.max_duration_sec // 60
            raise TrackTooLongError(
                f"Трек слишком длинный (лимит {max_min} мин)."
            )

    async def download(
        self,
        track: Track,
        quality: int = TARGET_QUALITY,
        progress_cb: ProgressCallback | None = None,
        fallback_finder: FallbackFinder | None = None,
    ) -> DownloadResult:
        _ = quality  # Always deliver maximum available quality (up to 320 kbps)

        self._validate_duration(track)

        try:
            return await self._download_single(
                track, TARGET_QUALITY, progress_cb=progress_cb
            )
        except TrackDrmProtectedError:
            if fallback_finder is None:
                raise
            alt = await fallback_finder(track)
            if alt is None:
                raise
            self._validate_duration(alt)
            LOGGER.info(
                "Auto-DRM fallback: %s -> %s (%s)", track.raw_id, alt.raw_id, alt.url
            )
            return await self._download_single(
                alt,
                TARGET_QUALITY,
                progress_cb=progress_cb,
                fallback_note=None,
            )
