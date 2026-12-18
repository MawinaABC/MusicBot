"""High-speed audio delivery engine: instant cache, parallel download/status, pipelined batching."""

from __future__ import annotations

import asyncio
import html
import logging
import random
import secrets
import shutil
import time

from aiogram import Bot
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import BufferedInputFile, FSInputFile, Message

from src.config import Settings
from src.downloader import (
    DownloadError,
    Downloader,
    TrackDrmProtectedError,
    TrackTooLargeError,
    TrackTooLongError,
)
from src.keyboards import build_audio_action_keyboard, build_stop_batch_keyboard
from src.models import TARGET_QUALITY, DownloadResult, Track, render_progress_bar
from src.music_service import MusicService
from src.storage import Storage

LOGGER = logging.getLogger(__name__)

# Active cancellable batch delivery jobs: job_id -> asyncio.Event (set means cancelled)
_BATCH_CANCEL_EVENTS: dict[str, asyncio.Event] = {}


def cancel_batch_job(job_id: str) -> bool:
    ev = _BATCH_CANCEL_EVENTS.get(job_id)
    if ev is None:
        return False
    ev.set()
    return True


async def cleanup_chat_messages(
    bot: Bot,
    storage: Storage,
    chat_id: int,
    extra_ids: list[int | None] | None = None,
    user_id: int = 0,
) -> None:
    """Delete tracked non-music messages for chat_id (isolated by user_id in groups)."""
    stored_ids = await storage.pop_cleanup_messages(chat_id, user_id=user_id)
    unique_ids: list[int] = []
    seen: set[int] = set()
    for mid in [*stored_ids, *(extra_ids or [])]:
        if mid is not None and mid not in seen:
            seen.add(mid)
            unique_ids.append(int(mid))

    if not unique_ids:
        return

    async def _delete_one(mid: int) -> None:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=mid)
        except Exception:  # noqa: BLE001
            pass

    await asyncio.gather(*(_delete_one(mid) for mid in unique_ids))


async def _chat_action_heartbeat(bot: Bot, chat_id: int, stop_event: asyncio.Event) -> None:
    """Keep Telegram's 'uploading audio' status alive for long downloads (>4s)."""
    while not stop_event.is_set():
        try:
            await bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_VOICE)
        except Exception:  # noqa: BLE001
            pass
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=4.2)
            break
        except asyncio.TimeoutError:
            continue


def _format_audio_caption(
    track: Track,
    quality: int = TARGET_QUALITY,
    codec: str = "",
    actual_bitrate: int = 0,
    fallback_note: str | None = None,
    *,
    bot_username: str | None = None,
    show_branding: bool = False,
) -> str | None:
    """Keep Telegram's audio player sleek; add compact @bot attribution when branding is enabled."""
    _ = (track, quality, codec, actual_bitrate, fallback_note)
    clean_user = (bot_username or "").strip().lstrip("@")
    if show_branding and clean_user:
        return f"🎧 @{clean_user}"
    return None


async def deliver_track(
    *,
    message: Message,
    bot: Bot,
    user_id: int,
    track: Track,
    quality: int = TARGET_QUALITY,
    storage: Storage,
    downloader: Downloader,
    settings: Settings,
    music_service: MusicService | None = None,
    card_msg_id: int | None = None,
    run_auto_clean: bool = True,
    show_status: bool = True,
    prefetched_result: DownloadResult | None = None,
    bot_username: str | None = None,
) -> bool:
    """Deliver a track at maximum available quality (cache hit OR parallel fast download).

    Returns True if delivered successfully, False otherwise.
    """
    _ = quality
    canonical_q = TARGET_QUALITY
    chat_id = message.chat.id

    user_cfg, is_fav = await asyncio.gather(
        storage.get_user_settings(user_id, canonical_q),
        storage.is_favorite(user_id, track.key) if user_id else asyncio.sleep(0, result=False),
    )
    show_branding = bool(
        settings.audio_caption_branding
        and bot_username
        and not user_cfg.hide_branding
    )
    audio_caption = _format_audio_caption(
        track, bot_username=bot_username, show_branding=show_branding
    )
    chat_type = getattr(message.chat, "type", "private")
    action_markup = (
        build_audio_action_keyboard(
            track.key,
            is_fav=bool(is_fav),
            has_artist=bool(track.artist),
            bot_username=bot_username if chat_type in {"group", "supergroup"} else None,
        )
        if user_cfg.show_track_actions
        else None
    )

    async def _try_send_cached(file_id: str) -> bool:
        for attempt in range(2):
            try:
                await message.answer_audio(
                    audio=file_id,
                    title=track.title,
                    performer=track.artist,
                    duration=track.duration or None,
                    caption=audio_caption,
                    reply_markup=action_markup,
                )
                return True
            except TelegramRetryAfter as exc:
                if attempt == 0:
                    await asyncio.sleep(max(0.0, float(exc.retry_after)) + 0.5)
                    continue
                raise
            except TelegramBadRequest as exc:
                LOGGER.warning(
                    "Stale cached file_id for %s (%s); purging and re-downloading.",
                    track.key,
                    exc,
                )
                await storage.delete_cached_audio(track.key, canonical_q, track=track)
                return False
        return False

    # 1. Instant cache hit check (0.05ms RAM L1 / 0.2ms SQLite)
    if prefetched_result is None:
        cached_file_id = await storage.get_cached_audio_for_track(track, canonical_q)
        if cached_file_id:
            if await _try_send_cached(cached_file_id):
                post_tasks = [storage.record_download(user_id, track.key, canonical_q)]
                if run_auto_clean and user_cfg.auto_clean:
                    post_tasks.append(
                        cleanup_chat_messages(
                            bot, storage, chat_id, [card_msg_id], user_id=user_id
                        )
                    )
                await asyncio.gather(*post_tasks)
                return True

    # 2. Deduplicated download under bounded per-track lock
    lock = downloader.get_track_lock(track.key, canonical_q)
    status_msg: Message | None = None
    status_msg_id: int | None = None

    async with lock:
        if prefetched_result is None:
            cached_file_id = await storage.get_cached_audio_for_track(track, canonical_q)
            if cached_file_id:
                if await _try_send_cached(cached_file_id):
                    post_tasks = [storage.record_download(user_id, track.key, canonical_q)]
                    if run_auto_clean and user_cfg.auto_clean:
                        post_tasks.append(
                            cleanup_chat_messages(
                                bot, storage, chat_id, [card_msg_id], user_id=user_id
                            )
                        )
                    await asyncio.gather(*post_tasks)
                    return True

        loop = asyncio.get_running_loop()
        last_edit_ts = 0.0
        last_pct = -1

        def _on_progress(fraction: float) -> None:
            nonlocal last_edit_ts, last_pct
            if status_msg is None:
                return
            pct = int(round(max(0.0, min(1.0, fraction)) * 100))
            now = time.monotonic()
            if pct == last_pct or (pct < 100 and (now - last_edit_ts) < 1.6):
                return
            last_edit_ts = now
            last_pct = pct
            bar = render_progress_bar(fraction, width=10)
            text = (
                f"⬇️ Загружаю <b>{html.escape(track.display_name)}</b>\n"
                f"<code>[{bar}]</code> <b>{pct}%</b>"
            )

            async def _edit_safe() -> None:
                try:
                    await status_msg.edit_text(text)
                except Exception:  # noqa: BLE001
                    pass

            loop.call_soon_threadsafe(lambda: asyncio.create_task(_edit_safe()))

        stop_hb = asyncio.Event()
        hb_task = asyncio.create_task(_chat_action_heartbeat(bot, chat_id, stop_hb))
        result: DownloadResult | None = prefetched_result
        try:
            if result is None:
                fallback_finder = (
                    music_service.find_non_drm_alternative
                    if music_service is not None
                    else None
                )
                # Start download IMMEDIATELY while concurrently posting the status indicator!
                dl_task = asyncio.create_task(
                    downloader.download(
                        track,
                        canonical_q,
                        progress_cb=_on_progress if show_status else None,
                        fallback_finder=fallback_finder,
                    )
                )
                if show_status:
                    status_msg = await message.answer(
                        f"⬇️ Загружаю <b>{html.escape(track.display_name)}</b>..."
                    )
                    status_msg_id = getattr(status_msg, "message_id", None)
                    if status_msg_id is not None:
                        await storage.track_cleanup_messages(
                            chat_id, [status_msg_id], user_id=user_id
                        )
                result = await dl_task

            thumb = (
                BufferedInputFile(result.thumbnail_bytes, filename="cover.jpg")
                if result.thumbnail_bytes
                else None
            )
            caption = audio_caption

            async def _send_fresh_audio() -> Message:
                if result.audio_bytes is not None:
                    return await message.answer_audio(
                        audio=BufferedInputFile(result.audio_bytes, filename=result.filename),
                        title=track.title,
                        performer=track.artist,
                        duration=result.duration or None,
                        thumbnail=thumb,
                        caption=caption,
                        reply_markup=action_markup,
                    )
                assert result.file_path is not None
                return await message.answer_audio(
                    audio=FSInputFile(result.file_path, filename=result.filename),
                    title=track.title,
                    performer=track.artist,
                    duration=result.duration or None,
                    thumbnail=thumb,
                    caption=caption,
                    reply_markup=action_markup,
                )

            try:
                sent = await _send_fresh_audio()
            except TelegramRetryAfter as exc:
                await asyncio.sleep(max(0.0, float(exc.retry_after)) + 0.5)
                sent = await _send_fresh_audio()

            post_tasks = []
            if sent.audio:
                post_tasks.append(
                    storage.save_cached_audio(
                        track_key=track.key,
                        quality=canonical_q,
                        file_id=sent.audio.file_id,
                        file_size=result.file_size,
                        track=track,
                    )
                )
            post_tasks.append(storage.record_download(user_id, track.key, canonical_q))

            if run_auto_clean and user_cfg.auto_clean:
                post_tasks.append(
                    cleanup_chat_messages(
                        bot,
                        storage,
                        chat_id,
                        [card_msg_id, status_msg_id],
                        user_id=user_id,
                    )
                )
            elif status_msg:
                async def _del_status() -> None:
                    try:
                        await status_msg.delete()
                    except TelegramBadRequest:
                        pass

                post_tasks.append(_del_status())

            await asyncio.gather(*post_tasks)
            return True

        except TrackDrmProtectedError:
            if status_msg:
                await status_msg.edit_text(
                    "🔒 Этот трек ограничен правообладателем.\n"
                    "Попробуйте другой вариант из списка."
                )
            return False
        except (TrackTooLongError, TrackTooLargeError) as exc:
            if status_msg:
                await status_msg.edit_text(f"⚠️ {html.escape(str(exc))}")
            return False
        except DownloadError as exc:
            LOGGER.warning("Download failed for %s: %s", track.key, exc)
            if status_msg:
                await status_msg.edit_text(
                    "❌ Не удалось загрузить этот трек. Попробуйте другой вариант из списка."
                )
            return False
        except Exception:  # noqa: BLE001
            LOGGER.exception("Unexpected error sending track %s", track.key)
            if status_msg:
                await status_msg.edit_text(
                    "❌ Не удалось отправить трек. Попробуйте ещё раз чуть позже."
                )
            return False
        finally:
            stop_hb.set()
            hb_task.cancel()
            try:
                await hb_task
            except asyncio.CancelledError:
                pass
            if result is not None and result.temp_dir is not None:
                shutil.rmtree(result.temp_dir, ignore_errors=True)


