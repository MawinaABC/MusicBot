"""Autopilot Telegram Channel Publisher: posts curated Spotify hits (NMF+) & weekly top-5."""

from __future__ import annotations

import asyncio
import datetime as dt
import html
import json
import logging
import shutil
from typing import Any

from aiogram import Bot
from aiogram.types import (
    BufferedInputFile,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)

from src.config import DEFAULT_BOT_USERNAME, Settings
from src.curated_charts import (
    DEFAULT_AUTOPOST_PLAYLISTS,
    CuratedChartsService,
    CuratedPlaylistSpec,
    canonical_artist_key,
    canonical_song_fingerprint,
    extract_spotify_playlist_id,
    filter_quality_sc_tracks,
    make_playlist_spec,
)
from src.downloader import Downloader
from src.models import TARGET_QUALITY, Track
from src.music_service import MusicService
from src.storage import Storage

LOGGER = logging.getLogger(__name__)

_KV_LAST_SLOT = "autopost_last_slot"
_KV_RECENT_KEYS = "autopost_recent_keys"
_KV_RECENT_FPS = "autopost_recent_fps"
_KV_RECENT_ARTISTS = "autopost_recent_artists"
_KV_SKIPPED_KEYS = "autopost_skipped_keys"
_KV_CUSTOM_PLAYLISTS = "autopost_playlists"

_MAX_RECENT_ITEMS = 100
_MAX_SKIPPED_ITEMS = 80
_MAX_RECENT_ARTISTS = 5


