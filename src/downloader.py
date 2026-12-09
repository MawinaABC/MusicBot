"""Async audio downloader: URLInputFile fast-path, zero-transcode RAM, piped ffmpeg, prefetch."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import subprocess
import tempfile
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

import aiohttp
import yt_dlp

from src.config import Settings
from src.ffmpeg_utils import (
    ensure_ffmpeg,
    get_audio_duration,
    inspect_mp3_bytes,
    prepare_telegram_thumbnail,
    tag_mp3_bytes,
    transcode_mp3_bytes,
)
from src.http_client import DEFAULT_HEADERS, HttpClient
from src.models import (
    ALLOWED_QUALITIES,
    DownloadResult,
    Track,
    sanitize_filename,
)
from src.music_service import ProviderCooldown
from src.providers.audius import AudiusProvider
from src.providers.hitmo import HITMO_BASE_URL, HitmoProvider
from src.providers.muzofond import MUZOFOND_BASE_URL, MuzofondProvider
from src.providers.soundcloud import SoundCloudProvider

LOGGER = logging.getLogger(__name__)

_MAX_TELEGRAM_URL_BYTES = 19 * 1024 * 1024  # Telegram URL download limit is 20 MB

_UNWANTED_VARIANT_WORDS: tuple[str, ...] = (
    "mashup",
    "slowed",
    "reverb",
    "nightcore",
    "sped up",
    "speed up",
    "8d",
    "karaoke",
    "instrumental",
    "remix",
    "cover",
    "8-bit",
    "1 hour",
    "loop",
)

_TITLE_NOISE_RE = re.compile(
    r"[\(\[](?:official\s*(?:audio|video|music\s*video|lyric\s*video)?|lyrics?|hd|4k|audio|visualizer)[\)\]]",
    re.I,
)
_ARTIST_NOISE_RE = re.compile(r"\b(?:topic|vevo|official)\b", re.I)


class DownloadError(Exception):
    """Base error for track download failures."""


class TrackTooLongError(DownloadError):
    """Raised when track duration exceeds configured MAX_DURATION_SEC."""


class TrackTooLargeError(DownloadError):
    """Raised when resulting MP3 exceeds Telegram file size limit."""


class _YtdlpLogger:
    """Routes yt-dlp logs through Python logging without noisy stderr dumps."""

    def debug(self, msg: str) -> None:
        if msg and not msg.startswith("[debug] "):
            LOGGER.debug("yt-dlp: %s", msg)

    def warning(self, msg: str) -> None:
        LOGGER.debug("yt-dlp warning: %s", msg)

    def error(self, msg: str) -> None:
        LOGGER.debug("yt-dlp error: %s", msg)


@dataclass(slots=True)
class _PrefetchEntry:
    audio_bytes: bytes
    thumbnail_bytes: bytes | None
    created_at: float


class PrefetchCache:
    """Bounded in-memory LRU cache for speculative prefetching (safe for 512 MB RAM)."""

    def __init__(
        self,
        max_entries: int = 3,
        max_total_bytes: int = 25 * 1024 * 1024,
        ttl_sec: float = 90.0,
    ) -> None:
        self.max_entries = max(1, max_entries)
        self.max_total_bytes = max(1, max_total_bytes)
        self.ttl_sec = max(0.05, ttl_sec)
        self._entries: OrderedDict[str, _PrefetchEntry] = OrderedDict()
        self._total_bytes = 0

    def _evict_expired(self) -> None:
        now = time.monotonic()
        expired = [
            k
            for k, v in self._entries.items()
            if (now - v.created_at) > self.ttl_sec
        ]
        for k in expired:
            removed = self._entries.pop(k)
            self._total_bytes -= len(removed.audio_bytes)

    def get(self, key: str) -> tuple[bytes, bytes | None] | None:
        self._evict_expired()
        entry = self._entries.get(key)
        if entry is None:
            return None
        self._entries.move_to_end(key)
        return entry.audio_bytes, entry.thumbnail_bytes

    def put(self, key: str, audio_bytes: bytes, thumbnail_bytes: bytes | None) -> None:
        self._evict_expired()
        size = len(audio_bytes)
        if size > self.max_total_bytes:
            return
        if key in self._entries:
            old = self._entries.pop(key)
            self._total_bytes -= len(old.audio_bytes)

        while (
            len(self._entries) >= self.max_entries
            or (self._total_bytes + size) > self.max_total_bytes
        ) and self._entries:
            _k, removed = self._entries.popitem(last=False)
            self._total_bytes -= len(removed.audio_bytes)

        self._entries[key] = _PrefetchEntry(
            audio_bytes=audio_bytes,
            thumbnail_bytes=thumbnail_bytes,
            created_at=time.monotonic(),
        )
        self._total_bytes += size


def normalize_download_url(track: Track) -> str:
    """Prefer www.youtube.com/watch URLs over music.youtube.com for yt-dlp."""
    url = track.url.strip()
    if track.provider == "ytmusic" and track.raw_id:
        return f"https://www.youtube.com/watch?v={track.raw_id}"
    if "music.youtube.com/watch" in url:
        return url.replace("music.youtube.com/watch", "www.youtube.com/watch", 1)
    return url


def _tokenize(text: str) -> set[str]:
    tokens = re.findall(r"[a-zа-яё0-9]+", text.lower())
    long_tokens = {tok for tok in tokens if len(tok) > 1}
    return long_tokens if long_tokens else set(tokens)


def _compact(text: str) -> str:
    return "".join(re.findall(r"[a-zа-яё0-9]+", text.lower()))


def select_matching_candidates(track: Track, candidates: list[Track]) -> list[Track]:
    """Strictly filter and rank cross-provider fallback candidates to avoid wrong songs."""
    clean_target_title = _TITLE_NOISE_RE.sub("", track.title).strip()
    target_title_lower = clean_target_title.lower()
    target_title_tokens = _tokenize(clean_target_title)
    target_title_compact = _compact(clean_target_title)

    clean_target_artist = _ARTIST_NOISE_RE.sub("", track.artist).strip()
    target_artist_tokens = _tokenize(clean_target_artist)
    target_artist_compact = _compact(clean_target_artist)
    has_known_artist = bool(
        target_artist_tokens and clean_target_artist.lower() != "unknown artist"
    )

    scored: list[tuple[tuple[float, float, int], Track]] = []

    for cand in candidates:
        cand_title_lower = cand.title.lower()
        cand_full_text = f"{cand.artist} {cand.title}"
        cand_tokens = _tokenize(cand_full_text)
        cand_compact = _compact(cand_full_text)

        if track.duration > 60 and 0 < cand.duration <= 32:
            continue

        if track.duration > 0 and cand.duration > 0:
            dur_diff = abs(cand.duration - track.duration)
            if dur_diff > 35:
                continue
        else:
            dur_diff = 20

        if any(
            bad_word in cand_title_lower and bad_word not in target_title_lower
            for bad_word in _UNWANTED_VARIANT_WORDS
        ):
            continue

        title_overlap = len(target_title_tokens & cand_tokens) / max(
            1, len(target_title_tokens)
        )
        title_substring = bool(
            target_title_compact and target_title_compact in cand_compact
        )
        if title_overlap < 0.6 and not title_substring:
            continue

        artist_overlap = 1.0
        if has_known_artist:
            artist_overlap = len(target_artist_tokens & cand_tokens) / max(
                1, len(target_artist_tokens)
            )
            artist_substring = bool(
                target_artist_compact and target_artist_compact in cand_compact
            )
            if artist_overlap == 0 and not artist_substring:
                continue

        scored.append(((-title_overlap, -artist_overlap, dur_diff), cand))

    scored.sort(key=lambda item: item[0])
    return [cand for _score, cand in scored]


class Downloader:
    def __init__(
        self,
        settings: Settings,
        soundcloud: SoundCloudProvider,
        hitmo: HitmoProvider | None = None,
        muzofond: MuzofondProvider | None = None,
        audius: AudiusProvider | None = None,
        http_client: HttpClient | None = None,
        cooldown: ProviderCooldown | None = None,
    ) -> None:
        self.settings = settings
        self.http_client = http_client or HttpClient()
        self.cooldown = cooldown or ProviderCooldown()
        self.soundcloud = soundcloud
        self.hitmo = hitmo or HitmoProvider(
            proxy_url=settings.proxy_url, http_client=self.http_client
        )
        self.muzofond = muzofond or MuzofondProvider(
            proxy_url=settings.proxy_url, http_client=self.http_client
        )
        self.audius = audius or AudiusProvider(
            proxy_url=settings.proxy_url, http_client=self.http_client
        )
        self._semaphore = asyncio.Semaphore(3)
        self._track_locks: dict[tuple[str, int], asyncio.Lock] = {}
        self.prefetch_cache = PrefetchCache()
        self._inflight_prefetch: dict[str, asyncio.Task[None]] = {}

    def get_track_lock(self, track_key: str, quality: int) -> asyncio.Lock:
        pair = (track_key, quality)
        lock = self._track_locks.get(pair)
        if lock is None:
            lock = asyncio.Lock()
            self._track_locks[pair] = lock
        return lock

    @staticmethod
    def _headers_for_provider(provider: str) -> dict[str, str]:
        if provider == "muzofond":
            return {**DEFAULT_HEADERS, "Referer": f"{MUZOFOND_BASE_URL}/"}
        if provider == "hitmo":
            return {**DEFAULT_HEADERS, "Referer": f"{HITMO_BASE_URL}/"}
        return dict(DEFAULT_HEADERS)

    @staticmethod
    def _candidate_urls(track: Track) -> list[str]:
        urls = [track.url]
        for u in track.extra_urls:
            if u and u not in urls:
                urls.append(u)
        return urls[:3]

    async def _fetch_raw_audio_bytes(self, track: Track) -> bytes:
        """Download raw MP3 bytes into RAM using the shared connection pool."""
        headers = self._headers_for_provider(track.provider)
        session = self.http_client.get_session()
        max_raw_bytes = max(self.settings.max_file_size_bytes * 2, 80 * 1024 * 1024)
        timeout = aiohttp.ClientTimeout(total=45)
        last_exc: Exception | None = None

        for url in self._candidate_urls(track):
            try:
                async with session.get(
                    url,
                    headers=headers,
                    proxy=self.settings.proxy_url,
                    allow_redirects=True,
                    timeout=timeout,
                ) as resp:
                    if resp.status != 200:
                        raise DownloadError(f"Direct MP3 HTTP {resp.status}")
                    ct = (resp.headers.get("Content-Type") or "").lower()
                    if "text/html" in ct:
                        raise DownloadError("Direct MP3 URL returned HTML instead of audio.")

                    buf = bytearray()
                    async for chunk in resp.content.iter_chunked(65536):
                        buf.extend(chunk)
                        if len(buf) > max_raw_bytes:
                            raise TrackTooLargeError(
                                f"Исходный файл слишком большой (лимит {self.settings.max_file_size_mb} МБ)."
                            )
                    if len(buf) < 10_000:
                        raise DownloadError("Downloaded audio file is unexpectedly small.")
                    return bytes(buf)
            except TrackTooLargeError:
                raise
            except Exception as exc:  # noqa: BLE001
                last_exc = exc

        raise DownloadError(str(last_exc or "Failed to download MP3 stream."))

    async def _try_resolve_direct_url(
        self, track: Track, quality: int
    ) -> tuple[str, int] | None:
        """Resolve a public Hitmo/Audius CDN MP3 URL suitable for Telegram URLInputFile."""
        if track.provider not in {"hitmo", "audius"}:
            return None

        session = self.http_client.get_session()
        headers = self._headers_for_provider(track.provider)
        timeout = aiohttp.ClientTimeout(total=4.0)
        candidates: list[tuple[str, int, float]] = []

        for url in self._candidate_urls(track):
            try:
                async with session.head(
                    url,
                    headers=headers,
                    proxy=self.settings.proxy_url,
                    allow_redirects=True,
                    timeout=timeout,
                ) as resp:
                    if resp.status != 200:
                        continue
                    ct = (resp.headers.get("Content-Type") or "").lower()
                    if "audio" not in ct and "octet-stream" not in ct:
                        continue
                    final_url = str(resp.url)
                    size = int(resp.headers.get("Content-Length") or 0)
                    if size <= 0 or size > _MAX_TELEGRAM_URL_BYTES:
                        continue
                    est_kbps = (
                        (size * 8.0) / (track.duration * 1000.0)
                        if track.duration > 0
                        else float(quality)
                    )
                    # Only use URLInputFile directly if no downsampling is required.
                    if est_kbps <= quality + 45:
                        candidates.append((final_url, size, abs(est_kbps - quality)))
            except Exception:  # noqa: BLE001
                continue

        if not candidates:
            return None
        best_url, best_size, _diff = min(candidates, key=lambda c: c[2])
        return best_url, best_size

    async def _prefetch_worker(self, track: Track) -> None:
        try:
            audio_task = asyncio.create_task(self._fetch_raw_audio_bytes(track))
            thumb_task = asyncio.create_task(self._fetch_thumbnail(track.thumbnail_url))
            audio_bytes, thumb_bytes = await asyncio.gather(
                audio_task, thumb_task, return_exceptions=True
            )
            if isinstance(audio_bytes, bytes) and len(audio_bytes) >= 10_000:
                thumb = thumb_bytes if isinstance(thumb_bytes, bytes) else None
                self.prefetch_cache.put(track.key, audio_bytes, thumb)
        except Exception:  # noqa: BLE001
            pass
        finally:
            self._inflight_prefetch.pop(track.key, None)

    def prefetch(self, track: Track) -> None:
        """Start non-blocking background prefetch while user picks MP3 quality."""
        if track.provider not in {"hitmo", "muzofond", "audius"}:
            return
        if track.duration and track.duration > self.settings.max_duration_sec:
            return
        if self.prefetch_cache.get(track.key) is not None:
            return
        if track.key in self._inflight_prefetch:
            return
        try:
            task = asyncio.create_task(
                self._prefetch_worker(track), name=f"prefetch_{track.key}"
            )
            self._inflight_prefetch[track.key] = task
        except RuntimeError:
            pass

    async def _download_direct_mp3(
        self, track: Track, quality: int, pre_thumb: bytes | None = None
    ) -> tuple[bytes, bytes | None, int]:
        """Get MP3 bytes in RAM, skipping ffmpeg unless downsampling is genuinely needed."""
        cached = self.prefetch_cache.get(track.key)
        if cached is not None:
            raw_bytes, cached_thumb = cached
            thumb = pre_thumb if pre_thumb is not None else cached_thumb
        else:
            raw_bytes = await self._fetch_raw_audio_bytes(track)
            thumb = pre_thumb

        actual_dur, bitrate_kbps = inspect_mp3_bytes(raw_bytes)
        if bitrate_kbps == 0 or bitrate_kbps <= quality + 40:
            # Zero-transcode path: tag in memory (~2ms, 0% ffmpeg CPU!)
            final_bytes = tag_mp3_bytes(raw_bytes, title=track.title, artist=track.artist)
        else:
            # Real downsampling requested (e.g. 320 -> 128 kbps): fast piped transcode
            final_bytes = await transcode_mp3_bytes(
                raw_bytes, quality=quality, title=track.title, artist=track.artist
            )
            actual_dur, _ = inspect_mp3_bytes(final_bytes)

        return final_bytes, thumb, (actual_dur or track.duration)

    def _download_sync(self, track: Track, quality: int, out_dir: Path) -> Path:
        ffmpeg_dir = ensure_ffmpeg()
        safe_stem = sanitize_filename(f"{track.artist} - {track.title}")
        out_template = str(out_dir / f"{safe_stem}.%(ext)s")
        target_url = normalize_download_url(track)

        # Prefer Telegram-native M4A/MP3 formats to skip slow LAME re-encoding on Render 0.1 vCPU.
        fmt = (
            "bestaudio[ext=m4a][abr<=140]/bestaudio[ext=mp3][abr<=140]/bestaudio[ext=m4a]/bestaudio/best"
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
            "js_runtimes": {"deno": {"path": None}, "node": {"path": None}},
            "remote_components": ["ejs:github"],
        }

        if self.settings.proxy_url:
            ydl_opts["proxy"] = self.settings.proxy_url
        if self.settings.cookies_file and Path(self.settings.cookies_file).is_file():
            ydl_opts["cookiefile"] = self.settings.cookies_file

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([target_url])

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

        # Convert .webm/.opus/.ogg etc. to MP3 using fast LAME compression_level 9.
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

    async def _download_via_direct_provider_fallback(
        self, track: Track, quality: int, provider_name: str
    ) -> tuple[bytes, int] | None:
        if self.cooldown.is_blocked(provider_name):
            return None
        if provider_name == "hitmo":
            engine = self.hitmo
        elif provider_name == "muzofond":
            engine = self.muzofond
        else:
            engine = self.audius
        query = f"{track.artist} {track.title}".strip()
        try:
            found = await asyncio.wait_for(engine.search(query, limit=12), timeout=5.0)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("%s fallback search failed for %r: %s", provider_name, query, exc)
            if ProviderCooldown.is_block_error(exc):
                self.cooldown.mark_blocked(provider_name)
            return None

        matches = select_matching_candidates(track, found)
        for idx, cand in enumerate(matches[:2]):
            try:
                audio_bytes, _thumb, dur = await self._download_direct_mp3(cand, quality)
                return audio_bytes, dur
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning(
                    "%s fallback candidate #%d (%s) failed: %s",
                    provider_name,
                    idx + 1,
                    cand.url,
                    exc,
                )
        return None

    async def _download_via_soundcloud_fallback(
        self, track: Track, quality: int, temp_dir: Path
    ) -> tuple[Path, int]:
        """Try up to 3 strictly matching SoundCloud candidates, skipping 30s Go+ previews."""
        query = f"{track.artist} {track.title}".strip()
        try:
            found = await self.soundcloud.search(query, limit=10)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("SoundCloud fallback search failed for %r: %s", query, exc)
            found = []

        matches = select_matching_candidates(track, found)
        if not matches:
            raise DownloadError("No strictly matching track found in fallback sources.")

        last_error: Exception | None = None
        for idx, cand in enumerate(matches[:3]):
            attempt_dir = temp_dir / f"sc_{idx}"
            attempt_dir.mkdir(parents=True, exist_ok=True)
            try:
                file_path = await asyncio.to_thread(
                    self._download_sync, cand, quality, attempt_dir
                )
                actual_duration = await get_audio_duration(file_path)
                if track.duration > 75 and 0 < actual_duration < 42:
                    LOGGER.info(
                        "Skipping SoundCloud 30s preview (%ds) for %s",
                        actual_duration,
                        cand.url,
                    )
                    continue
                return file_path, (actual_duration or cand.duration or track.duration)
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                LOGGER.warning(
                    "SoundCloud fallback candidate #%d (%s) failed: %s",
                    idx + 1,
                    cand.url,
                    exc,
                )

        raise DownloadError(f"SoundCloud fallback failed: {last_error}")

    async def download(
        self, track: Track, quality: int, allow_direct_url: bool = True
    ) -> DownloadResult:
        if quality not in ALLOWED_QUALITIES:
            quality = self.settings.default_quality

        if track.duration and track.duration > self.settings.max_duration_sec:
            max_min = self.settings.max_duration_sec // 60
            raise TrackTooLongError(
                f"Трек слишком длинный (лимит {max_min} мин)."
            )

        filename = f"{sanitize_filename(f'{track.artist} - {track.title}')}.mp3"
        used_fallback = False
        fallback_provider: str | None = None
        final_duration = track.duration

        # 1. Fast direct-MP3 providers (Hitmo / Muzofond / Audius) -> RAM / URLInputFile (no temp dir!)
        if track.provider in {"hitmo", "muzofond", "audius"}:
            async with self._semaphore:
                prefetched = self.prefetch_cache.get(track.key)

                # URLInputFile fast-path for Hitmo/Audius when not already prefetched into RAM
                if (
                    allow_direct_url
                    and track.provider in {"hitmo", "audius"}
                    and prefetched is None
                ):
                    resolved, thumb = await asyncio.gather(
                        self._try_resolve_direct_url(track, quality),
                        self._fetch_thumbnail(track.thumbnail_url),
                    )
                    if resolved is not None:
                        cdn_url, est_size = resolved
                        return DownloadResult(
                            direct_url=cdn_url,
                            filename=filename,
                            thumbnail_bytes=thumb,
                            quality=quality,
                            file_size=est_size,
                            duration=final_duration,
                            used_fallback=False,
                        )

                thumb_task = (
                    asyncio.create_task(self._fetch_thumbnail(track.thumbnail_url))
                    if prefetched is None
                    else None
                )
                try:
                    audio_bytes, thumb_bytes, final_duration = (
                        await self._download_direct_mp3(track, quality)
                    )
                    if thumb_task is not None:
                        thumb_bytes = await thumb_task
                except TrackTooLargeError:
                    if thumb_task is not None:
                        thumb_task.cancel()
                    raise
                except Exception as exc:
                    if thumb_task is not None:
                        thumb_task.cancel()
                    raise DownloadError(str(exc)) from exc

                file_size = len(audio_bytes)
                if file_size > self.settings.max_file_size_bytes:
                    raise TrackTooLargeError(
                        f"Файл получился {file_size / (1024 * 1024):.1f} МБ "
                        f"(лимит Telegram {self.settings.max_file_size_mb} МБ). "
                        f"Попробуйте качество 128 kbps."
                    )

                return DownloadResult(
                    audio_bytes=audio_bytes,
                    filename=filename,
                    thumbnail_bytes=thumb_bytes,
                    quality=quality,
                    file_size=file_size,
                    duration=final_duration,
                    used_fallback=False,
                )

        # 2. yt-dlp providers (YouTube Music / SoundCloud) with Hitmo -> Muzofond -> SC fallback
        temp_dir = Path(tempfile.mkdtemp(prefix="musicbot_"))
        file_path: Path | None = None
        audio_bytes_fb: bytes | None = None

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
                        "Primary YouTube download failed for %s (%s), trying Hitmo/Muzofond/SC fallback",
                        track.raw_id,
                        primary_exc,
                    )
                    for fb_name in ("hitmo", "muzofond"):
                        fb_res = await self._download_via_direct_provider_fallback(
                            track, quality, fb_name
                        )
                        if fb_res is not None:
                            audio_bytes_fb, final_duration = fb_res
                            used_fallback = True
                            fallback_provider = fb_name
                            break

                    if audio_bytes_fb is None:
                        try:
                            file_path, final_duration = (
                                await self._download_via_soundcloud_fallback(
                                    track, quality, temp_dir
                                )
                            )
                            used_fallback = True
                            fallback_provider = "soundcloud"
                        except Exception as fb_exc:
                            au_res = await self._download_via_direct_provider_fallback(
                                track, quality, "audius"
                            )
                            if au_res is not None:
                                audio_bytes_fb, final_duration = au_res
                                used_fallback = True
                                fallback_provider = "audius"
                            else:
                                thumb_task.cancel()
                                raise DownloadError(str(fb_exc)) from fb_exc

                thumbnail_bytes = await thumb_task

            if audio_bytes_fb is not None:
                shutil.rmtree(temp_dir, ignore_errors=True)
                file_size = len(audio_bytes_fb)
                if file_size > self.settings.max_file_size_bytes:
                    raise TrackTooLargeError(
                        f"Файл получился {file_size / (1024 * 1024):.1f} МБ "
                        f"(лимит Telegram {self.settings.max_file_size_mb} МБ). "
                        f"Попробуйте качество 128 kbps."
                    )
                return DownloadResult(
                    audio_bytes=audio_bytes_fb,
                    filename=filename,
                    thumbnail_bytes=thumbnail_bytes,
                    quality=quality,
                    file_size=file_size,
                    duration=final_duration,
                    used_fallback=used_fallback,
                    fallback_provider=fallback_provider,
                )

            assert file_path is not None
            file_size = file_path.stat().st_size
            if file_size > self.settings.max_file_size_bytes:
                raise TrackTooLargeError(
                    f"Файл получился {file_size / (1024 * 1024):.1f} МБ "
                    f"(лимит Telegram {self.settings.max_file_size_mb} МБ). "
                    f"Попробуйте качество 128 kbps."
                )

            return DownloadResult(
                file_path=file_path,
                filename=f"{sanitize_filename(f'{track.artist} - {track.title}')}{file_path.suffix}",
                thumbnail_bytes=thumbnail_bytes,
                quality=quality,
                file_size=file_size,
                duration=final_duration,
                used_fallback=used_fallback,
                temp_dir=temp_dir,
                fallback_provider=fallback_provider,
            )
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise
