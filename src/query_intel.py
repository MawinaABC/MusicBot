"""Query intelligence: URL detection and RU <-> EN keyboard layout auto-correction."""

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


def extract_first_url(text: str) -> str | None:
    """Return the first HTTP(S) URL found in text, stripped of trailing punctuation."""
    match = _URL_RE.search(text or "")
    if not match:
        return None
    return match.group(0).rstrip(").,]}>\"'")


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
