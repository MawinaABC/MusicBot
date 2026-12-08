#!/usr/bin/env python3
"""Standalone Render wake-up pinger (stdlib only).

Sends a GET request to the bot's /health endpoint every 10 minutes (600s)
to prevent Render free-tier sleep, or runs once via --once (e.g. GitHub Actions).
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse


LOGGER = logging.getLogger("keep_alive_pinger")
_STOP_REQUESTED = False


def _handle_signal(signum: int, _frame: object) -> None:
    global _STOP_REQUESTED
    _STOP_REQUESTED = True
    LOGGER.info("Received signal %s, stopping pinger...", signum)


def _load_dotenv_simple(env_path: Path) -> None:
    """Minimal .env loader using stdlib only."""
    if not env_path.is_file():
        return
    try:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val
    except OSError:
        pass


def normalize_health_url(raw_url: str, path: str = "/health") -> str:
    """Normalize a Render service URL to its health endpoint without duplicating /health."""
    url = raw_url.strip()
    if not url:
        raise ValueError("URL cannot be empty.")
    if not url.lower().startswith(("http://", "https://")):
        url = f"https://{url}"

    parsed = urlparse(url)
    if not parsed.netloc:
        raise ValueError(f"Invalid URL: {raw_url}")

    clean_path = parsed.path.rstrip("/")
    if not clean_path:
        suffix = "/" + path.lstrip("/") if path else ""
        return f"{parsed.scheme}://{parsed.netloc}{suffix}"
    return f"{parsed.scheme}://{parsed.netloc}{clean_path}"


def ping_once(url: str, timeout: int, retries: int) -> bool:
    """Ping the target URL with exponential-style backoff on failure."""
    headers = {
        "User-Agent": "MusicBot-KeepAlive/1.0",
        "Accept": "application/json, text/plain, */*",
    }
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, headers=headers, method="GET")
        started = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                elapsed_ms = int((time.monotonic() - started) * 1000)
                status = getattr(resp, "status", 200)
                body = resp.read(256).decode("utf-8", errors="replace").strip()
                if 200 <= status < 300:
                    LOGGER.info("OK %s -> HTTP %s (%d ms) %s", url, status, elapsed_ms, body)
                    return True
                LOGGER.warning("Unexpected HTTP %s from %s (%d ms)", status, url, elapsed_ms)
        except urllib.error.HTTPError as exc:
            LOGGER.warning("Attempt %d/%d HTTP error %s for %s", attempt, retries, exc.code, url)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            LOGGER.warning("Attempt %d/%d network error for %s: %s", attempt, retries, url, exc)

        if attempt < retries and not _STOP_REQUESTED:
            delay = min(5 * attempt, 15)
            LOGGER.info("Retrying in %d seconds...", delay)
            time.sleep(delay)

    return False


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Wake-up pinger for MusicBot on Render (every 10 minutes by default)."
    )
    parser.add_argument(
        "--url",
        default=None,
        help="Base URL of the Render service (or set RENDER_APP_URL / RENDER_EXTERNAL_URL / KEEP_ALIVE_URL).",
    )
    parser.add_argument(
        "--path",
        default="/health",
        help="Health check path (default: /health).",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=600,
        help="Ping interval in seconds (default: 600 = 10 minutes).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=60,
        help="HTTP request timeout in seconds (default: 60).",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=3,
        help="Number of retries per ping cycle (default: 3).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Send a single ping and exit (0 on success, 1 on failure).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    _load_dotenv_simple(Path(__file__).resolve().parent / ".env")
    args = parse_args(argv)

    raw_url = (
        args.url
        or os.getenv("RENDER_APP_URL")
        or os.getenv("RENDER_EXTERNAL_URL")
        or os.getenv("KEEP_ALIVE_URL")
        or ""
    ).strip()

    if not raw_url:
        LOGGER.error(
            "Target URL is not set. Pass --url https://your-app.onrender.com "
            "or set RENDER_APP_URL in environment / .env."
        )
        return 2

    try:
        target_url = normalize_health_url(raw_url, args.path)
    except ValueError as exc:
        LOGGER.error("%s", exc)
        return 2
    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    if args.once:
        ok = ping_once(target_url, timeout=max(1, args.timeout), retries=max(1, args.retries))
        return 0 if ok else 1

    interval = max(10, args.interval)
    LOGGER.info("Starting keep-alive pinger for %s every %d seconds", target_url, interval)

    while not _STOP_REQUESTED:
        ping_once(target_url, timeout=max(1, args.timeout), retries=max(1, args.retries))
        # Sleep in 1s chunks so Ctrl+C / SIGTERM exits promptly.
        for _ in range(interval):
            if _STOP_REQUESTED:
                break
            time.sleep(1)

    LOGGER.info("Keep-alive pinger stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
