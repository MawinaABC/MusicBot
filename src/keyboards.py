"""Inline keyboards for MusicBot 2.0 (all callback_data strictly <= 64 bytes)."""

from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from src.models import (
    ALLOWED_QUALITIES,
    CHART_GENRES,
    FX_PRESETS,
    QUALITY_LABELS,
    SEARCH_FILTERS,
    Playlist,
    Track,
    format_duration,
)


def _truncate(text: str, max_len: int = 44) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 1].rstrip() + "…"


def _auto_clean_label(enabled: bool, long: bool = False) -> str:
    state = "ВКЛ" if enabled else "ВЫКЛ"
    if long:
        return f"🧹 Удалять лишние сообщения: {state}"
    return f"🧹 Чистый чат: {state}"


def build_main_hub_keyboard() -> InlineKeyboardMarkup:
    """Interactive start/menu hub with one-tap navigation to all bot features."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔥 Чарты", callback_data="hub:ch"),
                InlineKeyboardButton(text="🌊 Моя Волна", callback_data="hub:wave"),
            ],
            [
                InlineKeyboardButton(text="❤️ Избранное", callback_data="hub:fav"),
                InlineKeyboardButton(text="📂 Плейлисты", callback_data="hub:pl"),
            ],
            [
                InlineKeyboardButton(text="🕘 История", callback_data="hub:hist"),
                InlineKeyboardButton(text="📊 Статистика", callback_data="hub:stats"),
            ],
            [
                InlineKeyboardButton(text="⚙️ Настройки", callback_data="hub:set"),
                InlineKeyboardButton(
                    text="🔍 Inline-поиск",
                    switch_inline_query_current_chat="",
                ),
            ],
        ]
    )


def build_search_keyboard(
    sid: str,
    tracks: list[Track],
    page: int,
    page_size: int,
    provider: str,
    default_quality: int,
    auto_clean: bool = True,
    cached_keys: set[str] | None = None,
    filter_mode: str = "originals",
    show_filters: bool = True,
    allow_batch: bool = False,
    quick_download: bool = False,
) -> InlineKeyboardMarkup:
    total_pages = max(1, (len(tracks) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    start = page * page_size
    end = min(start + page_size, len(tracks))
    cached = cached_keys or set()

    rows: list[list[InlineKeyboardButton]] = []
    for idx in range(start, end):
        track = tracks[idx]
        bolt = "⚡ " if track.key in cached else ""
        label = (
            f"{idx + 1}. {bolt}{_truncate(track.display_name, 36)} "
            f"[{format_duration(track.duration)}]"
        )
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

    if show_filters:
        filter_row: list[InlineKeyboardButton] = []
        for f_key, f_label in SEARCH_FILTERS:
            mark = "• " if f_key == filter_mode else ""
            short = f_label.split()[0] + " " + f_label.split()[1][:6]
            filter_row.append(
                InlineKeyboardButton(
                    text=f"{mark}{short}",
                    callback_data=f"flt:{sid}:{f_key}",
                )
            )
        rows.append(filter_row)

    if allow_batch and len(tracks) > 1:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"📦 Скачать страницу ({end - start} тр.)",
                    callback_data=f"dlall:{sid}:{page}",
                )
            ]
        )

    _ = provider
    q_tag = f"⚡ {default_quality}k" if quick_download else f"⚙️ {default_quality} kbps"
    rows.append(
        [
            InlineKeyboardButton(
                text=q_tag,
                callback_data=f"qmenu:{sid}:{page}",
            ),
            InlineKeyboardButton(
                text=_auto_clean_label(auto_clean),
                callback_data=f"tc:s:{sid}:{page}",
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
    auto_clean: bool = True,
    is_fav: bool = False,
    has_artist: bool = True,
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

    action_row: list[InlineKeyboardButton] = [
        InlineKeyboardButton(
            text="💔" if is_fav else "❤️",
            callback_data=f"fav:c:{track_key}",
        ),
        InlineKeyboardButton(
            text="📻 Похожие",
            callback_data=f"sim:{track_key}",
        ),
        InlineKeyboardButton(
            text="📝 Текст",
            callback_data=f"lyr:{track_key}",
        ),
        InlineKeyboardButton(
            text="🎚 FX",
            callback_data=f"fxm:{track_key}",
        ),
    ]
    if has_artist:
        action_row.insert(
            2,
            InlineKeyboardButton(text="👤 Автор", callback_data=f"art:{track_key}"),
        )

    rows: list[list[InlineKeyboardButton]] = [quality_buttons, action_row]
    if sid:
        rows.append(
            [
                InlineKeyboardButton(
                    text="⬅️ Назад",
                    callback_data=f"pg:{sid}:{page}",
                ),
                InlineKeyboardButton(
                    text=_auto_clean_label(auto_clean),
                    callback_data=f"tc:t:{track_key}:{sid}:{page}",
                ),
            ]
        )
    else:
        rows.append(
            [
                InlineKeyboardButton(
                    text=_auto_clean_label(auto_clean),
                    callback_data=f"tc:t:{track_key}",
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_audio_action_keyboard(
    track_key: str,
    is_fav: bool = False,
) -> InlineKeyboardMarkup:
    """Compact single-row interactive bar attached directly to every sent audio message."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="💔" if is_fav else "❤️",
                    callback_data=f"fav:t:{track_key}",
                ),
                InlineKeyboardButton(
                    text="➕ Плейлист",
                    callback_data=f"pl:add:{track_key}",
                ),
                InlineKeyboardButton(
                    text="📻 Похожие",
                    callback_data=f"sim:{track_key}",
                ),
                InlineKeyboardButton(
                    text="📝 Текст",
                    callback_data=f"lyr:{track_key}",
                ),
                InlineKeyboardButton(
                    text="🎚 FX",
                    callback_data=f"fxm:{track_key}",
                ),
            ]
        ]
    )