async def deliver_batch(
    *,
    message: Message,
    bot: Bot,
    user_id: int,
    tracks: list[Track],
    title: str,
    storage: Storage,
    downloader: Downloader,
    settings: Settings,
    music_service: MusicService | None = None,
    shuffle: bool = False,
    bot_username: str | None = None,
) -> None:
    """Deliver up to effective batch limit (30 for 1+ referrals) with pipelining & Stop button."""
    pool = list(tracks)
    if shuffle and len(pool) > 1:
        random.shuffle(pool)
    ref_count = await storage.get_user_referrals_count(user_id) if user_id else 0
    effective_limit = (
        max(settings.max_batch_tracks, 30) if ref_count >= 1 else settings.max_batch_tracks
    )
    batch = pool[:effective_limit]
    if not batch:
        return

    job_id = secrets.token_hex(4)
    cancel_ev = asyncio.Event()
    _BATCH_CANCEL_EVENTS[job_id] = cancel_ev
    fallback_finder = (
        music_service.find_non_drm_alternative if music_service is not None else None
    )

    progress_msg = await message.answer(
        f"📦 <b>{html.escape(title)}</b>\n"
        f"Отправка треков: <b>0/{len(batch)}</b>...",
        reply_markup=build_stop_batch_keyboard(job_id),
    )
    prog_id = getattr(progress_msg, "message_id", None)
    if prog_id is not None:
        await storage.track_cleanup_messages(message.chat.id, [prog_id], user_id=user_id)

    async def _maybe_prefetch(tr: Track) -> DownloadResult | None:
        cached = await storage.get_cached_audio_for_track(tr, TARGET_QUALITY)
        if cached:
            return None
        try:
            return await downloader.download(
                tr, TARGET_QUALITY, fallback_finder=fallback_finder
            )
        except Exception:  # noqa: BLE001
            return None

    sent_count = 0
    failed_count = 0
    next_prefetch: asyncio.Task[DownloadResult | None] | None = None
    try:
        for idx, track in enumerate(batch, start=1):
            if cancel_ev.is_set():
                break

            prefetched: DownloadResult | None = None
            if next_prefetch is not None:
                try:
                    prefetched = await next_prefetch
                except Exception:  # noqa: BLE001
                    prefetched = None
                next_prefetch = None

            # Pipeline: start downloading track i+1 while uploading track i!
            if idx < len(batch) and not cancel_ev.is_set():
                next_prefetch = asyncio.create_task(_maybe_prefetch(batch[idx]))

            bar = render_progress_bar((idx - 1) / len(batch), width=10)
            try:
                await progress_msg.edit_text(
                    f"📦 <b>{html.escape(title)}</b>\n"
                    f"<code>[{bar}]</code> <b>{idx}/{len(batch)}</b>\n"
                    f"🎵 {html.escape(track.display_name)}",
                    reply_markup=build_stop_batch_keyboard(job_id),
                )
            except Exception:  # noqa: BLE001
                pass

            try:
                ok = await deliver_track(
                    message=message,
                    bot=bot,
                    user_id=user_id,
                    track=track,
                    quality=TARGET_QUALITY,
                    storage=storage,
                    downloader=downloader,
                    settings=settings,
                    music_service=music_service,
                    run_auto_clean=False,
                    show_status=False,
                    prefetched_result=prefetched,
                    bot_username=bot_username,
                )
                if ok:
                    sent_count += 1
                else:
                    failed_count += 1
            except TelegramRetryAfter as exc:
                await asyncio.sleep(max(0.0, float(exc.retry_after)) + 1.0)
                if not cancel_ev.is_set():
                    try:
                        retry_ok = await deliver_track(
                            message=message,
                            bot=bot,
                            user_id=user_id,
                            track=track,
                            quality=TARGET_QUALITY,
                            storage=storage,
                            downloader=downloader,
                            settings=settings,
                            music_service=music_service,
                            run_auto_clean=False,
                            show_status=False,
                            bot_username=bot_username,
                        )
                        if retry_ok:
                            sent_count += 1
                        else:
                            failed_count += 1
                    except Exception:  # noqa: BLE001
                        failed_count += 1
                else:
                    failed_count += 1
            except Exception:  # noqa: BLE001
                failed_count += 1

            if idx < len(batch) and not cancel_ev.is_set():
                await asyncio.sleep(0.35)

        if cancel_ev.is_set():
            final_text = f"⏹ Отправка остановлена. Отправлено: <b>{sent_count}/{len(batch)}</b>."
        else:
            extra = f" (пропущено: {failed_count})" if failed_count else ""
            final_text = f"✅ Готово! Отправлено <b>{sent_count}/{len(batch)}</b> треков{extra}."

        if await storage.get_user_auto_clean(user_id):
            await cleanup_chat_messages(
                bot, storage, message.chat.id, [prog_id], user_id=user_id
            )
        else:
            try:
                await progress_msg.edit_text(final_text)
            except Exception:  # noqa: BLE001
                pass
    finally:
        if next_prefetch is not None:
            if not next_prefetch.done():
                next_prefetch.cancel()
            try:
                orphan = await next_prefetch
                if orphan is not None and orphan.temp_dir is not None:
                    shutil.rmtree(orphan.temp_dir, ignore_errors=True)
            except BaseException:  # noqa: BLE001
                pass
        _BATCH_CANCEL_EVENTS.pop(job_id, None)
