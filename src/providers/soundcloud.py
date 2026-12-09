"""SoundCloud search provider via yt-dlp."""

from __future__ import annotations

import asyncio
import logging
import math
import re

import yt_dlp

from src.models import Track, make_track_key, parse_duration
from src.providers.base import MusicProvider

LOGGER = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"[a-zа-яё0-9]+")
_DASH_SPLIT_RE = re.compile(r"\s+[-—–]\s+")
_TRAILING_PARENS_RE = re.compile(r"(?:\s*[\(\[][^\)\]]*[\)\]])+\s*$")
_ALL_PARENS_RE = re.compile(r"[\(\[][^\)\]]*[\)\]]")
_YEAR_4_RE = re.compile(r"\d{4}")
_BENIGN_YEAR_RE = re.compile(r"(?:19|20)\d{2}")

_TAG_ONLY_WORDS: frozenset[str] = frozenset(
    {
        "slowed",
        "reverb",
        "remix",
        "rmx",
        "hardstyle",
        "jumpstyle",
        "nightcore",
        "sped",
        "speed",
        "up",
        "instrumental",
        "karaoke",
        "cover",
        "live",
        "acoustic",
        "remastered",
        "remaster",
        "official",
        "audio",
        "video",
        "lyrics",
        "hd",
        "hq",
        "edit",
        "version",
        "mix",
        "loop",
        "extended",
    }
)

_BENIGN_TOKENS: frozenset[str] = frozenset(
    {
        "the",
        "official",
        "audio",
        "video",
        "lyric",
        "lyrics",
        "hd",
        "hq",
        "remaster",
        "remastered",
    }
)


def _tb_re(pattern: str) -> re.Pattern[str]:
    """Compile a case-insensitive regex bounded by non-alphanumeric Latin/Cyrillic/digit."""
    return re.compile(
        rf"(?<![a-zа-яё0-9])(?:{pattern})(?![a-zа-яё0-9])",
        re.IGNORECASE,
    )


_ALLOW_LONG_RE = _tb_re(
    r"mix|set|podcast|hours?|hrs?|album|concert|live|альбом|концерт|подкаст|микс|час\w*"
)

# Each entry: (key, target_re, query_exempt_re, check_uploader)
_UNWANTED_MODIFIER_RULES: tuple[tuple[str, re.Pattern[str], re.Pattern[str], bool], ...] = (
    ("remix", _tb_re(r"remix|rmx|ремикс"), _tb_re(r"remix|rmx|ремикс"), True),
    ("slowed", _tb_re(r"slowed|slow\s*down|замедлен\w*"), _tb_re(r"slowed|slow\s*down|замедлен\w*"), True),
    ("reverb", _tb_re(r"reverb|реверб"), _tb_re(r"reverb|реверб"), True),
    ("hardstyle", _tb_re(r"hardstyle"), _tb_re(r"hardstyle"), True),
    ("jumpstyle", _tb_re(r"jumpstyle"), _tb_re(r"jumpstyle"), True),
    ("hardtekk", _tb_re(r"hardtekk"), _tb_re(r"hardtekk"), True),
    ("phonk", _tb_re(r"phonk|фонк"), _tb_re(r"phonk|фонк"), True),
    ("nightcore", _tb_re(r"nightcore"), _tb_re(r"nightcore"), True),
    ("sped_up", _tb_re(r"sped\s*up|speed\s*up|ускорен\w*"), _tb_re(r"sped\s*up|speed\s*up|ускорен\w*"), True),
    ("mashup", _tb_re(r"mashup|mash\s*up|мэшап"), _tb_re(r"mashup|mash\s*up|мэшап"), True),
    ("cover", _tb_re(r"cover|кавер"), _tb_re(r"cover|кавер"), True),
    ("karaoke", _tb_re(r"karaoke|караоке"), _tb_re(r"karaoke|караоке"), True),
    ("instrumental", _tb_re(r"instrumental|инструментал|минус\w*"), _tb_re(r"instrumental|инструментал|минус\w*"), True),
    ("8d", _tb_re(r"8d"), _tb_re(r"8d"), True),
    ("8bit", _tb_re(r"8[\s-]?bit"), _tb_re(r"8[\s-]?bit"), True),
    ("acapella", _tb_re(r"acapella|a\s*cappella|акапелла"), _tb_re(r"acapella|a\s*cappella|акапелла"), False),
    ("loop", _tb_re(r"loop|looped|луп"), _tb_re(r"loop|looped|луп"), False),
    ("hours", _tb_re(r"\d+\s*(?:hours?|hrs?|час\w*)"), _tb_re(r"hours?|hrs?|час\w*"), False),
    ("podcast", _tb_re(r"podcast|подкаст"), _tb_re(r"podcast|подкаст"), False),
    ("tutorial", _tb_re(r"tutorial|lesson|урок"), _tb_re(r"tutorial|lesson|урок"), False),
    ("tribute", _tb_re(r"tribute|homage"), _tb_re(r"tribute|homage"), False),
    ("vs", _tb_re(r"vs\.?"), _tb_re(r"vs\.?"), False),
    (
        "bootleg",
        _tb_re(r"bootleg|flip|tiktok\s*edit|vip\s*mix|club\s*mix|dub\s*mix|dj\s*mix"),
        _tb_re(r"bootleg|flip|edit|mix"),
        False,
    ),
    (
        "live",
        re.compile(
            r"[\(\[]\s*live(?:\b|\s)"
            r"|(?<![a-zа-яё0-9])live\s+(?:at|in|from|session|version|performance|concert|recording|set|\d{4})(?![a-zа-яё0-9])"
            r"|[-—–]\s*live\s*$"
            r"|(?<![a-zа-яё0-9])лайв(?![a-zа-яё0-9])",
            re.IGNORECASE,
        ),
        _tb_re(r"live|лайв"),
        False,
    ),
)


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


