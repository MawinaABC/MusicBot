"""Async audio downloader supporting direct Hitmo MP3, yt-dlp, and strict fallbacks."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import tempfile
from pathlib import Path

import aiohttp
import yt_dlp

from src.config import Settings
from src.ffmpeg_utils import (
    ensure_ffmpeg,
    get_audio_duration,
    prepare_telegram_thumbnail,
    transcode_mp3,
)
from src.models import (
    ALLOWED_QUALITIES,
    DownloadResult,
    Track,
    sanitize_filename,
)
from src.providers.hitmo import HITMO_BASE_URL, HitmoProvider
from src.providers.soundcloud import SoundCloudProvider

LOGGER = logging.getLogger(__name__)

_HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": f"{HITMO_BASE_URL}/",
}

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

        # 1. Hard-reject 30s Go+ previews when original track > 60s.
        if track.duration > 60 and 0 < cand.duration <= 32:
            continue

        # 2. Hard-reject wild duration mismatches (loops, 1-hour videos, wrong tracks).
        if track.duration > 0 and cand.duration > 0:
            dur_diff = abs(cand.duration - track.duration)
            if dur_diff > 35:
                continue
        else:
            dur_diff = 20

        # 3. Hard-reject slowed/reverb/mashup/cover/remix/instrumental unless requested.
        if any(
            bad_word in cand_title_lower and bad_word not in target_title_lower
            for bad_word in _UNWANTED_VARIANT_WORDS
        ):
            continue

        # 4. Require strong title match.
        title_overlap = len(target_title_tokens & cand_tokens) / max(
            1, len(target_title_tokens)
        )
        title_substring = bool(
            target_title_compact and target_title_compact in cand_compact
        )
        if title_overlap < 0.6 and not title_substring:
            continue

        # 5. Require artist match when artist is known.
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
    ) -> None:
        self.settings = settings
        self.soundcloud = soundcloud
        self.hitmo = hitmo or HitmoProvider(proxy_url=settings.proxy_url)
        self._semaphore = asyncio.Semaphore(3)
        self._track_locks: dict[tuple[str, int], asyncio.Lock] = {}

    def get_track_lock(self, track_key: str, quality: int) -> asyncio.Lock:
        pair = (track_key, quality)
        lock = self._track_locks.get(pair)
        if lock is None:
            lock = asyncio.Lock()
            self._track_locks[pair] = lock
        return lock

    async def _download_direct_mp3(
        self, track: Track, quality: int, out_dir: Path
    ) -> tuple[Path, int]:
        """Download direct MP3 stream (Hitmo) and transcode to exact requested bitrate."""
        raw_path = out_dir / "source.mp3"
        safe_stem = sanitize_filename(f"{track.artist} - {track.title}")
        final_path = out_dir / f"{safe_stem}.mp3"

        max_raw_bytes = max(self.settings.max_file_size_bytes * 2, 80 * 1024 * 1024)
        timeout = aiohttp.ClientTimeout(total=60)

        async with aiohttp.ClientSession(
            timeout=timeout, headers=_HTTP_HEADERS
        ) as session:
            async with session.get(
                track.url, proxy=self.settings.proxy_url, allow_redirects=True
            ) as resp:
                if resp.status != 200:
                    raise DownloadError(f"Direct MP3 HTTP {resp.status}")
                content_type = (resp.headers.get("Content-Type") or "").lower()
                if "text/html" in content_type:
                    raise DownloadError("Direct MP3 URL returned HTML instead of audio.")

                total = 0
                with raw_path.open("wb") as handle:
                    async for chunk in resp.content.iter_chunked(65536):
                        total += len(chunk)
                        if total > max_raw_bytes:
                            raise TrackTooLargeError(
                                f"Исходный файл слишком большой (лимит {self.settings.max_file_size_mb} МБ)."
                            )
                        handle.write(chunk)

        if total < 10_000:
            raise DownloadError("Downloaded audio file is unexpectedly small.")

        await transcode_mp3(
            input_path=raw_path,
            output_path=final_path,
            quality=quality,
            title=track.title,
            artist=track.artist,
        )
        raw_path.unlink(missing_ok=True)
        actual_duration = await get_audio_duration(final_path)
        return final_path, (actual_duration or track.duration)

    def _download_sync(self, track: Track, quality: int, out_dir: Path) -> Path:
        ffmpeg_dir = ensure_ffmpeg()
        safe_stem = sanitize_filename(f"{track.artist} - {track.title}")
        out_template = str(out_dir / f"{safe_stem}.%(ext)s")
        target_url = normalize_download_url(track)

        ydl_opts: dict = {
            "format": "bestaudio/best",
            "outtmpl": out_template,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "logger": _YtdlpLogger(),
            "socket_timeout": 20,
            "retries": 2,
            "ffmpeg_location": ffmpeg_dir,
            "js_runtimes": {"deno": {"path": None}, "node": {"path": None}},
            "remote_components": ["ejs:github"],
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
            ydl.download([target_url])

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

    async def _download_via_hitmo_fallback(
        self, track: Track, quality: int, temp_dir: Path
    ) -> tuple[Path, int] | None:
        query = f"{track.artist} {track.title}".strip()
        try:
            found = await self.hitmo.search(query, limit=12)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Hitmo fallback search failed for %r: %s", query, exc)
            return None

        matches = select_matching_candidates(track, found)
        for idx, cand in enumerate(matches[:2]):
            attempt_dir = temp_dir / f"hm_{idx}"
            attempt_dir.mkdir(parents=True, exist_ok=True)
            try:
                return await self._download_direct_mp3(cand, quality, attempt_dir)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning(
                    "Hitmo fallback candidate #%d (%s) failed: %s",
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
        fallback_provider: str | None = None
        final_duration = track.duration

        try:
            async with self._semaphore:
                thumb_task = asyncio.create_task(
                    self._fetch_thumbnail(track.thumbnail_url)
                )
                if track.provider == "hitmo":
                    try:
                        file_path, final_duration = await self._download_direct_mp3(
                            track, quality, temp_dir
                        )
                    except TrackTooLargeError:
                        thumb_task.cancel()
                        raise
                    except Exception as exc:
                        thumb_task.cancel()
                        raise DownloadError(str(exc)) from exc
                else:
                    try:
                        file_path = await asyncio.to_thread(
                            self._download_sync, track, quality, temp_dir
                        )
                    except Exception as primary_exc:
                        if track.provider != "ytmusic":
                            thumb_task.cancel()
                            raise DownloadError(str(primary_exc)) from primary_exc

                        LOGGER.warning(
                            "Primary YouTube download failed for %s (%s), trying Hitmo/SoundCloud fallback",
                            track.raw_id,
                            primary_exc,
                        )
                        hm_res = await self._download_via_hitmo_fallback(
                            track, quality, temp_dir
                        )
                        if hm_res is not None:
                            file_path, final_duration = hm_res
                            used_fallback = True
                            fallback_provider = "hitmo"
                        else:
                            try:
                                file_path, final_duration = (
                                    await self._download_via_soundcloud_fallback(
                                        track, quality, temp_dir
                                    )
                                )
                                used_fallback = True
                                fallback_provider = "soundcloud"
                            except Exception as fb_exc:
                                thumb_task.cancel()
                                raise DownloadError(str(fb_exc)) from fb_exc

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
                duration=final_duration,
                used_fallback=used_fallback,
                temp_dir=temp_dir,
                fallback_provider=fallback_provider,
            )
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise
