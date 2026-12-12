"""Query intelligence: URL detection, RU <-> EN layout fix, phonetic transliteration & tracklists."""

from __future__ import annotations

import re

_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)

_EN_TO_RU_MAP: dict[str, str] = str.maketrans(
    "`qwertyuiop[]asdfghjkl;'zxcvbnm,./~QWERTYUIOP{}ASDFGHJKL:\"ZXCVBNM<>?",
    "ёйцукенгшщзхъфывапролджэячсмитьбю.ЁЙЦУКЕНГШЩЗХЪФЫВАПРОЛДЖЭЯЧСМИТЬБЮ,",
)

_RU_TO_EN_MAP: dict[str, str] = str.maketrans(
    "ёйцукенгшщзхъфывапролджэячсмитьбюЁЙЦУКЕНГШЩЗХЪФЫВАПРОЛДЖЭЯЧСМИТЬБЮ",
    "`qwertyuiop[]asdfghjkl;'zxcvbnm,.~QWERTYUIOP{}ASDFGHJKL:\"ZXCVBNM<>",
)

_RU_VOWELS = set("аеёиоуыэюя")
_EN_VOWELS = set("aeiou")
_RU_WEIRD_KEYS = set("[]';,.`")
_RU_BAD_CLUSTERS = re.compile(r"[ъь]{2}|^[ъь]|[^а-яё][ъь]|жы|шы", re.I)
_EN_CONSONANT_RUN = re.compile(r"[bcdfghjklmnpqrstvwxyz]{4,}", re.I)
_RU_CONSONANT_RUN = re.compile(r"[бвгджзклмнпрстфхцчшщ]{5,}", re.I)
_UNNATURAL_EN_RE = re.compile(r"(?:[bcdfghjklmnpqrstvwxz]j\b|irf\b|byj\b|bnt\b|zcr)", re.I)
_UNNATURAL_RU_RE = re.compile(r"(?:уы\b|фед|цру|пщщ|тшп|йцу|шп\b)", re.I)

_TRACKLIST_PREFIX_RE = re.compile(r"^\s*(?:\d{1,2}[.)\]]|[-—–•*🎵🎶▶️])\s*")

# Popular international & CIS artists frequently typed phonetically in Russian or Latin
_ARTIST_ALIASES: tuple[tuple[str, str], ...] = (
    ("билли айлиш", "Billie Eilish"),
    ("били айлиш", "Billie Eilish"),
    ("викенд", "The Weeknd"),
    ("зе викенд", "The Weeknd"),
    ("эминем", "Eminem"),
    ("имаджин драгонс", "Imagine Dragons"),
    ("имэджин дрэгонс", "Imagine Dragons"),
    ("рамштайн", "Rammstein"),
    ("раммштайн", "Rammstein"),
    ("депеш мод", "Depeche Mode"),
    ("нирвана", "Nirvana"),
    ("лану дель рей", "Lana Del Rey"),
    ("лана дель рей", "Lana Del Rey"),
    ("линк ин парк", "Linkin Park"),
    ("линкин парк", "Linkin Park"),
    ("тэйлор свифт", "Taylor Swift"),
    ("тейлор свифт", "Taylor Swift"),
    ("адель", "Adele"),
    ("риана", "Rihanna"),
    ("рианна", "Rihanna"),
    ("дрейк", "Drake"),
    ("канье уэст", "Kanye West"),
    ("канье вест", "Kanye West"),
    ("трэвис скотт", "Travis Scott"),
    ("тревис скотт", "Travis Scott"),
    ("пост малон", "Post Malone"),
    ("эд ширан", "Ed Sheeran"),
    ("бруно марс", "Bruno Mars"),
    ("дуа липа", "Dua Lipa"),
    ("колдплей", "Coldplay"),
    ("металлика", "Metallica"),
    ("квин", "Queen"),
    ("битлз", "The Beatles"),
    ("майкл джексон", "Michael Jackson"),
    ("дафт панк", "Daft Punk"),
    ("авичи", "Avicii"),
    ("скриптонит", "Скриптонит"),
    ("макан", "MACAN"),
    ("мияги", "Miyagi"),
    ("миаги", "Miyagi"),
    ("моргенштерн", "MORGENSHTERN"),
    ("инстасамка", "INSTASAMKA"),
    ("фараон", "PHARAOH"),
    ("ог буда", "OG Buda"),
    ("кизару", "kizaru"),
    ("биг бейби тейп", "Big Baby Tape"),
    ("тейп", "Big Baby Tape"),
    ("король и шут", "Король и Шут"),
    ("киш", "Король и Шут"),
    ("земфира", "Земфира"),
    ("kino", "Кино"),
    ("korol i shut", "Король и Шут"),
    ("skriptonit", "Скриптонит"),
    ("basta", "Баста"),
    ("zemfira", "Земфира"),
    ("sektor gaza", "Сектор Газа"),
    ("lube", "Любэ"),
    ("ruki vverh", "Руки Вверх"),
)

_RU_TO_LATIN_PHONETIC: dict[str, str] = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "yo",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


def extract_first_url(text: str) -> str | None:
    """Return the first HTTP(S) URL found in text, stripped of trailing punctuation."""
    match = _URL_RE.search(text or "")
    if not match:
        return None
    return match.group(0).rstrip(").,]}>\"'")


def extract_tracklist_lines(text: str, max_items: int = 12) -> list[str]:
    """Detect a multi-line pasted tracklist (2..max_items song lines, no URLs).

    Returns clean list of search queries, or empty list if input is a single query.
    """
    if not text or "\n" not in text:
        return []
    if extract_first_url(text):
        return []

    raw_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(raw_lines) < 2:
        return []

    cleaned: list[str] = []
    seen: set[str] = set()
    for line in raw_lines:
        item = _TRACKLIST_PREFIX_RE.sub("", line).strip()
        item = " ".join(item.split())
        if len(item) < 2 or len(item) > 120:
            continue
        key = item.lower()
        if key not in seen:
            seen.add(key)
            cleaned.append(item)
        if len(cleaned) >= max_items:
            break

    return cleaned if len(cleaned) >= 2 else []


def transliterate_ru_to_latin(text: str) -> str:
    """Convert Cyrillic text to clean phonetic Latin (e.g. 'эминем' -> 'eminem')."""
    out: list[str] = []
    for ch in text:
        low = ch.lower()
        mapped = _RU_TO_LATIN_PHONETIC.get(low)
        if mapped is not None:
            out.append(mapped.capitalize() if ch.isupper() and mapped else mapped)
        else:
            out.append(ch)
    return "".join(out)


def suggest_alias_or_translit(query: str) -> str | None:
    """Map phonetic artist aliases or Cyrillic phonetic spelling to canonical query."""
    cleaned = " ".join((query or "").strip().split())
    if len(cleaned) < 3 or extract_first_url(cleaned):
        return None

    low = cleaned.lower()
    for alias, canonical in _ARTIST_ALIASES:
        if low == alias:
            return canonical if canonical.lower() != low else None
        if low.startswith(alias + " "):
            rest = cleaned[len(alias) :].strip()
            candidate = f"{canonical} {rest}".strip()
            if candidate.lower() != low:
                return candidate

    # Fix Ed Sheeran typo in alias map safety & general phonetic fallback for Cyrillic
    has_cyr = any("а" <= ch.lower() <= "я" or ch.lower() == "ё" for ch in cleaned)
    has_latin = any("a" <= ch.lower() <= "z" for ch in cleaned)
    if has_cyr and not has_latin:
        latin = transliterate_ru_to_latin(cleaned)
        if latin and latin.lower() != low:
            return latin
    return None


def convert_en_to_ru(text: str) -> str:
    return text.translate(_EN_TO_RU_MAP)