class AutoChannelPublisher:
    """Autonomous scheduler posting curated Spotify hits & weekly charts to a Telegram channel."""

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
        # Latest admin previewed candidate: (track, badge, source_label)
        self._pending_preview: tuple[Track, str, str] | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.settings.autopost_channel_id)

    @property
    def pending_preview(self) -> tuple[Track, str, str] | None:
        return self._pending_preview

    def _get_curated_service(self) -> CuratedChartsService | None:
        svc = getattr(self.music_service, "curated_charts", None)
        return svc if isinstance(svc, CuratedChartsService) else None

    async def _get_kv_list(self, kv_key: str) -> list[str]:
        raw = await self.storage.get_kv(kv_key)
        if not raw:
            return []
        try:
            data = json.loads(raw)
            return [str(x) for x in data if x] if isinstance(data, list) else []
        except Exception:  # noqa: BLE001
            return []

    async def _push_kv_list(self, kv_key: str, values: list[str], max_items: int) -> None:
        current = await self._get_kv_list(kv_key)
        for val in values:
            if not val:
                continue
            if val in current:
                current.remove(val)
            current.insert(0, val)
        await self.storage.set_kv(kv_key, json.dumps(current[:max_items]))

    async def _get_recent_keys(self) -> list[str]:
        return await self._get_kv_list(_KV_RECENT_KEYS)

    async def _get_recent_fps(self) -> list[str]:
        return await self._get_kv_list(_KV_RECENT_FPS)

    async def _get_recent_artists(self) -> list[str]:
        return await self._get_kv_list(_KV_RECENT_ARTISTS)

    async def _get_skipped_items(self) -> list[str]:
        return await self._get_kv_list(_KV_SKIPPED_KEYS)

    async def _remember_key(self, track_key: str) -> None:
        await self._push_kv_list(_KV_RECENT_KEYS, [track_key], _MAX_RECENT_ITEMS)

    async def _remember_published(self, track: Track) -> None:
        await self._remember_key(track.key)
        fp = canonical_song_fingerprint(track.artist, track.title)
        await self._push_kv_list(_KV_RECENT_FPS, [fp], _MAX_RECENT_ITEMS)
        art_k = canonical_artist_key(track.artist)
        if art_k:
            await self._push_kv_list(_KV_RECENT_ARTISTS, [art_k], _MAX_RECENT_ARTISTS)
        if self._pending_preview is not None and self._pending_preview[0].key == track.key:
            self._pending_preview = None

    # ------------------------------------------------------------ Playlist Source Management

    def _parse_env_playlists(self) -> list[CuratedPlaylistSpec]:
        specs: list[CuratedPlaylistSpec] = []
        seen: set[str] = set()
        for raw in getattr(self.settings, "autopost_spotify_playlists", ()) or ():
            pid = extract_spotify_playlist_id(raw)
            if pid and pid not in seen:
                seen.add(pid)
                specs.append(make_playlist_spec(pid))
        return specs

    async def get_active_playlists(self) -> tuple[list[CuratedPlaylistSpec], bool]:
        """Return (active_playlists, is_custom_override_in_db)."""
        raw = await self.storage.get_kv(_KV_CUSTOM_PLAYLISTS)
        if raw:
            try:
                data = json.loads(raw)
                if isinstance(data, list):
                    specs: list[CuratedPlaylistSpec] = []
                    seen: set[str] = set()
                    for item in data:
                        if isinstance(item, dict):
                            pid = extract_spotify_playlist_id(str(item.get("id") or ""))
                            if pid and pid not in seen:
                                seen.add(pid)
                                specs.append(
                                    make_playlist_spec(
                                        pid,
                                        label=str(item.get("label") or ""),
                                        badge=str(item.get("badge") or ""),
                                    )
                                )
                        elif isinstance(item, str):
                            pid = extract_spotify_playlist_id(item)
                            if pid and pid not in seen:
                                seen.add(pid)
                                specs.append(make_playlist_spec(pid))
                    if specs:
                        return specs, True
            except Exception:  # noqa: BLE001
                pass

        env_specs = self._parse_env_playlists()
        if env_specs:
            return env_specs, False
        return list(DEFAULT_AUTOPOST_PLAYLISTS), False

    async def _save_custom_playlists(self, specs: list[CuratedPlaylistSpec]) -> None:
        payload = [
            {"id": p.playlist_id, "label": p.label, "badge": p.badge}
            for p in specs
        ]
        await self.storage.set_kv(
            _KV_CUSTOM_PLAYLISTS, json.dumps(payload, ensure_ascii=False)
        )
        self._pending_preview = None

    async def add_playlist(
        self, url_or_id: str
    ) -> tuple[CuratedPlaylistSpec, int] | None:
        """Validate a Spotify playlist URL/ID live and prepend it as top priority source."""
        curated = self._get_curated_service()
        if curated is None:
            pid = extract_spotify_playlist_id(url_or_id)
            if not pid:
                return None
            spec, track_count = make_playlist_spec(pid), 0
        else:
            validated = await curated.validate_spotify_playlist(url_or_id)
            if validated is None:
                return None
            spec, track_count = validated

        current, _is_custom = await self.get_active_playlists()
        updated = [spec] + [p for p in current if p.playlist_id != spec.playlist_id]
        await self._save_custom_playlists(updated[:10])
        return spec, track_count

    async def remove_playlist(self, index: int) -> tuple[bool, str]:
        """Remove a playlist by 0-based index (keeps at least 1 playlist active)."""
        current, _is_custom = await self.get_active_playlists()
        if len(current) <= 1:
            return False, "Нельзя удалить последний источник."
        if not (0 <= index < len(current)):
            return False, "Плейлист не найден."
        removed = current.pop(index)
        await self._save_custom_playlists(current)
        return True, removed.label

    async def reset_playlists(self) -> None:
        """Restore default Spotify editorial playlist pack (NMF -> TTH -> RapCaviar -> Pop Rising)."""
        await self.storage.set_kv(_KV_CUSTOM_PLAYLISTS, "")
        self._pending_preview = None

    async def skip_track(self, track: Track) -> None:
        """Mark a track key & canonical fingerprint as skipped so it is not suggested again."""
        fp = canonical_song_fingerprint(track.artist, track.title)
        await self._push_kv_list(_KV_SKIPPED_KEYS, [track.key, fp], _MAX_SKIPPED_ITEMS)
        if self._pending_preview is not None and self._pending_preview[0].key == track.key:
            self._pending_preview = None

    async def skip_pending_preview(self) -> Track | None:
        """Skip the currently previewed candidate (if any) and return it."""
        if self._pending_preview is None:
            return None
        track = self._pending_preview[0]
        await self.skip_track(track)
        return track

    async def clear_skipped(self) -> int:
        """Clear all manually skipped tracks and return how many entries were cleared."""
        existing = await self._get_skipped_items()
        await self.storage.set_kv(_KV_SKIPPED_KEYS, "[]")
        self._pending_preview = None
        return len(existing) // 2 if len(existing) >= 2 else len(existing)

    async def get_status_summary(self) -> dict[str, Any]:
        """Return live channel autopost status snapshot for /admin."""
        playlists, is_custom = await self.get_active_playlists()
        recent_keys, skipped_items, last_slot = await asyncio.gather(
            self._get_recent_keys(),
            self._get_skipped_items(),
            self.storage.get_kv(_KV_LAST_SLOT),
        )
        return {
            "channel_id": self.settings.autopost_channel_id,
            "hours_utc": self.settings.autopost_hours_utc or (9, 16),
            "playlists": playlists,
            "is_custom": is_custom,
            "recent_count": len(recent_keys),
            "skipped_count": len(skipped_items) // 2 if len(skipped_items) >= 2 else len(skipped_items),
            "last_slot": last_slot or "",
        }

    # ------------------------------------------------------------ Candidate Selection & Publishing

    def _build_channel_cta_keyboard(
        self, track: Track | None = None
    ) -> InlineKeyboardMarkup | None:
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
        await self.storage.save_tracks([track])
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
            await self._remember_published(track)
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
            await self._remember_published(track)
            return True
        finally:
            if dl is not None and dl.temp_dir is not None:
                shutil.rmtree(dl.temp_dir, ignore_errors=True)

    async def preview_next_candidate(
        self, slot_kind: str = "trending", *, remember_preview: bool = True
    ) -> tuple[Track, str, str] | None:
        """Select the next verified track candidate without publishing it yet.

        Returns:
            (track, badge_title, source_label) or None.
        """
        recent_keys_list, recent_fps_list, skipped_list, recent_artists = await asyncio.gather(
            self._get_recent_keys(),
            self._get_recent_fps(),
            self._get_skipped_items(),
            self._get_recent_artists(),
        )
        recent_keys = set(recent_keys_list)
        recent_fps = set(recent_fps_list)
        skipped_set = set(skipped_list)
        prefer_secondary = slot_kind in {"mood", "evening"}

        # 1. Primary: Curated Spotify editorial playlists strictly verified on SoundCloud
        curated = self._get_curated_service()
        if curated is not None:
            playlists, _is_custom = await self.get_active_playlists()
            picked = await curated.pick_autopost_candidate(
                playlists,
                recent_keys=recent_keys,
                recent_fps=recent_fps,
                skipped_keys=skipped_set,
                recent_artists=recent_artists,
                prefer_secondary=prefer_secondary,
            )
            if picked is not None:
                track, spec = picked
                badge = (
                    f"🌙 Вечерний хит · {spec.label}"
                    if prefer_secondary
                    else spec.effective_badge
                )
                await self.storage.save_tracks([track])
                if remember_preview:
                    self._pending_preview = (track, badge, spec.label)
                return track, badge, spec.label

        # 2. Safe fallback: bot users' most-downloaded hits (real songs people want)
        excluded_keys = recent_keys | skipped_set
        excluded_fps = recent_fps | skipped_set
        try:
            bot_hits = await self.storage.get_top_bot_tracks(limit=20)
        except Exception:  # noqa: BLE001
            bot_hits = []
        for tr in filter_quality_sc_tracks(bot_hits):
            fp = canonical_song_fingerprint(tr.artist, tr.title)
            if tr.key not in excluded_keys and fp not in excluded_fps:
                badge = "🏆 Хит слушателей"
                if remember_preview:
                    self._pending_preview = (tr, badge, "Выбор слушателей")
                return tr, badge, "Выбор слушателей"

        # 3. Final fallback: music_service.get_charts (filtered for quality when possible)
        chart_kind = "top" if prefer_secondary else "trending"
        pool = await self.music_service.get_charts(
            kind=chart_kind, genre_slug="all", limit=20
        )
        filtered = filter_quality_sc_tracks(pool) or pool
        fresh = [
            t
            for t in filtered
            if t.key not in excluded_keys
            and canonical_song_fingerprint(t.artist, t.title) not in excluded_fps
            and 60 <= (t.duration or 180) <= 480
        ]
        chosen = fresh[0] if fresh else (filtered[0] if filtered else None)
        if chosen is None:
            return None

        badge = "🌙 Вечерний хит" if prefer_secondary else "🔥 Трек дня · В тренде"
        source_label = "Чарты"
        await self.storage.save_tracks([chosen])
        if remember_preview:
            self._pending_preview = (chosen, badge, source_label)
        return chosen, badge, source_label

    async def publish_specific(self, track: Track, badge_title: str) -> bool:
        """Publish a specific verified track to the configured channel."""
        channel_id = self.settings.autopost_channel_id
        if not channel_id:
            return False
        return await self._publish_audio_post(channel_id, track, badge_title)

    async def publish_pending_preview(self) -> tuple[bool, Track | None]:
        """Publish the exact track currently shown in /admin preview (or pick fresh if none)."""
        channel_id = self.settings.autopost_channel_id
        if not channel_id:
            return False, None
        cand = self._pending_preview
        if cand is None:
            cand = await self.preview_next_candidate(slot_kind="trending", remember_preview=True)
        if cand is None:
            return False, None
        track, badge, _source = cand
        ok = await self._publish_audio_post(channel_id, track, badge)
        return ok, track

    async def publish_weekly_top(self, channel_id: str) -> bool:
        """Publish a clickable Top-5 weekly hits digest to the channel."""
        top_pairs = await self.storage.get_admin_top_tracks(hours=168, limit=5)
        tracks = [tr for tr, _cnt in top_pairs]
        if len(tracks) < 3:
            tracks = (
                await self.music_service.get_charts(kind="top", genre_slug="all", limit=5)
            )[:5]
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
        """Publish a single autopilot post (curated NMF/hit, evening hit, or weekly top-5)."""
        channel_id = self.settings.autopost_channel_id
        if not channel_id:
            return False

        if slot_kind == "weekly_top":
            return await self.publish_weekly_top(channel_id)

        cand = await self.preview_next_candidate(
            slot_kind=slot_kind, remember_preview=False
        )
        if cand is None:
            return False

        track, badge, _source = cand
        return await self._publish_audio_post(channel_id, track, badge)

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
                            kind = "evening"
                        ok = await self.publish_once(slot_kind=kind)
                        if ok:
                            await self.storage.set_kv(_KV_LAST_SLOT, slot_id)
                            LOGGER.info(
                                "Autopost published (%s) for slot %s", kind, slot_id
                            )
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("AutoChannelPublisher tick failed: %s", exc)

            try:
                await asyncio.wait_for(stop_event.wait(), timeout=900.0)
                break
            except asyncio.TimeoutError:
                continue
