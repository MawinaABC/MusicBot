"""Audio FX Studio handler: Slowed+Reverb, Nightcore, Bass Boost, 8D, Voice OGG, Ringtone Trim."""

from __future__ import annotations

import html
import logging
import shutil

from aiogram import F, Router
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile, CallbackQuery, FSInputFile, Message

from src.audio_fx import AudioFxProcessor, parse_trim_range
from src.config import Settings
from src.downloader import DownloadError, TrackDrmProtectedError
from src.handlers.delivery import cleanup_chat_messages
from src.keyboards import build_fx_studio_keyboard
from src.middlewares import PendingInputStore
from src.models import FX_PRESETS, Track, format_duration
from src.music_service import MusicService
from src.storage import Storage

LOGGER = logging.getLogger(__name__)

router = Router(name="fx")


def _is_waiting_trim_range(
    message: Message, pending_inputs: PendingInputStore | None = None
) -> bool:
    if (
        not message.from_user
        or not message.text
        or message.text.startswith("/")
        or pending_inputs is None
    ):
        return False
    act = pending_inputs.peek(message.from_user.id)
    return act is not None and act.kind == "trim_range"


@router.callback_query(F.data.startswith("fxm:"))
async def cb_open_fx_studio(callback: CallbackQuery, storage: Storage) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    track_key = callback.data.split(":", 1)[1]
    track = await storage.get_track(track_key)
    if not track:
        await callback.answer("Трек не найден.", show_alert=True)
        return

    sent = await callback.message.answer(
        f"🎚 <b>Эффекты для трека</b>\n"
        f"🎵 {html.escape(track.display_name)} · {format_duration(track.duration)}\n\n"
        "Выберите эффект:",
        reply_markup=build_fx_studio_keyboard(track_key),
    )
    await storage.track_cleanup_messages(
        callback.message.chat.id, [sent.message_id], user_id=callback.from_user.id
    )
    await callback.answer()


async def _deliver_fx(
    *,
    message: Message,
    bot,
    user_id: int,
    track: Track,
    fx_preset: str,
    storage: Storage,
    audio_fx: AudioFxProcessor,
    settings: Settings,
    music_service: MusicService | None = None,
    trim_range: tuple[int, int] | None = None,
    bot_username: str | None = None,
) -> None:
    cache_key = (
        f"trim_{trim_range[0]}_{trim_range[1]}"
        if fx_preset == "trim" and trim_range
        else fx_preset
    )
    is_voice = fx_preset == "voice"
    is_video_note = fx_preset == "circle"
    fx_label = (
        f"Фрагмент {trim_range[0] // 60}:{trim_range[0] % 60:02d}–{trim_range[1] // 60}:{trim_range[1] % 60:02d}"
        if fx_preset == "trim" and trim_range
        else FX_PRESETS.get(fx_preset, (fx_preset, fx_preset))[1]
    )
    user_cfg = await storage.get_user_settings(user_id)
    clean_bot = (bot_username or "").strip().lstrip("@")
    brand_suffix = (
        f" · @{clean_bot}"
        if (settings.audio_caption_branding and clean_bot and not user_cfg.hide_branding)
        else ""
    )

    # 1. Instant FX cache check (with stale file_id self-healing)
    cached_fid = await storage.get_cached_fx(track.key, cache_key)
    if cached_fid:
        try:
            if is_voice:
                await message.answer_voice(
                    voice=cached_fid,
                    caption=f"🎤 {html.escape(track.display_name)}{brand_suffix}",
                )
            elif is_video_note:
                await message.answer_video_note(video_note=cached_fid)
            else:
                await message.answer_audio(
                    audio=cached_fid,
                    title=f"{track.title} ({fx_label})",
                    performer=track.artist,
                    caption=f"🎚 <b>{html.escape(fx_label)}</b>{brand_suffix}",
                )
            if await storage.get_user_auto_clean(user_id):
                await cleanup_chat_messages(bot, storage, message.chat.id, user_id=user_id)
            return
        except TelegramBadRequest:
            await storage.delete_cached_fx(track.key, cache_key)

    status_msg = await message.answer(
        f"🎚 Обрабатываю <b>{html.escape(track.display_name)}</b> ({html.escape(fx_label)})..."
    )
    status_id = getattr(status_msg, "message_id", None)
    if status_id is not None:
        await storage.track_cleanup_messages(message.chat.id, [status_id], user_id=user_id)

    res = None
    try:
        try:
            action = (
                ChatAction.RECORD_VIDEO_NOTE
                if is_video_note
                else (ChatAction.RECORD_VOICE if is_voice else ChatAction.UPLOAD_VOICE)
            )
            await bot.send_chat_action(chat_id=message.chat.id, action=action)
        except Exception:  # noqa: BLE001
            pass

        fallback_finder = (
            music_service.find_non_drm_alternative
            if music_service is not None
            else None
        )
        res = await audio_fx.render_track_fx(
            track,
            fx_preset,
            trim_range=trim_range,
            fallback_finder=fallback_finder,
        )

        if res.is_voice:
            sent = await message.answer_voice(
                voice=FSInputFile(res.file_path, filename=res.filename),
                duration=res.duration or None,
                caption=f"🎤 {html.escape(track.display_name)}{brand_suffix}",
            )
            file_id = sent.voice.file_id if sent.voice else None
        elif res.is_video_note:
            sent = await message.answer_video_note(
                video_note=FSInputFile(res.file_path, filename=res.filename),
                duration=res.duration or None,
                length=360,
            )
            file_id = sent.video_note.file_id if sent.video_note else None
        else:
            thumb = (
                BufferedInputFile(res.thumbnail_bytes, filename="cover.jpg")
                if res.thumbnail_bytes
                else None
            )
            sent = await message.answer_audio(
                audio=FSInputFile(res.file_path, filename=res.filename),
                title=res.title,
                performer=res.artist,
                duration=res.duration or None,
                thumbnail=thumb,
                caption=f"🎚 <b>{html.escape(res.fx_label)}</b>{brand_suffix}",
            )
            file_id = sent.audio.file_id if sent.audio else None

        if file_id:
            await storage.save_cached_fx(track.key, res.fx_key, file_id, res.file_size)

        if await storage.get_user_auto_clean(user_id):
            await cleanup_chat_messages(
                bot, storage, message.chat.id, [status_id], user_id=user_id
            )
        else:
            try:
                await status_msg.delete()
            except TelegramBadRequest:
                pass
    except TrackDrmProtectedError:
        await status_msg.edit_text("🔒 Этот трек ограничен правообладателем и не может быть обработан.")
    except DownloadError as exc:
        LOGGER.warning("Audio FX download error for %s/%s: %s", track.key, fx_preset, exc)
        await status_msg.edit_text("❌ Не удалось применить эффект. Попробуйте другой трек.")
    except Exception:  # noqa: BLE001
        LOGGER.exception("Audio FX failed for %s/%s", track.key, fx_preset)
        await status_msg.edit_text("❌ Не удалось применить эффект. Попробуйте ещё раз чуть позже.")
    finally:
        if res is not None:
            shutil.rmtree(res.temp_dir, ignore_errors=True)


