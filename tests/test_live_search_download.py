"""Live integration tests for SoundCloud search and fast native download."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from src.config import Settings
from src.downloader import Downloader
from src.ffmpeg_utils import ensure_ffmpeg
from src.music_service import MusicService
from src.storage import Storage


def _ffprobe_audio_info(file_path: Path) -> tuple[str, int]:
    ffmpeg_dir = Path(ensure_ffmpeg())
    ffprobe_bin = ffmpeg_dir / (
        "ffprobe.exe" if (ffmpeg_dir / "ffprobe.exe").exists() else "ffprobe"
    )
    if not ffprobe_bin.exists():
        ffprobe_bin = Path(shutil.which("ffprobe") or "ffprobe")

    proc = subprocess.run(
        [
            str(ffprobe_bin),
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_streams",
            "-show_format",
            str(file_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc.stdout)
    codec = data["streams"][0]["codec_name"]
    bit_rate = int(data["format"].get("bit_rate") or 0)
    return codec, bit_rate


@pytest.mark.asyncio
async def test_live_soundcloud_search_and_download(tmp_path: Path) -> None:
    settings = Settings(
        bot_token="test:token",
        bot_mode="polling",
        effective_mode="polling",
        webhook_url=None,
        webhook_secret="secret",
        webhook_path="/webhook/test",
        host="127.0.0.1",
        port=10000,
        default_quality=192,
        max_duration_sec=900,
        max_file_size_mb=48,
        search_limit=10,
        page_size=6,
        db_path=tmp_path / "live.db",
        proxy_url=None,
        cookies_file=None,
        keep_alive_enabled=False,
        keep_alive_interval_sec=600,
        keep_alive_url=None,
        enable_health_server=False,
    )

    storage = Storage(settings.db_path)
    await storage.init()
    service = MusicService(storage=storage)
    downloader = Downloader(settings=settings, soundcloud=service.soundcloud)

    try:
        # 1. Search by title only, artist only, and "[title] [artist]" on SoundCloud
        for query in ("Кукушка", "Кино", "Кукушка Кино", "Stress Relief late night drive home"):
            tracks, provider = await service.search(query, limit=5)
            assert tracks, f"Expected SoundCloud tracks for query {query!r}"
            assert provider == "soundcloud"

        # 2. Download Stress Relief - late night drive home at 128 kbps and 320 kbps
        matches, _ = await service.search("Stress Relief late night drive home", limit=5)
        assert matches
        target = matches[0]

        res_128 = await downloader.download(target, quality=128)
        try:
            assert res_128.file_path is not None and res_128.file_path.exists()
            assert res_128.file_size > 100_000
            codec_128, _br_128 = _ffprobe_audio_info(res_128.file_path)
            assert codec_128 in {"aac", "mp3"}
            if res_128.thumbnail_bytes is not None:
                assert res_128.thumbnail_bytes.startswith(b"\xff\xd8")
            temp_128 = res_128.temp_dir
        finally:
            if res_128.temp_dir is not None:
                shutil.rmtree(res_128.temp_dir, ignore_errors=True)
        assert temp_128 is not None and not temp_128.exists()

        res_320 = await downloader.download(target, quality=320)
        try:
            assert res_320.file_path is not None and res_320.file_path.exists()
            assert res_320.file_size > 100_000
            codec_320, _br_320 = _ffprobe_audio_info(res_320.file_path)
            assert codec_320 in {"aac", "mp3"}
            temp_320 = res_320.temp_dir
        finally:
            if res_320.temp_dir is not None:
                shutil.rmtree(res_320.temp_dir, ignore_errors=True)
        assert temp_320 is not None and not temp_320.exists()
    finally:
        await downloader.http_client.close()
        await storage.close()
