"""Tests for the aiohttp health endpoints and standalone keep_alive_pinger.py."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

from src.web import create_health_app

ROOT_DIR = Path(__file__).resolve().parent.parent
PINGER_PATH = ROOT_DIR / "keep_alive_pinger.py"


@pytest.mark.asyncio
async def test_health_endpoints_and_pinger_cli() -> None:
    app = create_health_app(mode="webhook")
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host="127.0.0.1", port=0)
    await site.start()

    try:
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        base_url = f"http://127.0.0.1:{port}"

        async with aiohttp.ClientSession() as session:
            for path in ("/", "/health"):
                async with session.get(f"{base_url}{path}") as resp:
                    assert resp.status == 200
                    data = await resp.json()
                    assert data["status"] == "ok"
                    assert data["mode"] == "webhook"

            async with session.head(f"{base_url}/health") as resp:
                assert resp.status == 200

        proc = await asyncio.to_thread(
            subprocess.run,
            [
                sys.executable,
                str(PINGER_PATH),
                "--once",
                "--url",
                base_url,
                "--retries",
                "1",
                "--timeout",
                "5",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 0, proc.stderr
    finally:
        await runner.cleanup()


def test_pinger_fails_cleanly_on_unreachable_url() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            str(PINGER_PATH),
            "--once",
            "--url",
            "http://127.0.0.1:9",
            "--retries",
            "1",
            "--timeout",
            "2",
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode != 0
