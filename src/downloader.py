"""Async audio downloader using yt-dlp + ffmpeg with quality selection and fallback."""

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
)
from src.models import ALLOWED_QUALITIES, DownloadResult, Track, sanitize_filename
from src.providers.soundcloud import SoundCloudProvider

LOGGER = logging.getLogger(__name__)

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
)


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
    return {tok for tok in re.findall(r"[a-zа-яё0-9]+", text.lower()) if len(tok) > 1}


def rank_soundcloud_candidates(track: Track, candidates: list[Track]) -> list[Track]:
    """Rank SoundCloud candidates so exact full-length matches beat mashups/remixes/previews."""
    target_title_lower = track.title.lower()
    target_title_tokens = _tokenize(track.title)
    target_artist_tokens = _tokenize(track.artist)

    def score(cand: Track) -> tuple[int, float]:
        cand_title_lower = cand.title.lower()
        cand_full_lower = f"{cand.artist} {cand.title}".lower()
        cand_tokens = _tokenize(cand_full_lower)

        # Strongly deprioritize 30-second Go+ previews when original track > 60s.
        is_short_preview = 1 if (track.duration > 60 and 0 < cand.duration <= 32) else 0

        penalty = 0.0
        for bad_word in _UNWANTED_VARIANT_WORDS:
            if bad_word in cand_title_lower and bad_word not in target_title_lower:
                penalty += 40.0

        # Reward matching title & artist tokens
        title_overlap = (
            len(target_title_tokens & cand_tokens) / max(1, len(target_title_tokens))
        )
        artist_overlap = (
            len(target_artist_tokens & cand_tokens) / max(1, len(target_artist_tokens))
        )
        reward = title_overlap * 30.0 + artist_overlap * 20.0

        # Penalize duration difference (capped)
        if track.duration > 0 and cand.duration > 0:
            dur_diff = min(abs(cand.duration - track.duration), 180)
        else:
            dur_diff = 30

        return (is_short_preview, penalty + dur_diff - reward)

    return sorted(candidates, key=score)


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

    async def _download_via_soundcloud_fallback(
        self, track: Track, quality: int, temp_dir: Path
    ) -> tuple[Path, int]:
        """Try up to top 3 ranked SoundCloud candidates, skipping 30s Go+ previews when possible."""
        queries = [f"{track.artist} {track.title}".strip()]
        if track.title.strip() and track.title.strip() != queries[0]:
            queries.append(track.title.strip())

        candidates: list[Track] = []
        for q in queries:
            try:
                found = await self.soundcloud.search(q, limit=8)
                if found:
                    candidates = rank_soundcloud_candidates(track, found)
                    break
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("SoundCloud fallback search failed for %r: %s", q, exc)

        if not candidates:
            raise DownloadError("SoundCloud fallback returned no matching tracks.")

        last_error: Exception | None = None
        preview_fallback: tuple[Path, int] | None = None

        for idx, cand in enumerate(candidates[:3]):
            attempt_dir = temp_dir / f"sc_{idx}"
            attempt_dir.mkdir(parents=True, exist_ok=True)
            try:
                file_path = await asyncio.to_thread(
                    self._download_sync, cand, quality, attempt_dir
                )
                actual_duration = await get_audio_duration(file_path)
                if (
                    track.duration > 75
                    and 0 < actual_duration < 42
                    and idx < min(len(candidates), 3) - 1
                ):
                    LOGGER.info(
                        "Skipping SoundCloud 30s preview (%ds) for %s, trying next candidate",
                        actual_duration,
                        cand.url,
                    )
                    if preview_fallback is None:
                        preview_fallback = (file_path, actual_duration)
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

        if preview_fallback is not None:
            return preview_fallback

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
        final_duration = track.duration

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
                        "Primary YouTube download failed for %s (%s), trying SoundCloud fallback",
                        track.raw_id,
                        primary_exc,
                    )
                    try:
                        file_path, final_duration = (
                            await self._download_via_soundcloud_fallback(
                                track, quality, temp_dir
                            )
                        )
                        used_fallback = True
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
            )
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise
