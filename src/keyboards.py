"""Consumer-focused inline keyboards (all callback_data strictly <= 64 bytes)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import quote

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

if TYPE_CHECKING:
    from src.curated_charts import CuratedPlaylistSpec

from src.models import (
    CHART_GENRES,
    FX_PRESETS,
    MOOD_MIXES,
    SEARCH_FILTERS,
    WAVE_MODES,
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


def build_main_hub_keyboard(is_admin: bool = False) -> InlineKeyboardMarkup:
    """Clean consumer main menu hub; shows Admin button exclusively to admins."""
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text="🔥 Чарты", callback_data="hub:ch"),
            InlineKeyboardButton(text="🌊 Моя Волна", callback_data="hub:wave"),
        ],
        [
            InlineKeyboardButton(text="🎭 Настроения", callback_data="hub:mood"),
            InlineKeyboardButton(text="📝 По словам", callback_data="lyr:ask"),
        ],
        [
            InlineKeyboardButton(text="❤️ Избранное", callback_data="hub:fav"),
            InlineKeyboardButton(text="📂 Плейлисты", callback_data="hub:pl"),
        ],
        [
            InlineKeyboardButton(text="🕘 Недавние", callback_data="hub:hist"),
            InlineKeyboardButton(text="📊 Статистика", callback_data="hub:stats"),
        ],
        [
            InlineKeyboardButton(text="💘 Совместимость", callback_data="hub:match"),
            InlineKeyboardButton(text="👥 Пригласить", callback_data="hub:ref"),
        ],
        [
            InlineKeyboardButton(text="⚙️ Настройки", callback_data="hub:set"),
            InlineKeyboardButton(
                text="🔎 Поиск в чате",
                switch_inline_query_current_chat="",
            ),
        ],
    ]
    if is_admin:
        rows.append(
            [InlineKeyboardButton(text="👑 Статистика бота", callback_data="adm:open")]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_moods_keyboard() -> InlineKeyboardMarkup:
    """Curated mood and activity radio selector."""
    rows: list[list[InlineKeyboardButton]] = []
    pair: list[InlineKeyboardButton] = []
    for slug, label, _queries in MOOD_MIXES:
        pair.append(InlineKeyboardButton(text=label, callback_data=f"mood:go:{slug}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    rows.append([InlineKeyboardButton(text="🏠 Главное меню", callback_data="hub:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_search_keyboard(
    sid: str,
    tracks: list[Track],
    page: int,
    page_size: int,
    provider: str = "",
    default_quality: int = 320,
    auto_clean: bool = True,
    cached_keys: set[str] | None = None,
    filter_mode: str = "originals",
    show_filters: bool = True,
    allow_batch: bool = False,
    quick_download: bool = True,
    wave_mode: str | None = None,
    mood_slug: str | None = None,
) -> InlineKeyboardMarkup:
    _ = (provider, default_quality, cached_keys, quick_download)
    total_pages = max(1, (len(tracks) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    start = page * page_size
    end = min(start + page_size, len(tracks))

    rows: list[list[InlineKeyboardButton]] = []
    for idx in range(start, end):
        track = tracks[idx]
        label = (
            f"{idx + 1}. {_truncate(track.display_name, 38)} "
            f"· {format_duration(track.duration)}"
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

    if wave_mode:
        w_btns = [
            InlineKeyboardButton(
                text=(f"• {lbl}" if mk == wave_mode else lbl),
                callback_data=f"wav:{mk}",
            )
            for mk, lbl in WAVE_MODES
        ]
        rows.append(w_btns[:2])
        rows.append(w_btns[2:])
        rows.append(
            [InlineKeyboardButton(text="🔄 Обновить волну", callback_data=f"wav:{wave_mode}")]
        )

    if mood_slug:
        rows.append(
            [
                InlineKeyboardButton(text="🔄 Обновить микс", callback_data=f"mood:ref:{mood_slug}"),
                InlineKeyboardButton(text="🎭 Настроения", callback_data="hub:mood"),
            ]
        )

    if show_filters:
        filter_row: list[InlineKeyboardButton] = []
        for f_key, f_label in SEARCH_FILTERS:
            mark = "• " if f_key == filter_mode else ""
            parts = f_label.split()
            short = parts[0] + " " + parts[1][:6] if len(parts) >= 2 else f_label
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
                    text=f"📦 Скачать стр. ({end - start})",
                    callback_data=f"dlall:{sid}:{page}",
                ),
                InlineKeyboardButton(
                    text="💾 В плейлист",
                    callback_data=f"pl:save:{sid}",
                ),
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                text="⚙️ Настройки",
                callback_data=f"qmenu:{sid}:{page}",
            ),
            InlineKeyboardButton(
                text=_auto_clean_label(auto_clean),
                callback_data=f"tc:s:{sid}:{page}",
            ),
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_audio_action_keyboard(
    track_key: str,
    is_fav: bool = False,
    has_artist: bool = True,
    bot_username: str | None = None,
) -> InlineKeyboardMarkup:
    """Clean mobile-friendly action bar attached to sent audio messages."""
    clean_bot = (bot_username or "").strip().lstrip("@")
    if clean_bot:
        # Group-chat viral bar: lets any group member jump straight into the bot
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="🎚 Эффекты / Текст",
                        url=f"https://t.me/{clean_bot}?start=dl_{track_key}",
                    ),
                    InlineKeyboardButton(
                        text="🔎 Найти свою песню",
                        url=f"https://t.me/{clean_bot}?start=grp",
                    ),
                ]
            ]
        )

    row1: list[InlineKeyboardButton] = [
        InlineKeyboardButton(
            text="💔 Убрать" if is_fav else "❤️ В избранное",
            callback_data=f"fav:t:{track_key}",
        ),
        InlineKeyboardButton(
            text="➕ Плейлист",
            callback_data=f"pl:add:{track_key}",
        ),
    ]
    if has_artist:
        row1.append(
            InlineKeyboardButton(
                text="👤 Автор",
                callback_data=f"art:{track_key}",
            )
        )

    row2: list[InlineKeyboardButton] = [
        InlineKeyboardButton(
            text="📻 Похожие",
            callback_data=f"sim:{track_key}",
        ),
        InlineKeyboardButton(
            text="📝 Текст",
            callback_data=f"lyr:{track_key}",
        ),
        InlineKeyboardButton(
            text="🎚 Эффекты",
            callback_data=f"fxm:{track_key}",
        ),
    ]
    row3: list[InlineKeyboardButton] = [
        InlineKeyboardButton(
            text="📤 Отправить другу",
            callback_data=f"shr:t:{track_key}",
        )
    ]
    return InlineKeyboardMarkup(inline_keyboard=[row1, row2, row3])


def build_settings_keyboard(
    sid: str | None = None,
    page: int = 0,
    auto_clean: bool = True,
    show_track_actions: bool = True,
    hide_branding: bool = False,
    can_hide_branding: bool = False,
) -> InlineKeyboardMarkup:
    """Clean settings keyboard without geeky bitrate or mode pickers."""
    suffix = f":{sid}:{page}" if sid else ""
    ab_state = "ВКЛ" if show_track_actions else "ВЫКЛ"
    br_state = "ВЫКЛ" if hide_branding else "ВКЛ"

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=_auto_clean_label(auto_clean, long=True),
                callback_data=f"tc:q{suffix}",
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
                text=(
                    f"🏷 Подпись бота на треках: {br_state}"
                    if can_hide_branding
                    else "👥 Пригласить друзей (бонусы)"
                ),
                callback_data=f"set:br{suffix}" if can_hide_branding else "hub:ref",
            )
        ],
        [
            InlineKeyboardButton(
                text="🧹 Очистить чат",
                callback_data="clean:now",
            ),
            InlineKeyboardButton(
                text="💾 Сохранить музыку",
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


def build_quality_settings_keyboard(
    current_quality: int = 320,
    sid: str | None = None,
    page: int = 0,
    auto_clean: bool = True,
    quick_download: bool = True,
    show_track_actions: bool = True,
) -> InlineKeyboardMarkup:
    """Backward-compatible alias delegating to the clean settings keyboard."""
    _ = (current_quality, quick_download)
    return build_settings_keyboard(
        sid=sid,
        page=page,
        auto_clean=auto_clean,
        show_track_actions=show_track_actions,
    )


def build_fx_studio_keyboard(
    track_key: str,
    cached_fx: set[str] | None = None,
) -> InlineKeyboardMarkup:
    _ = cached_fx

    def _lbl(key: str) -> str:
        return FX_PRESETS[key][0]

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
                InlineKeyboardButton(text=_lbl("vocal_remove"), callback_data=f"fx:{track_key}:vocal_remove"),
                InlineKeyboardButton(text=_lbl("concert"), callback_data=f"fx:{track_key}:concert"),
            ],
            [
                InlineKeyboardButton(text=_lbl("lofi"), callback_data=f"fx:{track_key}:lofi"),
                InlineKeyboardButton(text=_lbl("car"), callback_data=f"fx:{track_key}:car"),
            ],
            [
                InlineKeyboardButton(text=_lbl("voice"), callback_data=f"fx:{track_key}:voice"),
                InlineKeyboardButton(text=_lbl("circle"), callback_data=f"fx:{track_key}:circle"),
            ],
            [
                InlineKeyboardButton(text="✂️ 0:00–0:30", callback_data=f"fx:{track_key}:trim30"),
                InlineKeyboardButton(text="✂️ Середина 30с", callback_data=f"fx:{track_key}:trimmid"),
                InlineKeyboardButton(text="✂️ Свой отрезок", callback_data=f"fx:{track_key}:trimask"),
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
    _ = cached_keys
    total_pages = max(1, (len(tracks) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    start = page * page_size
    end = min(start + page_size, len(tracks))

    rows: list[list[InlineKeyboardButton]] = []
    for idx in range(start, end):
        track = tracks[idx]
        label = (
            f"{idx + 1}. {_truncate(track.display_name, 38)} "
            f"· {format_duration(track.duration)}"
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
                InlineKeyboardButton(text="🔀 Вперемешку", callback_data="fav:shf"),
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(text="🎲 Случайный", callback_data="fav:rnd"),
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
    _ = cached_keys
    total_pages = max(1, (len(tracks) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    start = page * page_size
    end = min(start + page_size, len(tracks))

    rows: list[list[InlineKeyboardButton]] = []
    for idx in range(start, end):
        track = tracks[idx]
        row = [
            InlineKeyboardButton(
                text=f"{idx + 1}. {_truncate(track.display_name, 32)} · {format_duration(track.duration)}",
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

    if tracks:
        rows.append(
            [
                InlineKeyboardButton(text="▶️ Отправить все", callback_data=f"pl:all:{playlist.id}"),
                InlineKeyboardButton(text="🔀 Перемешать", callback_data=f"pl:shf:{playlist.id}"),
            ]
        )

    ctrl: list[InlineKeyboardButton] = []
    if is_owner:
        ctrl.append(
            InlineKeyboardButton(text="🔗 Поделиться", callback_data=f"pl:sh:{playlist.id}")
        )
        ctrl.append(
            InlineKeyboardButton(text="✏️ Имя", callback_data=f"pl:ren:{playlist.id}")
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


def build_playlist_share_keyboard(link: str, playlist_name: str) -> InlineKeyboardMarkup:
    """One-tap Telegram forward button for a shared playlist link."""
    share_text = f"Послушай мой плейлист «{playlist_name}»!"
    tg_share = f"https://t.me/share/url?url={quote(link, safe='')}&text={quote(share_text, safe='')}"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📤 Отправить другу", url=tg_share)],
            [InlineKeyboardButton(text="🗑 Закрыть", callback_data="close")],
        ]
    )


def build_charts_keyboard(
    tracks: list[Track],
    kind: str,
    genre_slug: str,
    page: int,
    page_size: int = 6,
    cached_keys: set[str] | None = None,
) -> InlineKeyboardMarkup:
    _ = cached_keys
    total_pages = max(1, (len(tracks) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    start = page * page_size
    end = min(start + page_size, len(tracks))

    rows: list[list[InlineKeyboardButton]] = []
    for idx in range(start, end):
        track = tracks[idx]
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{idx + 1}. {_truncate(track.display_name, 38)} · {format_duration(track.duration)}",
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
                text=("• 🏆 Лучшее" if kind == "bot" else "🏆 Лучшее"),
                callback_data="ch:bot:all:0",
            ),
        ]
    )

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
    _ = cached_keys
    total_pages = max(1, (len(tracks) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    start = page * page_size
    end = min(start + page_size, len(tracks))

    rows: list[list[InlineKeyboardButton]] = []
    for idx in range(start, end):
        track = tracks[idx]
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{idx + 1}. {_truncate(track.display_name, 38)} · {format_duration(track.duration)}",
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
    track_key: str,
    page: int,
    total_pages: int,
    has_synced: bool = False,
    synced_mode: bool = False,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if total_pages > 1:
        mode_flag = "1" if synced_mode else "0"
        rows.append(
            [
                InlineKeyboardButton(
                    text="⬅️" if page > 0 else "·",
                    callback_data=f"lyr:p:{track_key}:{page - 1}:{mode_flag}" if page > 0 else "noop",
                ),
                InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"),
                InlineKeyboardButton(
                    text="➡️" if page < total_pages - 1 else "·",
                    callback_data=f"lyr:p:{track_key}:{page + 1}:{mode_flag}" if page < total_pages - 1 else "noop",
                ),
            ]
        )
    bottom: list[InlineKeyboardButton] = []
    if has_synced:
        if synced_mode:
            bottom.append(
                InlineKeyboardButton(text="📄 Обычный текст", callback_data=f"lyr:p:{track_key}:0:0")
            )
        else:
            bottom.append(
                InlineKeyboardButton(text="⏱ С таймкодами", callback_data=f"lyr:p:{track_key}:0:1")
            )
    bottom.append(InlineKeyboardButton(text="🗑 Закрыть", callback_data="close"))
    rows.append(bottom)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_media_extract_keyboard(extract_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🎵 Извлечь звук из видео",
                    callback_data=f"vext:{extract_id}",
                )
            ]
        ]
    )


def build_stop_batch_keyboard(job_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⏹ Остановить", callback_data=f"stop:{job_id}")]
        ]
    )


def build_admin_keyboard(show_back: bool = False, show_autopost_btn: bool = False) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text="🔄 Обновить", callback_data="adm:ref"),
            InlineKeyboardButton(text="🔥 Топ треков", callback_data="adm:top"),
        ],
        [
            InlineKeyboardButton(text="📈 Рост и источники", callback_data="adm:growth"),
            InlineKeyboardButton(text="☁️ Синхронизировать", callback_data="adm:sync"),
        ],
        [
            InlineKeyboardButton(text="📢 Рассылка", callback_data="adm:bc"),
        ],
    ]
    if show_autopost_btn:
        rows.append(
            [
                InlineKeyboardButton(text="📡 Канал и автопост", callback_data="adm:ap"),
                InlineKeyboardButton(text="🚀 Пост сейчас", callback_data="adm:post_now"),
            ]
        )
    if show_back:
        rows.append([InlineKeyboardButton(text="⬅️ К статистике", callback_data="adm:open")])
    rows.append([InlineKeyboardButton(text="🏠 Главное меню", callback_data="hub:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_admin_autopost_keyboard(skipped_count: int = 0) -> InlineKeyboardMarkup:
    """Admin channel autopost control panel keyboard."""
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text="👀 Превью следующего", callback_data="adm:ap_prev"),
            InlineKeyboardButton(text="🚀 Пост сейчас", callback_data="adm:post_now"),
        ],
        [
            InlineKeyboardButton(text="📋 Плейлисты Spotify", callback_data="adm:ap_pls"),
        ],
    ]
    if skipped_count > 0:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🧹 Сбросить пропуски ({skipped_count})",
                    callback_data="adm:ap_clrskip",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(text="⬅️ К статистике", callback_data="adm:open"),
            InlineKeyboardButton(text="🏠 Меню", callback_data="hub:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_admin_autopost_preview_keyboard() -> InlineKeyboardMarkup:
    """Action bar for admin channel post preview (publish exact track or skip to next)."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Опубликовать", callback_data="adm:ap_pub"),
                InlineKeyboardButton(text="⏭ Пропустить и другой", callback_data="adm:ap_skip"),
            ],
            [
                InlineKeyboardButton(text="⬅️ Назад к каналу", callback_data="adm:ap"),
            ],
        ]
    )


def build_admin_playlists_keyboard(
    playlists: list[CuratedPlaylistSpec], is_custom: bool = False
) -> InlineKeyboardMarkup:
    """Admin playlist priority manager (add Spotify URL, remove entry, or reset defaults)."""
    rows: list[list[InlineKeyboardButton]] = []
    can_remove = len(playlists) > 1
    for idx, pl in enumerate(playlists[:10]):
        if can_remove:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"✖️ {idx + 1}. {_truncate(pl.label, 30)}",
                        callback_data=f"adm:ap_rm:{idx}",
                    )
                ]
            )
        else:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"1. {_truncate(pl.label, 34)}",
                        callback_data="noop",
                    )
                ]
            )
    rows.append(
        [
            InlineKeyboardButton(
                text="➕ Добавить плейлист Spotify",
                callback_data="adm:ap_add",
            )
        ]
    )
    if is_custom:
        rows.append(
            [
                InlineKeyboardButton(
                    text="♻️ Сбросить по умолчанию",
                    callback_data="adm:ap_rst",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="⬅️ Назад к каналу", callback_data="adm:ap")])
    return InlineKeyboardMarkup(inline_keyboard=rows)