def _strip_trailing_parens(text: str) -> str:
    return _TRAILING_PARENS_RE.sub("", text).strip()


def _norm(text: str) -> str:
    base = _strip_trailing_parens(text).lower()
    return re.sub(r"[^a-zа-яё0-9]+", " ", base).strip()


def _norm_no_the(text: str) -> str:
    n = _norm(text)
    return n[4:] if n.startswith("the ") else n


def _norm_no_parens(text: str) -> str:
    base = _ALL_PARENS_RE.sub(" ", text).lower()
    return re.sub(r"[^a-zа-яё0-9]+", " ", base).strip()


def _uploader_matches(uploader_norm: str, seg_norm: str) -> bool:
    if not uploader_norm or not seg_norm:
        return False
    if uploader_norm == seg_norm:
        return True
    if len(seg_norm) >= 3 and seg_norm in uploader_norm:
        return True
    if len(uploader_norm) >= 3 and uploader_norm in seg_norm:
        return True
    return False


def _is_tag_only_right(right: str) -> bool:
    tokens = _tokenize(right)
    if not tokens:
        return True
    return all(t in _TAG_ONLY_WORDS or bool(_YEAR_4_RE.fullmatch(t)) for t in tokens)


def count_unwanted_modifiers(query: str, title: str, uploader: str = "") -> int:
    """Count unwanted modifier categories present in title/uploader unless requested in query."""
    count = 0
    for _key, target_re, query_exempt_re, check_uploader in _UNWANTED_MODIFIER_RULES:
        if query_exempt_re.search(query):
            continue
        if target_re.search(title) or (check_uploader and uploader and target_re.search(uploader)):
            count += 1
    return count


def extract_clean_artist_title(
    raw_title: str,
    raw_uploader: str,
    query: str = "",
) -> tuple[str, str]:
    """Extract (artist, title) from a SoundCloud entry's raw title and uploader."""
    title_s = raw_title.strip()
    uploader_s = raw_uploader.strip()
    fallback_artist = uploader_s or "SoundCloud"

    parts = _DASH_SPLIT_RE.split(title_s, maxsplit=1)
    if len(parts) != 2:
        return (fallback_artist, title_s)

    left, right = parts[0].strip(), parts[1].strip()
    if not left or not right or _is_tag_only_right(right):
        return (fallback_artist, title_s)

    uploader_norm = _norm(uploader_s)
    left_norm = _norm(left)
    right_norm = _norm(right)

    uploader_matches_left = _uploader_matches(uploader_norm, left_norm)
    uploader_matches_right = _uploader_matches(uploader_norm, right_norm)

    if uploader_matches_right and not uploader_matches_left:
        return (right, left)
    if uploader_matches_left and not uploader_matches_right:
        return (left, right)

    left_is_the = left.lower().startswith("the ")
    right_is_the = right.lower().startswith("the ")

    if left_is_the and not right_is_the:
        return (left, right)

    query_norm_no_the = _norm_no_the(query) if query else ""
    if (
        right_is_the
        and not left_is_the
        and len(right_norm.split()) <= 3
        and (not query_norm_no_the or _norm_no_the(left) != query_norm_no_the)
    ):
        return (right, left)

    if (
        query_norm_no_the
        and _norm_no_the(right) == query_norm_no_the
        and _norm_no_the(left) != query_norm_no_the
    ):
        return (right, left)

    return (left, right)


