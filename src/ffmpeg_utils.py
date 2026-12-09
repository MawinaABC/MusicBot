"""FFmpeg discovery and Telegram thumbnail conversion utilities."""

from __future__ import annotations

import asyncio
import io
import logging
import shutil
import struct
import threading
from pathlib import Path

from mutagen.id3 import ID3, ID3NoHeaderError, TIT2, TPE1
from mutagen.mp3 import MP3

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


def is_telegram_ready_jpeg(data: bytes) -> bool:
    """Return True if bytes are already a <=320x320 JPEG <=200 KB (no ffmpeg needed)."""
    if not data or len(data) > 200_000 or data[:2] != b"\xff\xd8":
        return False

    pos = 2
    n = len(data)
    while pos + 4 <= n:
        if data[pos] != 0xFF:
            pos += 1
            continue
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = data[pos]
        pos += 1

        # Standalone markers (RST0-7, SOI, EOI, TEM)
        if marker in (0x00, 0x01, 0xD8, 0xD9) or (0xD0 <= marker <= 0xD7):
            continue
        if marker == 0xDA:  # Start of Scan
            break
        if pos + 2 > n:
            break
        seg_len = struct.unpack(">H", data[pos : pos + 2])[0]
        if seg_len < 2 or pos + seg_len > n:
            break

        # SOF0..SOF15 (excluding DHT=0xC4, JPG=0xC8, DAC=0xCC)
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            if pos + 7 <= n:
                height, width = struct.unpack(">HH", data[pos + 3 : pos + 7])
                return 1 <= width <= 320 and 1 <= height <= 320
            return False

        pos += seg_len
    return False


def inspect_mp3_bytes(data: bytes) -> tuple[int, int]:
    """Return (duration_sec, bitrate_kbps) for MP3 bytes in <1ms using mutagen."""
    if not data:
        return 0, 0
    try:
        info = MP3(io.BytesIO(data)).info
        duration = max(0, int(round(getattr(info, "length", 0) or 0)))
        bitrate_bps = int(getattr(info, "bitrate", 0) or 0)
        return duration, max(0, bitrate_bps // 1000)
    except Exception:  # noqa: BLE001
        return 0, 0


def tag_mp3_bytes(data: bytes, title: str, artist: str) -> bytes:
    """Write ID3v2.3 TIT2/TPE1 tags into MP3 bytes in memory (~2ms, zero disk I/O)."""
    if not data:
        return data
    try:
        buf = io.BytesIO(data)
        try:
            tags = ID3(buf)
        except ID3NoHeaderError:
            tags = ID3()
        tags.delall("TIT2")
        tags.delall("TPE1")
        tags.add(TIT2(encoding=3, text=title))
        tags.add(TPE1(encoding=3, text=artist))

        buf.seek(0)
        tags.save(buf, v2_version=3)
        return buf.getvalue()
    except Exception as exc:  # noqa: BLE001
        LOGGER.debug("In-memory ID3 tagging skipped: %s", exc)
        return data


async def prepare_telegram_thumbnail(image_bytes: bytes) -> bytes | None:
    """Convert arbitrary cover art (e.g. WebP) into a <=320x320 JPEG <=200 KB."""
    if not image_bytes:
        return None
    if is_telegram_ready_jpeg(image_bytes):
        return image_bytes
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


async def transcode_mp3_bytes(
    data: bytes,
    quality: int,
    title: str,
    artist: str,
) -> bytes:
    """Fast-transcode MP3 bytes via ffmpeg pipe:0 -> pipe:1 with compression_level 9."""
    ffmpeg_dir = ensure_ffmpeg()
    ffmpeg_bin = str(
        Path(ffmpeg_dir)
        / ("ffmpeg.exe" if (Path(ffmpeg_dir) / "ffmpeg.exe").exists() else "ffmpeg")
    )
    if not Path(ffmpeg_bin).exists():
        ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"

    proc = await asyncio.create_subprocess_exec(
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        "pipe:0",
        "-vn",
        "-c:a",
        "libmp3lame",
        "-b:a",
        f"{quality}k",
        "-compression_level",
        "9",
        "-f",
        "mp3",
        "pipe:1",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(proc.communicate(input=data), timeout=120)
    if proc.returncode != 0 or not stdout:
        err_msg = stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"FFmpeg piped transcode failed: {err_msg}")
    return tag_mp3_bytes(stdout, title=title, artist=artist)
