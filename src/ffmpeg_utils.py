"""FFmpeg discovery and Telegram thumbnail conversion utilities."""

from __future__ import annotations

import asyncio
import logging
import shutil
import threading
from pathlib import Path

LOGGER = logging.getLogger(__name__)

_FFMPEG_LOCK = threading.Lock()
_FFMPEG_DIR: str | None = None


def ensure_ffmpeg() -> str:
    """Return directory containing ffmpeg/ffprobe binaries.

    Uses system ffmpeg if installed (e.g. Docker/Render), otherwise initializes
    static-ffmpeg on demand (e.g. local Windows without global ffmpeg).
    """
    global _FFMPEG_DIR
    if _FFMPEG_DIR is not None:
        return _FFMPEG_DIR

    with _FFMPEG_LOCK:
        if _FFMPEG_DIR is not None:
            return _FFMPEG_DIR

        system_ffmpeg = shutil.which("ffmpeg")
        if system_ffmpeg:
            _FFMPEG_DIR = str(Path(system_ffmpeg).resolve().parent)
            LOGGER.info("Using system ffmpeg at %s", _FFMPEG_DIR)
            return _FFMPEG_DIR

        import static_ffmpeg

        static_ffmpeg.add_paths()
        bundled = shutil.which("ffmpeg")
        if not bundled:
            raise RuntimeError("Neither system ffmpeg nor static-ffmpeg is available.")
        _FFMPEG_DIR = str(Path(bundled).resolve().parent)
        LOGGER.info("Using static-ffmpeg at %s", _FFMPEG_DIR)
        return _FFMPEG_DIR


async def prepare_telegram_thumbnail(image_bytes: bytes) -> bytes | None:
    """Convert arbitrary cover art (e.g. WebP) into a <=320x320 JPEG <=200 KB."""
    if not image_bytes:
        return None
    try:
        ffmpeg_dir = ensure_ffmpeg()
        ffmpeg_bin = str(Path(ffmpeg_dir) / "ffmpeg")
        if not Path(ffmpeg_bin).exists():
            ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"

        proc = await asyncio.create_subprocess_exec(
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            "pipe:0",
            "-vf",
            "scale=320:320:force_original_aspect_ratio=decrease",
            "-frames:v",
            "1",
            "-q:v",
            "4",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _stderr = await asyncio.wait_for(
            proc.communicate(input=image_bytes), timeout=15
        )
        if proc.returncode == 0 and stdout and len(stdout) <= 200_000:
            return stdout
    except Exception as exc:  # noqa: BLE001
        LOGGER.debug("Thumbnail conversion skipped: %s", exc)
    return None


async def get_audio_duration(file_path: Path) -> int:
    """Return rounded audio duration in seconds via ffprobe, or 0 on error."""
    try:
        ffmpeg_dir = Path(ensure_ffmpeg())
        ffprobe_bin = ffmpeg_dir / (
            "ffprobe.exe" if (ffmpeg_dir / "ffprobe.exe").exists() else "ffprobe"
        )
        if not ffprobe_bin.exists():
            ffprobe_bin = Path(shutil.which("ffprobe") or "ffprobe")

        proc = await asyncio.create_subprocess_exec(
            str(ffprobe_bin),
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(file_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
        if proc.returncode == 0 and stdout:
            return max(0, int(round(float(stdout.decode("utf-8").strip()))))
    except Exception as exc:  # noqa: BLE001
        LOGGER.debug("ffprobe duration check skipped for %s: %s", file_path, exc)
    return 0


async def transcode_mp3(
    input_path: Path,
    output_path: Path,
    quality: int,
    title: str,
    artist: str,
) -> Path:
    """Re-encode an audio file to MP3 at the requested CBR bitrate with ID3 tags."""
    ffmpeg_dir = ensure_ffmpeg()
    ffmpeg_bin = str(
        Path(ffmpeg_dir)
        / ("ffmpeg.exe" if (Path(ffmpeg_dir) / "ffmpeg.exe").exists() else "ffmpeg")
    )
    if not Path(ffmpeg_bin).exists():
        ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"

    proc = await asyncio.create_subprocess_exec(
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(input_path),
        "-vn",
        "-c:a",
        "libmp3lame",
        "-b:a",
        f"{quality}k",
        "-metadata",
        f"title={title}",
        "-metadata",
        f"artist={artist}",
        str(output_path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=120)
    if proc.returncode != 0 or not output_path.is_file():
        err_msg = stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"FFmpeg transcode failed: {err_msg}")
    return output_path