def _score_soundcloud_entry(
    query: str,
    raw_title: str,
    raw_uploader: str,
    duration: int,
    view_count: int = 0,
    like_count: int = 0,
) -> tuple[int, float, bool]:
    raw_q_tokens = _tokenize(query)
    seen_q: set[str] = set()
    q_tokens: list[str] = []
    for tok in raw_q_tokens:
        if tok not in seen_q:
            seen_q.add(tok)
            q_tokens.append(tok)
    if len(q_tokens) > 1 and "the" in q_tokens:
        q_tokens = [t for t in q_tokens if t != "the"]

    artist, title = extract_clean_artist_title(raw_title, raw_uploader, query)
    searchable_tokens = set(_tokenize(f"{raw_title} {raw_uploader}"))
    token_coverage = (
        sum(1 for t in q_tokens if t in searchable_tokens) / len(q_tokens)
        if q_tokens
        else 1.0
    )

    unwanted = count_unwanted_modifiers(query, raw_title, raw_uploader)
    is_preview = 0 < duration <= 31
    is_long_loop = duration > 540 and not bool(_ALLOW_LONG_RE.search(query))

    if is_preview:
        tier = 3
    elif token_coverage < 0.5:
        tier = 2
    elif unwanted > 0 or is_long_loop:
        tier = 1
    else:
        tier = 0

    score = 0.0
    is_exact = False
    norm_q_no_the = _norm_no_the(query)

    candidates = [artist, title, raw_uploader]
    candidates.extend(_DASH_SPLIT_RE.split(raw_title.strip()))

    if norm_q_no_the and any(_norm_no_the(seg) == norm_q_no_the for seg in candidates if seg):
        score += 50.0
        is_exact = True
    elif len(q_tokens) >= 2 and token_coverage == 1.0:
        non_benign_tokens = {
            t
            for t in _tokenize(f"{artist} {title}")
            if t not in _BENIGN_TOKENS and not _BENIGN_YEAR_RE.fullmatch(t)
        }
        if non_benign_tokens == set(q_tokens):
            score += 45.0
            is_exact = True
        else:
            score += 25.0 * (len(q_tokens) / max(len(non_benign_tokens), len(q_tokens)))

    score += 35.0 * token_coverage

    if norm_q_no_the:
        phrase_re = _tb_re(re.escape(norm_q_no_the))
        if phrase_re.search(_norm(raw_title)) or phrase_re.search(_norm(raw_uploader)):
            score += 10.0

    score -= 20.0 * unwanted
    if is_long_loop:
        score -= 25.0
    if 0 < duration < 45:
        score -= 10.0

    views = max(0, int(view_count or 0))
    likes = max(0, int(like_count or 0))
    score += 4.0 * math.log10(views + 1) + 1.5 * math.log10(likes + 1)

    return (tier, round(score, 4), is_exact)


def score_soundcloud_entry(
    query: str,
    raw_title: str,
    raw_uploader: str,
    duration: int,
    view_count: int = 0,
    like_count: int = 0,
) -> tuple[int, float]:
    """Score a SoundCloud search entry, returning (tier, score)."""
    tier, score, _is_exact = _score_soundcloud_entry(
        query,
        raw_title,
        raw_uploader,
        duration,
        view_count=view_count,
        like_count=like_count,
    )
    return (tier, score)