def convert_ru_to_en(text: str) -> str:
    return text.translate(_RU_TO_EN_MAP)


def _vowel_ratio(text: str, vowels: set[str]) -> float:
    letters = [ch for ch in text.lower() if ch.isalpha()]
    if not letters:
        return 0.0
    return sum(1 for ch in letters if ch in vowels) / len(letters)


def fallback_layout_fix(query: str) -> str | None:
    """Convert layout unconditionally when a search yields no good hits (if plausible)."""
    cleaned = " ".join((query or "").strip().split())
    if len(cleaned) < 3 or extract_first_url(cleaned):
        return None

    has_latin = any("a" <= ch.lower() <= "z" for ch in cleaned)
    has_cyr = any("а" <= ch.lower() <= "я" or ch.lower() == "ё" for ch in cleaned)
    if has_latin and has_cyr:
        return None

    if has_latin:
        candidate = convert_en_to_ru(cleaned)
        if _RU_BAD_CLUSTERS.search(candidate) or _RU_CONSONANT_RUN.search(candidate):
            return None
        if _vowel_ratio(candidate, _RU_VOWELS) >= 0.2:
            return candidate
        return None

    if has_cyr:
        candidate = convert_ru_to_en(cleaned)
        if not all(
            ch.isascii() and (ch.isalnum() or ch.isspace() or ch in "-'")
            for ch in candidate
        ):
            return None
        if _EN_CONSONANT_RUN.search(candidate):
            return None
        if _vowel_ratio(candidate, _EN_VOWELS | {"y"}) >= 0.2:
            return candidate
        return None

    return None


def suggest_layout_fix(query: str) -> str | None:
    """Proactively detect strong RU <-> EN wrong-keyboard-layout queries before search."""
    cleaned = " ".join((query or "").strip().split())
    if len(cleaned) < 3 or extract_first_url(cleaned):
        return None

    has_latin = any("a" <= ch.lower() <= "z" for ch in cleaned)
    has_cyr = any("а" <= ch.lower() <= "я" or ch.lower() == "ё" for ch in cleaned)
    if has_latin and has_cyr:
        return None

    if has_latin:
        candidate = convert_en_to_ru(cleaned)
        if _RU_BAD_CLUSTERS.search(candidate) or _RU_CONSONANT_RUN.search(candidate):
            return None
        en_v = _vowel_ratio(cleaned, _EN_VOWELS)
        ru_v = _vowel_ratio(candidate, _RU_VOWELS)
        has_layout_punct = any(ch in _RU_WEIRD_KEYS for ch in cleaned)
        long_en_cons = bool(_EN_CONSONANT_RUN.search(cleaned))
        unnatural_en = bool(_UNNATURAL_EN_RE.search(cleaned))

        if has_layout_punct and ru_v >= 0.2:
            return candidate
        if (en_v < 0.12 or long_en_cons or unnatural_en) and ru_v >= 0.25:
            return candidate
        return None

    if has_cyr:
        candidate = convert_ru_to_en(cleaned)
        if not all(
            ch.isascii() and (ch.isalnum() or ch.isspace() or ch in "-'")
            for ch in candidate
        ):
            return None
        ru_v = _vowel_ratio(cleaned, _RU_VOWELS)
        en_v = _vowel_ratio(candidate, _EN_VOWELS | {"y"})
        long_ru_cons = bool(_RU_CONSONANT_RUN.search(cleaned))
        long_en_cons = bool(_EN_CONSONANT_RUN.search(candidate))
        has_weird_ru = bool(_RU_BAD_CLUSTERS.search(cleaned))
        unnatural_ru = bool(_UNNATURAL_RU_RE.search(cleaned))

        if long_en_cons:
            return None
        if (has_weird_ru or ru_v < 0.15 or long_ru_cons or unnatural_ru) and en_v >= 0.25:
            return candidate
        return None

    return None
