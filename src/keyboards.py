"""Inline keyboards for search results, pagination, and quality selection."""

from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from src.models import ALLOWED_QUALITIES, QUALITY_LABELS, Track, format_duration


def _truncate(text: str, max_len: int = 44) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 1].rstrip() + "…"


def build_search_keyboard(
    sid: str,
    tracks: list[Track],
    page: int,
    page_size: int,
    provider: str,
    default_quality: int,
) -> InlineKeyboardMarkup:
    total_pages = max(1, (len(tracks) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    start = page * page_size
    end = min(start + page_size, len(tracks))

    rows: list[list[InlineKeyboardButton]] = []
    for idx in range(start, end):
        track = tracks[idx]
        label = f"{idx + 1}. {_truncate(track.display_name, 38)} [{format_duration(track.duration)}]"
        rows.append(
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=f"tr:{sid}:{idx}",
                )
            ]
        )

    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if page > 0:
            nav_row.append(
                InlineKeyboardButton(text="⬅️", callback_data=f"pg:{sid}:{page - 1}")
            )
        else:
            nav_row.append(InlineKeyboardButton(text="·", callback_data="noop"))

        nav_row.append(
            InlineKeyboardButton(
                text=f"{page + 1}/{total_pages}", callback_data="noop"
            )
        )

        if page < total_pages - 1:
            nav_row.append(
                InlineKeyboardButton(text="➡️", callback_data=f"pg:{sid}:{page + 1}")
            )
        else:
            nav_row.append(InlineKeyboardButton(text="·", callback_data="noop"))
        rows.append(nav_row)

    if provider == "hitmo":
        other_provider, other_label = "mz", "🔎 Искать в Muzofond"
    elif provider == "muzofond":
        other_provider, other_label = "ytm", "🔎 Искать в YT Music"
    elif provider == "ytmusic":
        other_provider, other_label = "sc", "🔎 Искать в SoundCloud"
    elif provider == "soundcloud":
        other_provider, other_label = "au", "🔎 Искать в Audius"
    else:
        other_provider, other_label = "hm", "🔎 Искать в Hitmo"

    rows.append(
        [
            InlineKeyboardButton(
                text=f"⚙️ Качество: {default_quality} kbps",
                callback_data=f"qmenu:{sid}:{page}",
            ),
            InlineKeyboardButton(
                text=other_label,
                callback_data=f"sw:{sid}:{other_provider}",
            ),
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_track_quality_keyboard(
    track_key: str,
    default_quality: int,
    cached_qualities: set[int] | None = None,
    sid: str | None = None,
    page: int = 0,
) -> InlineKeyboardMarkup:
    cached = cached_qualities or set()
    quality_buttons: list[InlineKeyboardButton] = []

    for q in ALLOWED_QUALITIES:
        base_label = QUALITY_LABELS[q]
        suffix = ""
        if q in cached:
            suffix += " ✓"
        if q == default_quality:
            suffix += " ★"
        quality_buttons.append(
            InlineKeyboardButton(
                text=f"{base_label}{suffix}",
                callback_data=f"dl:{track_key}:{q}",
            )
        )

    rows: list[list[InlineKeyboardButton]] = [quality_buttons]
    if sid:
        rows.append(
            [
                InlineKeyboardButton(
                    text="⬅️ Назад к результатам",
                    callback_data=f"pg:{sid}:{page}",
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_quality_settings_keyboard(
    current_quality: int,
    sid: str | None = None,
    page: int = 0,
) -> InlineKeyboardMarkup:
    buttons: list[InlineKeyboardButton] = []
    for q in ALLOWED_QUALITIES:
        prefix = "✅ " if q == current_quality else ""
        cb = f"sq:{q}:{sid}:{page}" if sid else f"sq:{q}"
        buttons.append(
            InlineKeyboardButton(text=f"{prefix}{q} kbps", callback_data=cb)
        )

    rows: list[list[InlineKeyboardButton]] = [buttons]
    if sid:
        rows.append(
            [
                InlineKeyboardButton(
                    text="⬅️ Вернуться к поиску",
                    callback_data=f"pg:{sid}:{page}",
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)
