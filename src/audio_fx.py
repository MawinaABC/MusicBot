"""Audio FX Studio: Slowed+Reverb, Nightcore, Bass Boost, 8D, Voice OGG, and Ringtone Trim."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from src.downloader import Downloader, DownloadError
from src.ffmpeg_utils import (
    get_audio_duration,
    get_ffmpeg_bin,
    tag_audio_file,
)
from src.models import FX_PRESETS, Track, sanitize_filename

LOGGER = logging.getLogger(__name__)

_FX_FILTERS: dict[str, str] = {
    "slowed": "asetrate=44100*0.84,aresample=44100,aecho=0.8:0.88:60:0.4",
    "nightcore": "asetrate=44100*1.20,aresample=44100",
    "bass": "equalizer=f=60:width_type=h:width=80:g=7,equalizer=f=120:width_type=h:width=100:g=4,alimiter=limit=0.95",
    "8d": "apulsator=hz=0.125:amount=0.85,aecho=0.8:0.85:40:0.25",
}

_TIME_TOKEN_RE = re.compile(r"^(?:(\d{1,2}):)?(\d{1,2})(?::(\d{2}))?$")


@dataclass(frozen=True, slots=True)
class FxResult:
    file_path: Path
    filename: str
    title: str
    artist: str
    duration: int
    file_size: int
    is_voice: bool
    fx_key: str
    fx_label: str
    thumbnail_bytes: bytes | None
    temp_dir: Path


def _parse_single_timestamp(token: str) -> int | None:
    s = token.strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    parts = s.split(":")
    if len(parts) == 2 and all(p.isdigit() for p in parts):
        return int(parts[0]) * 60 + int(parts[1])
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    return None


def parse_trim_range(text: str, max_duration: int = 0) -> tuple[int, int] | None:
    """Parse user trim interval like '0:30-1:00', '30 60', '1:15 - 1:45'."""
    cleaned = text.strip()
    parts = re.split(r"\s*(?:[-—–]|\.\.|\s+)\s*", cleaned)
    parts = [p for p in parts if p]
    if len(parts) != 2:
        return None
    start = _parse_single_timestamp(parts[0])
    end = _parse_single_timestamp(parts[1])
    if start is None or end is None:
        return None
    if start < 0 or end <= start:
        return None
    if max_duration > 0:
        if start >= max_duration:
            return None
        end = min(end, max_duration)
    if end - start < 3:
        return None
    return start, end


class AudioFxProcessor:
    """Single-pass FFmpeg audio effects engine guarded by Semaphore(1) for Render 0.1 vCPU."""

    def __init__(self, downloader: Downloader) -> None:
        self.downloader = downloader
        self._fx_semaphore = asyncio.Semaphore(1)

    async def process_file(
        self,
        src_path: Path,
        out_dir: Path,
        track: Track,
        fx_preset: str,
        thumbnail_bytes: bytes | None = None,
        trim_range: tuple[int, int] | None = None,
    ) -> FxResult:
        """Apply an FX preset or trim to an already-downloaded local audio file."""
        ffmpeg_bin = get_ffmpeg_bin()
        is_voice = fx_preset == "voice"
        safe_stem = sanitize_filename(f"{track.artist} - {track.title}")

        cmd: list[str] = [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
        ]

        if fx_preset in {"trim30", "trimmid", "trim"}:
            src_dur = track.duration or await get_audio_duration(src_path)
            if fx_preset == "trim30":
                start_s, end_s = 0, min(30, src_dur) if src_dur > 5 else 30
            elif fx_preset == "trimmid":
                if src_dur > 40:
                    start_s = max(0, (src_dur // 2) - 15)
                    end_s = min(src_dur, start_s + 30)
                else:
                    start_s, end_s = 0, max(5, min(30, src_dur or 30))
            else:
                if trim_range is None:
                    raise DownloadError("Не указан интервал обрезки.")
                start_s, end_s = trim_range

            clip_len = max(3, end_s - start_s)
            fade_dur = min(1.0, clip_len / 6.0)
            fade_out_st = max(0.0, clip_len - fade_dur)
            af = f"afade=t=in:st=0:d={fade_dur:.2f},afade=t=out:st={fade_out_st:.2f}:d={fade_dur:.2f}"
            fx_label = f"Clip {start_s // 60}:{start_s % 60:02d}–{end_s // 60}:{end_s % 60:02d}"
            fx_key = f"trim_{start_s}_{end_s}"
            out_path = out_dir / f"{safe_stem} ({fx_key}).mp3"
            cmd.extend(
                [
                    "-ss",
                    str(start_s),
                    "-t",
                    str(clip_len),
                    "-i",
                    str(src_path),
                    "-vn",
                    "-af",
                    af,
                    "-c:a",
                    "libmp3lame",
                    "-b:a",
                    "192k",
                    "-compression_level",
                    "9",
                    str(out_path),
                ]
            )
        elif is_voice:
            fx_label = "Voice OGG"
            fx_key = "voice"
            out_path = out_dir / f"{safe_stem}.ogg"
            cmd.extend(
                [
                    "-i",
                    str(src_path),
                    "-vn",
                    "-c:a",
                    "libopus",
                    "-b:a",
                    "64k",
                    "-vbr",
                    "on",
                    "-application",
                    "audio",
                    str(out_path),
                ]
            )
        else:
            af_expr = _FX_FILTERS.get(fx_preset)
            if not af_expr:
                raise DownloadError(f"Неизвестный эффект: {fx_preset}")
            _btn, fx_label = FX_PRESETS.get(fx_preset, (fx_preset, fx_preset))
            fx_key = fx_preset
            out_path = out_dir / f"{safe_stem} ({fx_label}).mp3"
            cmd.extend(
                [
                    "-i",
                    str(src_path),
                    "-vn",
                    "-af",
                    af_expr,
                    "-c:a",
                    "libmp3lame",
                    "-b:a",
                    "192k",
                    "-compression_level",
                    "9",
                    str(out_path),
                ]
            )

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _out, stderr = await asyncio.wait_for(proc.communicate(), timeout=120)
        if proc.returncode != 0 or not out_path.is_file():
            err = stderr.decode("utf-8", errors="replace").strip()
            raise DownloadError(f"FFmpeg FX error: {err}")

        fx_title = f"{track.title} ({fx_label})"
        if not is_voice:
            await asyncio.to_thread(
                tag_audio_file,
                out_path,
                fx_title,
                track.artist,
                track.album,
                thumbnail_bytes,
            )

        duration = await get_audio_duration(out_path)
        file_size = out_path.stat().st_size

        return FxResult(
            file_path=out_path,
            filename=out_path.name,
            title=fx_title,
            artist=track.artist,
            duration=duration,
            file_size=file_size,
            is_voice=is_voice,
            fx_key=fx_key,
            fx_label=fx_label,
            thumbnail_bytes=thumbnail_bytes,
            temp_dir=out_dir,
        )

    async def render_track_fx(
        self,
        track: Track,
        fx_preset: str,
        trim_range: tuple[int, int] | None = None,
        fallback_finder=None,
    ) -> FxResult:
        """Download track source and render requested FX under Semaphore(1)."""
        dl = await self.downloader.download(
            track, quality=192, fallback_finder=fallback_finder
        )
        out_dir = Path(tempfile.mkdtemp(prefix="musicbot_fx_"))
        try:
            assert dl.file_path is not None
            async with self._fx_semaphore:
                return await self.process_file(
                    src_path=dl.file_path,
                    out_dir=out_dir,
                    track=track,
                    fx_preset=fx_preset,
                    thumbnail_bytes=dl.thumbnail_bytes,
                    trim_range=trim_range,
                )
        except Exception:
            shutil.rmtree(out_dir, ignore_errors=True)
            raise
        finally:
            if dl.temp_dir is not None:
                shutil.rmtree(dl.temp_dir, ignore_errors=True)