def build_quality_settings_keyboard(
    current_quality: int,
    sid: str | None = None,
    page: int = 0,
    auto_clean: bool = True,
    quick_download: bool = False,
    show_track_actions: bool = True,
) -> InlineKeyboardMarkup:
    buttons: list[InlineKeyboardButton] = []
    for q in ALLOWED_QUALITIES:
        prefix = "✅ " if q == current_quality else ""
        cb = f"sq:{q}:{sid}:{page}" if sid else f"sq:{q}"
        buttons.append(
            InlineKeyboardButton(text=f"{prefix}{q} kbps", callback_data=cb)
        )

    suffix = f":{sid}:{page}" if sid else ""
    qd_state = "ВКЛ" if quick_download else "ВЫКЛ"
    ab_state = "ВКЛ" if show_track_actions else "ВЫКЛ"

    rows: list[list[InlineKeyboardButton]] = [
        buttons,
        [
            InlineKeyboardButton(
                text=f"⚡ Скачивание в 1 клик: {qd_state}",
                callback_data=f"set:qd{suffix}",
            )
        ],
        [
            InlineKeyboardButton(
                text=f"🎛 Кнопки под треками: {ab_state}",
                callback_data=f"set:ab{suffix}",
            )
        ],
        [
            InlineKeyboardButton(
                text=_auto_clean_label(auto_clean, long=True),
                callback_data=f"tc:q{suffix}",
            )
        ],
        [
            InlineKeyboardButton(
                text="🧹 Очистить чат сейчас",
                callback_data="clean:now",
            ),
            InlineKeyboardButton(
                text="💾 Бэкап библиотеки",
                callback_data="hub:export",
            ),
        ],
    ]
    if sid:
        rows.append(
            [
                InlineKeyboardButton(
                    text="⬅️ Вернуться к поиску",
                    callback_data=f"pg:{sid}:{page}",
                )
            ]
        )
    else:
        rows.append(
            [InlineKeyboardButton(text="🏠 Главное меню", callback_data="hub:home")]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_fx_studio_keyboard(
    track_key: str,
    cached_fx: set[str] | None = None,
) -> InlineKeyboardMarkup:
    cached = cached_fx or set()

    def _lbl(key: str) -> str:
        base = FX_PRESETS[key][0]
        return f"{base} ✓" if key in cached else base

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=_lbl("slowed"), callback_data=f"fx:{track_key}:slowed"),
                InlineKeyboardButton(text=_lbl("nightcore"), callback_data=f"fx:{track_key}:nightcore"),
            ],
            [
                InlineKeyboardButton(text=_lbl("bass"), callback_data=f"fx:{track_key}:bass"),
                InlineKeyboardButton(text=_lbl("8d"), callback_data=f"fx:{track_key}:8d"),
            ],
            [
                InlineKeyboardButton(text=_lbl("voice"), callback_data=f"fx:{track_key}:voice"),
            ],
            [
                InlineKeyboardButton(text="✂️ 0:00–0:30", callback_data=f"fx:{track_key}:trim30"),
                InlineKeyboardButton(text="✂️ Середина 30с", callback_data=f"fx:{track_key}:trimmid"),
                InlineKeyboardButton(text="✂️ Свой интервал", callback_data=f"fx:{track_key}:trimask"),
            ],
            [
                InlineKeyboardButton(text="🗑 Закрыть", callback_data="close"),
            ],
        ]
    )


