"""Audio FX Studio: Slowed+Reverb, Sped Up, Bass, 8D, Karaoke, Concert, Lo-Fi, Car, Voice, Video Note & Trim."""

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
    communicate_with_timeout,
    get_audio_duration,
    get_ffmpeg_bin,
    tag_audio_file,
)
from src.models import FX_PRESETS, TARGET_QUALITY, Track, sanitize_filename

LOGGER = logging.getLogger(__name__)

_FX_FILTERS: dict[str, str] = {
    "slowed": "asetrate=44100*0.84,aresample=44100,aecho=0.8:0.88:60:0.4",
    "nightcore": "asetrate=44100*1.20,aresample=44100",
    "bass": "equalizer=f=60:width_type=h:width=80:g=7,equalizer=f=120:width_type=h:width=100:g=4,alimiter=limit=0.95",
    "8d": "apulsator=hz=0.125:amount=0.85,aecho=0.8:0.85:40:0.25",
    "vocal_remove": "stereotools=mlev=0.015625:slev=1.0,equalizer=f=80:width_type=h:width=90:g=4,alimiter=limit=0.95",
    "concert": "extrastereo=m=1.45,aecho=0.8:0.88:55|110:0.35|0.25,equalizer=f=100:width_type=h:width=120:g=3,alimiter=limit=0.95",
    "lofi": "asetrate=44100*0.96,aresample=44100,lowpass=f=4200,highpass=f=90,equalizer=f=220:width_type=h:width=180:g=3,aecho=0.85:0.8:30:0.18",
    "car": "equalizer=f=55:width_type=h:width=65:g=6,equalizer=f=110:width_type=h:width=90:g=3.5,equalizer=f=8000:width_type=h:width=3000:g=2.5,dynaudnorm=f=150:g=15,alimiter=limit=0.95",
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
    is_video_note: bool = False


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
    """Single-pass FFmpeg audio effects engine guarded by Semaphore(1) for low-CPU servers."""

    def __init__(self, downloader: Downloader) -> None:
        self.downloader = downloader
        self._fx_semaphore = asyncio.Semaphore(1)

    async def extract_audio_from_media(
        self,
        src_path: Path,
        title: str = "Аудио из видео",
        artist: str = "Извлечённый звук",
    ) -> FxResult:
        """Extract clean 320k MP3 audio from an uploaded video, video note, or voice message."""
        out_dir = Path(tempfile.mkdtemp(prefix="musicbot_extract_"))
        try:
            ffmpeg_bin = get_ffmpeg_bin()
            safe_stem = sanitize_filename(title or "audio_extract")
            out_path = out_dir / f"{safe_stem}.mp3"

            cmd = [
                ffmpeg_bin,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(src_path),
                "-vn",
                "-c:a",
                "libmp3lame",
                "-b:a",
                f"{TARGET_QUALITY}k",
                "-compression_level",
                "9",
                str(out_path),
            ]
            async with self._fx_semaphore:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                _out, stderr = await communicate_with_timeout(proc, timeout=120)

            if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size < 1024:
                err = stderr.decode("utf-8", errors="replace").strip()
                LOGGER.warning("Media audio extraction failed: %s", err)
                raise DownloadError("В этом видео нет звуковой дорожки или не удалось её извлечь.")

            await asyncio.to_thread(tag_audio_file, out_path, title, artist, None, None)
            duration = await get_audio_duration(out_path)
            return FxResult(
                file_path=out_path,
                filename=out_path.name,
                title=title,
                artist=artist,
                duration=duration,
                file_size=out_path.stat().st_size,
                is_voice=False,
                fx_key="extract",
                fx_label="Из видео",
                thumbnail_bytes=None,
                temp_dir=out_dir,
            )
        except Exception:
            shutil.rmtree(out_dir, ignore_errors=True)
            raise

    async def process_file(
        self,
        src_path: Path,
        out_dir: Path,
        track: Track,
        fx_preset: str,
        thumbnail_bytes: bytes | None = None,
        trim_range: tuple[int, int] | None = None,
    ) -> FxResult:
        """Apply an FX preset, video note render, or trim to a local audio file."""
        ffmpeg_bin = get_ffmpeg_bin()
        is_voice = fx_preset == "voice"
        is_video_note = fx_preset == "circle"
        safe_stem = sanitize_filename(f"{track.artist} - {track.title}")

        cmd: list[str] = [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
        ]

        if is_video_note:
            src_dur = track.duration or await get_audio_duration(src_path)
            if src_dur > 40:
                start_s = max(0, (src_dur // 2) - 15)
                clip_len = min(30, max(5, src_dur - start_s))
            else:
                start_s = 0
                clip_len = max(3, min(30, src_dur or 30))

            fade_dur = min(1.0, clip_len / 6.0)
            fade_out_st = max(0.0, clip_len - fade_dur)
            af = f"afade=t=in:st=0:d={fade_dur:.2f},afade=t=out:st={fade_out_st:.2f}:d={fade_dur:.2f}"

            fx_label = "Видеокружочек"
            fx_key = "circle"
            out_path = out_dir / f"{safe_stem}_circle.mp4"

            cover_path = out_dir / "_cover.jpg"
            has_cover = bool(thumbnail_bytes and len(thumbnail_bytes) > 64)
            if has_cover and thumbnail_bytes is not None:
                await asyncio.to_thread(cover_path.write_bytes, thumbnail_bytes)
                cmd.extend(["-loop", "1", "-framerate", "1", "-i", str(cover_path)])
            else:
                cmd.extend(["-f", "lavfi", "-i", f"color=c=0x161822:s=360x360:r=1:d={clip_len}"])

            cmd.extend(
                [
                    "-ss",
                    str(start_s),
                    "-t",
                    str(clip_len),
                    "-i",
                    str(src_path),
                    "-vf",
                    "scale=360:360:force_original_aspect_ratio=increase,crop=360:360,format=yuv420p",
                    "-af",
                    af,
                    "-c:v",
                    "libx264",
                    "-tune",
                    "stillimage",
                    "-preset",
                    "ultrafast",
                    "-r",
                    "1",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "128k",
                    "-shortest",
                    "-movflags",
                    "+faststart",
                    str(out_path),
                ]
            )
        elif fx_preset in {"trim30", "trimmid", "trim"}:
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
            fx_label = f"Фрагмент {start_s // 60}:{start_s % 60:02d}–{end_s // 60}:{end_s % 60:02d}"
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
                    f"{TARGET_QUALITY}k",
                    "-compression_level",
                    "9",
                    str(out_path),
                ]
            )
        elif is_voice:
            fx_label = "Голосовое"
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
                raise DownloadError("Неизвестный эффект.")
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
                    f"{TARGET_QUALITY}k",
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
        _out, stderr = await communicate_with_timeout(proc, timeout=120)
        if proc.returncode != 0 or not out_path.is_file():
            err = stderr.decode("utf-8", errors="replace").strip()
            LOGGER.warning("Audio FX processing failed (%s): %s", fx_preset, err)
            raise DownloadError("Не удалось обработать трек.")

        fx_title = f"{track.title} ({fx_label})"
        if not is_voice and not is_video_note:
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
            is_video_note=is_video_note,
        )

    async def render_track_fx(
        self,
        track: Track,
        fx_preset: str,
        trim_range: tuple[int, int] | None = None,
        fallback_finder=None,
    ) -> FxResult:
        """Render requested FX under Semaphore(1), reusing recent RAM audio when available (0ms)."""
        out_dir = Path(tempfile.mkdtemp(prefix="musicbot_fx_"))
        dl = None
        try:
            recent = self.downloader.get_recent_audio(track.key)
            if recent is not None:
                raw_bytes, suffix, thumb = recent
                src_path = out_dir / f"_src{suffix or '.mp3'}"
                await asyncio.to_thread(src_path.write_bytes, raw_bytes)
                thumbnail_bytes = thumb
            else:
                dl = await self.downloader.download(
                    track, quality=TARGET_QUALITY, fallback_finder=fallback_finder
                )
                thumbnail_bytes = dl.thumbnail_bytes
                if dl.file_path is not None:
                    src_path = dl.file_path
                else:
                    assert dl.audio_bytes is not None
                    src_path = out_dir / "_src.mp3"
                    await asyncio.to_thread(src_path.write_bytes, dl.audio_bytes)

            async with self._fx_semaphore:
                result = await self.process_file(
                    src_path=src_path,
                    out_dir=out_dir,
                    track=track,
                    fx_preset=fx_preset,
                    thumbnail_bytes=thumbnail_bytes,
                    trim_range=trim_range,
                )
            # Remove temporary source copy if created inside out_dir
            if recent is not None or (dl is not None and dl.file_path is None):
                src_path.unlink(missing_ok=True)
            return result
        except Exception:
            shutil.rmtree(out_dir, ignore_errors=True)
            raise
        finally:
            if dl is not None and dl.temp_dir is not None:
                shutil.rmtree(dl.temp_dir, ignore_errors=True)