def _safe_int(value: object) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def rank_soundcloud_entries(
    query: str,
    entries: list[dict],
    limit: int,
    provider_name: str = "soundcloud",
) -> list[Track]:
    """Deduplicate, score, filter, and rank raw SoundCloud yt-dlp entries."""
    deduped: dict[str, dict] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        raw_id = str(entry.get("id") or entry.get("url") or "").strip()
        url = str(entry.get("webpage_url") or entry.get("url") or "").strip()
        title = str(entry.get("title") or "").strip()
        if not raw_id or not url or not title:
            continue

        prev = deduped.get(raw_id)
        if prev is None or _safe_int(entry.get("view_count")) > _safe_int(prev.get("view_count")):
            deduped[raw_id] = entry

    scored: list[tuple[int, float, Track]] = []
    for raw_id, entry in deduped.items():
        url = str(entry.get("webpage_url") or entry.get("url") or "").strip()
        raw_title = str(entry.get("title") or "").strip()
        raw_uploader = str(
            entry.get("artist")
            or entry.get("uploader")
            or entry.get("channel")
            or ""
        ).strip()
        duration = parse_duration(entry.get("duration"))
        view_count = _safe_int(entry.get("view_count"))
        like_count = _safe_int(entry.get("like_count"))
        thumbnail_url = entry.get("thumbnail")

        tier, score, _is_exact = _score_soundcloud_entry(
            query,
            raw_title,
            raw_uploader,
            duration,
            view_count=view_count,
            like_count=like_count,
        )
        artist, clean_title = extract_clean_artist_title(raw_title, raw_uploader, query)
        track = Track(
            key=make_track_key(provider_name, raw_id),
            raw_id=raw_id,
            provider=provider_name,
            title=clean_title,
            artist=artist,
            duration=duration,
            url=url,
            thumbnail_url=str(thumbnail_url) if thumbnail_url else None,
        )
        scored.append((tier, score, track))

    if any(t < 3 for t, _s, _tr in scored):
        scored = [item for item in scored if item[0] < 3]
    if sum(1 for t, _s, _tr in scored if t <= 1) >= 3:
        scored = [item for item in scored if item[0] <= 1]
    if sum(1 for t, _s, _tr in scored if t == 0) >= 6:
        scored = [item for item in scored if item[0] == 0]

    scored.sort(key=lambda item: (item[0], -item[1]))

    seen_durations: dict[tuple[str, str], list[int]] = {}
    result: list[Track] = []
    for _tier, _score, track in scored:
        title_key = _norm_no_parens(track.title)
        if title_key:
            content_key = (_norm_no_the(track.artist), title_key)
            prev_durations = seen_durations.setdefault(content_key, [])
            if any(abs(track.duration - prev_dur) <= 6 for prev_dur in prev_durations):
                continue
            prev_durations.append(track.duration)
        result.append(track)
        if len(result) >= limit:
            break

    return result


class _QuietLogger:
    def debug(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        LOGGER.debug("yt-dlp scsearch warning: %s", msg)

    def error(self, msg: str) -> None:
        LOGGER.debug("yt-dlp scsearch error: %s", msg)


class SoundCloudProvider(MusicProvider):
    name = "soundcloud"

    def __init__(self, proxy_url: str | None = None) -> None:
        self._proxy_url = proxy_url

    def _search_sync(self, query: str, limit: int) -> list[Track]:
        fetch_limit = max(40, min(limit * 2, 50))
        ydl_opts: dict = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "extract_flat": True,
            "ignoreerrors": True,
            "socket_timeout": 15,
            "logger": _QuietLogger(),
        }
        if self._proxy_url:
            ydl_opts["proxy"] = self._proxy_url

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(f"scsearch{fetch_limit}:{query}", download=False)
            entries: list[dict] = list((info or {}).get("entries") or [])

            exact_tier0_count = 0
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                raw_title = str(entry.get("title") or "").strip()
                if not raw_title:
                    continue
                raw_uploader = str(
                    entry.get("artist")
                    or entry.get("uploader")
                    or entry.get("channel")
                    or ""
                ).strip()
                tier, _score, is_exact = _score_soundcloud_entry(
                    query,
                    raw_title,
                    raw_uploader,
                    parse_duration(entry.get("duration")),
                    view_count=_safe_int(entry.get("view_count")),
                    like_count=_safe_int(entry.get("like_count")),
                )
                if tier == 0 and is_exact:
                    exact_tier0_count += 1

            words = query.split()
            if (
                exact_tier0_count < 6
                and 1 <= len(words) <= 2
                and all(ch.isascii() and (ch.isalnum() or ch.isspace()) for ch in query)
                and not query.lower().startswith("the ")
                and count_unwanted_modifiers("", query) == 0
            ):
                try:
                    the_info = ydl.extract_info(f"scsearch20:the {query}", download=False)
                    if the_info and "entries" in the_info:
                        entries.extend(the_info.get("entries") or [])
                except Exception:
                    pass

        return rank_soundcloud_entries(query, entries, limit, provider_name=self.name)

    async def search(self, query: str, limit: int = 24) -> list[Track]:
        return await asyncio.to_thread(self._search_sync, query, limit)