def build_favorites_keyboard(
    tracks: list[Track],
    page: int,
    page_size: int = 6,
    cached_keys: set[str] | None = None,
) -> InlineKeyboardMarkup:
    total_pages = max(1, (len(tracks) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    start = page * page_size
    end = min(start + page_size, len(tracks))
    cached = cached_keys or set()

    rows: list[list[InlineKeyboardButton]] = []
    for idx in range(start, end):
        track = tracks[idx]
        bolt = "⚡ " if track.key in cached else ""
        label = (
            f"{idx + 1}. {bolt}{_truncate(track.display_name, 36)} "
            f"[{format_duration(track.duration)}]"
        )
        rows.append(
            [InlineKeyboardButton(text=label, callback_data=f"fav:d:{track.key}")]
        )

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = [
            InlineKeyboardButton(
                text="⬅️" if page > 0 else "·",
                callback_data=f"fav:p:{page - 1}" if page > 0 else "noop",
            ),
            InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"),
            InlineKeyboardButton(
                text="➡️" if page < total_pages - 1 else "·",
                callback_data=f"fav:p:{page + 1}" if page < total_pages - 1 else "noop",
            ),
        ]
        rows.append(nav)

    if tracks:
        rows.append(
            [
                InlineKeyboardButton(text="▶️ Отправить все", callback_data="fav:all"),
                InlineKeyboardButton(text="🔀 Случайный", callback_data="fav:rnd"),
                InlineKeyboardButton(text="🌊 Моя Волна", callback_data="hub:wave"),
            ]
        )
    rows.append([InlineKeyboardButton(text="🏠 Главное меню", callback_data="hub:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_playlists_keyboard(playlists: list[Playlist]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for pl in playlists[:20]:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"📂 {_truncate(pl.name, 34)} ({pl.track_count})",
                    callback_data=f"pl:v:{pl.id}:0",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(text="➕ Создать плейлист", callback_data="pl:new"),
            InlineKeyboardButton(text="🏠 Меню", callback_data="hub:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_add_to_playlist_keyboard(
    track_key: str,
    playlists: list[Playlist],
    member_ids: set[int],
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for pl in playlists[:15]:
        mark = "✅ " if pl.id in member_ids else "➕ "
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{mark}{_truncate(pl.name, 34)} ({pl.track_count})",
                    callback_data=f"pl:put:{pl.id}:{track_key}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="🆕 Новый плейлист", callback_data=f"pl:new:{track_key}"
            ),
            InlineKeyboardButton(text="🗑 Закрыть", callback_data="close"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_playlist_detail_keyboard(
    playlist: Playlist,
    tracks: list[Track],
    page: int,
    is_owner: bool,
    page_size: int = 6,
    cached_keys: set[str] | None = None,
) -> InlineKeyboardMarkup:
    total_pages = max(1, (len(tracks) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    start = page * page_size
    end = min(start + page_size, len(tracks))
    cached = cached_keys or set()

    rows: list[list[InlineKeyboardButton]] = []
    for idx in range(start, end):
        track = tracks[idx]
        bolt = "⚡ " if track.key in cached else ""
        row = [
            InlineKeyboardButton(
                text=f"{idx + 1}. {bolt}{_truncate(track.display_name, 30)} [{format_duration(track.duration)}]",
                callback_data=f"fav:d:{track.key}",
            )
        ]
        if is_owner:
            row.append(
                InlineKeyboardButton(
                    text="✖️",
                    callback_data=f"pl:rm:{playlist.id}:{track.key}",
                )
            )
        rows.append(row)

    if total_pages > 1:
        rows.append(
            [
                InlineKeyboardButton(
                    text="⬅️" if page > 0 else "·",
                    callback_data=f"pl:v:{playlist.id}:{page - 1}" if page > 0 else "noop",
                ),
                InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"),
                InlineKeyboardButton(
                    text="➡️" if page < total_pages - 1 else "·",
                    callback_data=f"pl:v:{playlist.id}:{page + 1}" if page < total_pages - 1 else "noop",
                ),
            ]
        )

    ctrl: list[InlineKeyboardButton] = []
    if tracks:
        ctrl.append(
            InlineKeyboardButton(text="▶️ Отправить все", callback_data=f"pl:all:{playlist.id}")
        )
    if is_owner:
        ctrl.append(
            InlineKeyboardButton(text="🔗 Поделиться", callback_data=f"pl:sh:{playlist.id}")
        )
        ctrl.append(
            InlineKeyboardButton(text="🗑 Удалить", callback_data=f"pl:del:{playlist.id}")
        )
    else:
        ctrl.append(
            InlineKeyboardButton(text="💾 Сохранить себе", callback_data=f"pl:cln:{playlist.id}")
        )
    if ctrl:
        rows.append(ctrl)

    rows.append(
        [
            InlineKeyboardButton(text="⬅️ Плейлисты", callback_data="hub:pl"),
            InlineKeyboardButton(text="🏠 Меню", callback_data="hub:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_charts_keyboard(
    tracks: list[Track],
    kind: str,
    genre_slug: str,
    page: int,
    page_size: int = 6,
    cached_keys: set[str] | None = None,
) -> InlineKeyboardMarkup:
    total_pages = max(1, (len(tracks) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    start = page * page_size
    end = min(start + page_size, len(tracks))
    cached = cached_keys or set()

    rows: list[list[InlineKeyboardButton]] = []
    for idx in range(start, end):
        track = tracks[idx]
        bolt = "⚡ " if track.key in cached else ""
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{idx + 1}. {bolt}{_truncate(track.display_name, 36)} [{format_duration(track.duration)}]",
                    callback_data=f"fav:d:{track.key}",
                )
            ]
        )

    if total_pages > 1:
        rows.append(
            [
                InlineKeyboardButton(
                    text="⬅️" if page > 0 else "·",
                    callback_data=f"ch:{kind}:{genre_slug}:{page - 1}" if page > 0 else "noop",
                ),
                InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"),
                InlineKeyboardButton(
                    text="➡️" if page < total_pages - 1 else "·",
                    callback_data=f"ch:{kind}:{genre_slug}:{page + 1}" if page < total_pages - 1 else "noop",
                ),
            ]
        )

    # Kind selector
    rows.append(
        [
            InlineKeyboardButton(
                text=("• 🔥 Топ" if kind == "top" else "🔥 Топ"),
                callback_data=f"ch:top:{genre_slug}:0",
            ),
            InlineKeyboardButton(
                text=("• 🚀 Тренды" if kind == "trending" else "🚀 Тренды"),
                callback_data=f"ch:trending:{genre_slug}:0",
            ),
            InlineKeyboardButton(
                text=("• 🏆 Топ бота" if kind == "bot" else "🏆 Топ бота"),
                callback_data="ch:bot:all:0",
            ),
        ]
    )

    # Genre selector (for SoundCloud top/trending)
    if kind != "bot":
        genre_btns = [
            InlineKeyboardButton(
                text=(f"• {lbl}" if slug == genre_slug else lbl),
                callback_data=f"ch:{kind}:{slug}:0",
            )
            for slug, lbl, _urn in CHART_GENRES
        ]
        rows.append(genre_btns[:3])
        rows.append(genre_btns[3:])

    rows.append([InlineKeyboardButton(text="🏠 Главное меню", callback_data="hub:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_history_keyboard(
    tracks: list[Track],
    recent_queries: list[str],
    page: int,
    page_size: int = 6,
    cached_keys: set[str] | None = None,
) -> InlineKeyboardMarkup:
    total_pages = max(1, (len(tracks) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    start = page * page_size
    end = min(start + page_size, len(tracks))
    cached = cached_keys or set()

    rows: list[list[InlineKeyboardButton]] = []
    for idx in range(start, end):
        track = tracks[idx]
        bolt = "⚡ " if track.key in cached else ""
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{idx + 1}. {bolt}{_truncate(track.display_name, 36)} [{format_duration(track.duration)}]",
                    callback_data=f"fav:d:{track.key}",
                )
            ]
        )

    if total_pages > 1:
        rows.append(
            [
                InlineKeyboardButton(
                    text="⬅️" if page > 0 else "·",
                    callback_data=f"hist:{page - 1}" if page > 0 else "noop",
                ),
                InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"),
                InlineKeyboardButton(
                    text="➡️" if page < total_pages - 1 else "·",
                    callback_data=f"hist:{page + 1}" if page < total_pages - 1 else "noop",
                ),
            ]
        )

    if recent_queries:
        q_row: list[InlineKeyboardButton] = []
        for qi, q_text in enumerate(recent_queries[:4]):
            q_row.append(
                InlineKeyboardButton(
                    text=f"🔎 {_truncate(q_text, 16)}",
                    callback_data=f"hsq:{qi}",
                )
            )
            if len(q_row) == 2:
                rows.append(q_row)
                q_row = []
        if q_row:
            rows.append(q_row)

    rows.append([InlineKeyboardButton(text="🏠 Главное меню", callback_data="hub:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_lyrics_keyboard(
    track_key: str, page: int, total_pages: int
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if total_pages > 1:
        rows.append(
            [
                InlineKeyboardButton(
                    text="⬅️" if page > 0 else "·",
                    callback_data=f"lyr:p:{track_key}:{page - 1}" if page > 0 else "noop",
                ),
                InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"),
                InlineKeyboardButton(
                    text="➡️" if page < total_pages - 1 else "·",
                    callback_data=f"lyr:p:{track_key}:{page + 1}" if page < total_pages - 1 else "noop",
                ),
            ]
        )
    rows.append([InlineKeyboardButton(text="🗑 Закрыть", callback_data="close")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_stop_batch_keyboard(job_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⏹ Остановить", callback_data=f"stop:{job_id}")]
        ]
    )
