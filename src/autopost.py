"""Autopilot Telegram Channel Publisher: posts daily trending tracks & weekly top-5 with zero manual effort."""

from __future__ import annotations

import asyncio
import datetime as dt
import html
import json
import logging
import random
import shutil

from aiogram import Bot
from aiogram.types import (
    BufferedInputFile,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)

from src.config import DEFAULT_BOT_USERNAME, Settings
from src.downloader import Downloader
from src.models import TARGET_QUALITY, Track
from src.music_service import MusicService
from src.storage import Storage

LOGGER = logging.getLogger(__name__)

_KV_LAST_SLOT = "autopost_last_slot"
_KV_RECENT_KEYS = "autopost_recent_keys"


class AutoChannelPublisher:
    """Autonomous scheduler posting fresh audio hits & weekly charts to a public Telegram channel."""

    def __init__(
        self,
        bot: Bot,
        storage: Storage,
        music_service: MusicService,
        downloader: Downloader,
        settings: Settings,
        bot_username: str = "",
    ) -> None:
        self.bot = bot
        self.storage = storage
        self.music_service = music_service
        self.downloader = downloader
        self.settings = settings
        self.bot_username = (bot_username or DEFAULT_BOT_USERNAME).strip().lstrip("@")

    @property
    def enabled(self) -> bool:
        return bool(self.settings.autopost_channel_id)

    async def _get_recent_keys(self) -> list[str]:
        raw = await self.storage.get_kv(_KV_RECENT_KEYS)
        if not raw:
            return []
        try:
            data = json.loads(raw)
            return [str(x) for x in data if x] if isinstance(data, list) else []
        except Exception:  # noqa: BLE001
            return []

    async def _remember_key(self, track_key: str) -> None:
        recent = await self._get_recent_keys()
        if track_key in recent:
            recent.remove(track_key)
        recent.insert(0, track_key)
        await self.storage.set_kv(_KV_RECENT_KEYS, json.dumps(recent[:60]))

    def _build_channel_cta_keyboard(self, track: Track | None = None) -> InlineKeyboardMarkup | None:
        if not self.bot_username:
            return None
        rows: list[list[InlineKeyboardButton]] = []
        if track is not None:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="🎚 Slowed / 8D / Текст",
                        url=f"https://t.me/{self.bot_username}?start=dl_{track.key}",
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton(
                    text="🔎 Найти любую песню",
                    url=f"https://t.me/{self.bot_username}?start=ch_post",
                )
            ]
        )
        return InlineKeyboardMarkup(inline_keyboard=rows)

    async def _publish_audio_post(
        self, channel_id: str, track: Track, badge_title: str
    ) -> bool:
        clean_bot = self.bot_username
        caption = (
            f"{badge_title}\n"
            f"🎵 <b>{html.escape(track.display_name)}</b>"
            + (f"\n\n🎧 @{clean_bot}" if clean_bot else "")
        )
        kb = self._build_channel_cta_keyboard(track)

        cached_fid = await self.storage.get_cached_audio_for_track(track, TARGET_QUALITY)
        if cached_fid:
            await self.bot.send_audio(
                chat_id=channel_id,
                audio=cached_fid,
                title=track.title,
                performer=track.artist,
                duration=track.duration or None,
                caption=caption,
                reply_markup=kb,
            )
            await self._remember_key(track.key)
            return True

        dl = None
        try:
            dl = await self.downloader.download(
                track,
                quality=TARGET_QUALITY,
                fallback_finder=self.music_service.find_non_drm_alternative,
            )
            thumb = (
                BufferedInputFile(dl.thumbnail_bytes, filename="cover.jpg")
                if dl.thumbnail_bytes
                else None
            )
            if dl.audio_bytes is not None:
                audio_input = BufferedInputFile(dl.audio_bytes, filename=dl.filename)
            else:
                assert dl.file_path is not None
                audio_input = FSInputFile(dl.file_path, filename=dl.filename)

            sent = await self.bot.send_audio(
                chat_id=channel_id,
                audio=audio_input,
                title=track.title,
                performer=track.artist,
                duration=dl.duration or None,
                thumbnail=thumb,
                caption=caption,
                reply_markup=kb,
            )
            if getattr(sent, "audio", None):
                await self.storage.save_cached_audio(
                    track_key=track.key,
                    quality=TARGET_QUALITY,
                    file_id=sent.audio.file_id,
                    file_size=dl.file_size,
                    track=track,
                )
            await self._remember_key(track.key)
            return True
        finally:
            if dl is not None and dl.temp_dir is not None:
                shutil.rmtree(dl.temp_dir, ignore_errors=True)

    async def publish_weekly_top(self, channel_id: str) -> bool:
        """Publish a clickable Top-5 weekly hits digest to the channel."""
        top_pairs = await self.storage.get_admin_top_tracks(hours=168, limit=5)
        tracks = [tr for tr, _cnt in top_pairs]
        if len(tracks) < 3:
            tracks = (await self.music_service.get_charts(kind="top", genre_slug="all", limit=5))[:5]
        if not tracks:
            return False

        lines = ["🏆 <b>Топ-5 треков недели</b>\n"]
        rows: list[list[InlineKeyboardButton]] = []
        for idx, tr in enumerate(tracks[:5], start=1):
            lines.append(f"{idx}. <b>{html.escape(tr.display_name)}</b>")
            if self.bot_username:
                rows.append(
                    [
                        InlineKeyboardButton(
                            text=f"⬇️ {idx}. {tr.title[:32]}",
                            url=f"https://t.me/{self.bot_username}?start=dl_{tr.key}",
                        )
                    ]
                )
        if self.bot_username:
            lines.append(f"\n🎧 Найти любую песню: @{self.bot_username}")
            rows.append(
                [
                    InlineKeyboardButton(
                        text="🌊 Открыть Мою Волну",
                        url=f"https://t.me/{self.bot_username}?start=ch_top",
                    )
                ]
            )
        kb = InlineKeyboardMarkup(inline_keyboard=rows) if rows else None
        await self.bot.send_message(
            chat_id=channel_id,
            text="\n".join(lines),
            reply_markup=kb,
        )
        return True

    async def publish_once(self, slot_kind: str = "trending") -> bool:
        """Publish a single autopilot post (trending hit, evening vibe, or weekly top-5)."""
        channel_id = self.settings.autopost_channel_id
        if not channel_id:
            return False

        if slot_kind == "weekly_top":
            return await self.publish_weekly_top(channel_id)

        recent = set(await self._get_recent_keys())
        if slot_kind == "mood":
            mood = random.choice(("drive", "chill", "party"))
            label, pool = await self.music_service.build_mood_mix(mood, limit=16)
            badge = f"🎭 Подборка вечера · {label}"
        else:
            pool = await self.music_service.get_charts(
                kind="trending", genre_slug="all", limit=20
            )
            badge = "🔥 Трек дня · В тренде"

        fresh = [
            t
            for t in pool
            if t.key not in recent and 60 <= (t.duration or 180) <= 480
        ]
        chosen = fresh[0] if fresh else (pool[0] if pool else None)
        if chosen is None:
            return False

        return await self._publish_audio_post(channel_id, chosen, badge)

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        """Background loop checking every 15 minutes whether a scheduled slot is due."""
        if not self.enabled:
            return
        hours = self.settings.autopost_hours_utc or (9, 16)
        LOGGER.info(
            "AutoChannelPublisher active for %s (UTC hours: %s)",
            self.settings.autopost_channel_id,
            hours,
        )
        while not stop_event.is_set():
            try:
                now = dt.datetime.now(dt.timezone.utc)
                if now.hour in hours:
                    slot_id = f"{now.strftime('%Y-%m-%d')}-{now.hour:02d}"
                    last_slot = await self.storage.get_kv(_KV_LAST_SLOT)
                    if last_slot != slot_id:
                        if now.weekday() == 6 and now.hour == max(hours):
                            kind = "weekly_top"
                        elif now.hour == min(hours):
                            kind = "trending"
                        else:
                            kind = "mood"
                        ok = await self.publish_once(slot_kind=kind)
                        if ok:
                            await self.storage.set_kv(_KV_LAST_SLOT, slot_id)
                            LOGGER.info("Autopost published (%s) for slot %s", kind, slot_id)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("AutoChannelPublisher tick failed: %s", exc)

            try:
                await asyncio.wait_for(stop_event.wait(), timeout=900.0)
                break
            except asyncio.TimeoutError:
                continue