@router.callback_query(F.data.startswith("fx:"))
async def cb_apply_fx(
    callback: CallbackQuery,
    storage: Storage,
    audio_fx: AudioFxProcessor,
    settings: Settings,
    pending_inputs: PendingInputStore,
    music_service: MusicService | None = None,
    bot_username: str | None = None,
) -> None:
    if not callback.message or not callback.data:
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) != 3:
        await callback.answer()
        return
    track_key, fx_preset = parts[1], parts[2]
    track = await storage.get_track(track_key)
    if not track:
        await callback.answer("Трек не найден.", show_alert=True)
        return

    if fx_preset == "trimask":
        pending_inputs.set(callback.from_user.id, "trim_range", payload=track_key)
        sent = await callback.message.answer(
            f"✂️ <b>Обрезка трека:</b> {html.escape(track.display_name)} "
            f"(длительность {format_duration(track.duration)})\n\n"
            "Введите интервал в формате <code>0:30-1:00</code> или <code>15 45</code> (минимум 3 сек).\n"
            "Для отмены — /cancel."
        )
        await storage.track_cleanup_messages(
            callback.message.chat.id, [sent.message_id], user_id=callback.from_user.id
        )
        await callback.answer()
        return

    await callback.answer("🎚 Запускаю обработку...")
    await _deliver_fx(
        message=callback.message,
        bot=callback.bot,
        user_id=callback.from_user.id,
        track=track,
        fx_preset=fx_preset,
        storage=storage,
        audio_fx=audio_fx,
        settings=settings,
        music_service=music_service,
        bot_username=bot_username,
    )


@router.message(_is_waiting_trim_range)
async def on_trim_range_input(
    message: Message,
    storage: Storage,
    audio_fx: AudioFxProcessor,
    settings: Settings,
    pending_inputs: PendingInputStore,
    music_service: MusicService | None = None,
    bot_username: str | None = None,
) -> None:
    user_id = message.from_user.id if message.from_user else 0
    act = pending_inputs.pop(user_id)
    if act is None or not message.text:
        return

    track = await storage.get_track(act.payload)
    if not track:
        await message.answer("⚠️ Трек устарел, откройте меню эффектов заново.")
        return

    parsed = parse_trim_range(message.text, max_duration=track.duration)
    if parsed is None:
        # Keep waiting so user can retry immediately
        pending_inputs.set(user_id, "trim_range", payload=track.key)
        sent = await message.answer(
            "⚠️ Некорректный интервал. Пример: <code>0:30-1:00</code> или <code>20 50</code> "
            "(минимум 3 сек, не длиннее трека). Или /cancel."
        )
        await storage.track_cleanup_messages(
            message.chat.id, [message.message_id, sent.message_id], user_id=user_id
        )
        return

    await storage.track_cleanup_messages(
        message.chat.id, [message.message_id], user_id=user_id
    )
    await _deliver_fx(
        message=message,
        bot=message.bot,
        user_id=user_id,
        track=track,
        fx_preset="trim",
        storage=storage,
        audio_fx=audio_fx,
        settings=settings,
        music_service=music_service,
        trim_range=parsed,
        bot_username=bot_username,
    )
