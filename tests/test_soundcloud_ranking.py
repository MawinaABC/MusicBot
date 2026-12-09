"""Deterministic unit tests for SoundCloud search ranking and title/artist cleaning."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from src.providers.soundcloud import (
    SoundCloudProvider,
    count_unwanted_modifiers,
    extract_clean_artist_title,
    rank_soundcloud_entries,
    score_soundcloud_entry,
)


def _entry(
    raw_id: str,
    title: str,
    uploader: str,
    duration: int,
    view_count: int = 0,
    like_count: int = 0,
) -> dict:
    return {
        "id": raw_id,
        "webpage_url": f"https://soundcloud.com/{uploader.lower().replace(' ', '-')}/{raw_id}",
        "title": title,
        "uploader": uploader,
        "duration": duration,
        "view_count": view_count,
        "like_count": like_count,
    }


def test_beatles_real_world_ranking_and_cleaning() -> None:
    entries = [
        _entry("bb1", "Black Beatles", "Rae Sremmurd", 968, 8_500_000),
        _entry("bb2", "Rae Sremmurd - Black Beatles", "transient", 600, 5_000_000),
        _entry("bb3", "Black Beatles Remix", "EsDeeKid", 155, 3_000_000),
        _entry("bb4", "Black Beatles (SLOWED + REVERB)", "PROD.DISTROCTORE", 319, 2_000_000),
        _entry("bb5", "BLACK BEATLES HARDSTYLE - SLOWED", "RXHAWS", 124, 1_500_000),
        _entry("bb6", "Black Beatles", "Leo Walt", 164, 800_000),
        _entry("unrel1", "أغنية عربية جميلة", "ArabicArtist", 210, 1_200_000),
        _entry("unrel2", "한국 노래 발라드", "KoreanSinger", 195, 950_000),
        _entry("prev1", "The Beatles - Hey Jude", "The Beatles", 30, 5_000_000),
        _entry("c1", "Let it be - The Beatles", "Soundrift Band", 234, 2_890_000),
        _entry("c2", "Yesterday - The Beatles", "Eventide Drive", 128, 2_460_000),
        _entry("c3", "And I Love Her - The Beatles", "ECORADIOCHILE", 157, 938_000),
        _entry("c4", "The Beatles - Eleanor Rigby", "Bowl Of Chowda", 124, 754_000),
        _entry("c5", "The Beatles - Strawberry Fields Forever", "chiara", 191, 471_000),
        _entry("c6", "The Beatles - If I Fell", "LilihMuflihah", 141, 380_000),
        _entry("c7", "Twist And Shout", "Beatles", 163, 271_000),
    ]

    ranked = rank_soundcloud_entries("beatles", entries, limit=10)
    top6 = ranked[:6]
    assert len(top6) == 6

    top6_ids = {t.raw_id for t in top6}
    assert top6_ids.issubset({"c1", "c2", "c3", "c4", "c5", "c6", "c7"})
    assert top6_ids.isdisjoint({"bb1", "bb2", "bb3", "bb4", "bb5", "bb6", "unrel1", "unrel2", "prev1"})

    for track in top6:
        assert track.artist in {"The Beatles", "Beatles"}
        assert "Soundrift Band" not in track.artist
        assert "Eventide Drive" not in track.artist
        assert "black beatles" not in track.title.lower()

    by_id = {t.raw_id: t for t in top6}
    assert by_id["c1"].artist == "The Beatles"
    assert by_id["c1"].title == "Let it be"
    assert by_id["c2"].artist == "The Beatles"
    assert by_id["c2"].title == "Yesterday"


def test_beatles_yesterday_deduplication_and_variant_demotion() -> None:
    entries = [
        _entry("y_hi", "Yesterday - The Beatles", "Eventide Drive", 128, 2_460_000),
        _entry("y_lo", "Yesterday - The Beatles", "SomeRepost", 127, 40_000),
        _entry("y_cov", "The Beatles - Yesterday (Cover)", "AcousticGuy", 130, 500_000),
        _entry("y_inst", "The Beatles - Yesterday (Instrumental)", "BackingTracks", 128, 300_000),
        _entry("y_slow", "The Beatles - Yesterday (Slowed + Reverb)", "VibeEdits", 150, 400_000),
        _entry("y_loop", "The Beatles - Yesterday 1 Hour Loop", "LoopChannel", 3600, 600_000),
    ]

    ranked = rank_soundcloud_entries("beatles yesterday", entries, limit=10)
    assert ranked[0].raw_id == "y_hi"
    assert ranked[0].artist == "The Beatles"
    assert ranked[0].title == "Yesterday"

    ranked_ids = [t.raw_id for t in ranked]
    assert "y_lo" not in ranked_ids
    for variant_id in ("y_cov", "y_inst", "y_slow", "y_loop"):
        if variant_id in ranked_ids:
            assert ranked_ids.index(variant_id) > 0


def test_explicit_modifier_preservation_and_long_tracks() -> None:
    assert count_unwanted_modifiers("black beatles remix", "Black Beatles Remix") == 0
    assert (
        count_unwanted_modifiers(
            "black beatles remix", "Black Beatles Remix (SLOWED + REVERB)"
        )
        == 2
    )

    remix_entries = [
        _entry("plain", "Black Beatles", "Rae Sremmurd", 291, 5_000_000),
        _entry("slowed_rmx", "Black Beatles Remix (SLOWED + REVERB)", "DJEdit", 200, 4_000_000),
        _entry("rmx", "Black Beatles Remix", "EsDeeKid", 155, 1_000_000),
    ]
    ranked_remix = rank_soundcloud_entries("black beatles remix", remix_entries, limit=10)
    assert ranked_remix[0].raw_id == "rmx"

    bb_entries = [
        _entry("loop16", "Black Beatles", "Rae Sremmurd", 968, 8_500_000),
        _entry("normal", "Black Beatles", "Rae Sremmurd", 291, 1_000_000),
    ]
    ranked_bb = rank_soundcloud_entries("black beatles", bb_entries, limit=10)
    assert ranked_bb[0].raw_id == "normal"

    tier_hour, _ = score_soundcloud_entry(
        "beatles 1 hour", "Beatles 1 Hour Mix", "MixChannel", duration=3600, view_count=100_000
    )
    assert tier_hour == 0

    tier_mix, _ = score_soundcloud_entry(
        "techno mix", "Dark Techno Mix", "TechnoDJ", duration=1800, view_count=100_000
    )
    assert tier_mix == 0


def test_cyrillic_queries() -> None:
    entries = [
        _entry("cov", "Кино - Кукушка (Cover)", "CoverArtist", 380, 900_000),
        _entry("kar", "Кино - Кукушка (Караоке)", "KaraokeRu", 395, 700_000),
        _entry("rmx", "Кино - Кукушка (Remix)", "ClubDJ", 240, 800_000),
        _entry("orig", "Кино - Кукушка", "Кино", 400, 500_000),
    ]

    ranked = rank_soundcloud_entries("кукушка кино", entries, limit=10)
    assert ranked[0].raw_id == "orig"

    assert extract_clean_artist_title("Кукушка - Кино", "SomeUploader", "кино") == (
        "Кино",
        "Кукушка",
    )


def test_extract_clean_artist_title_and_modifier_edge_cases() -> None:
    assert extract_clean_artist_title(
        "Let it be - The Beatles", "Soundrift Band", "beatles"
    ) == ("The Beatles", "Let it be")

    assert extract_clean_artist_title(
        "The Beatles - Yesterday", "chiara", "yesterday"
    ) == ("The Beatles", "Yesterday")

    assert extract_clean_artist_title(
        "Queen - The Show Must Go On", "ClassicRock", "queen"
    ) == ("Queen", "The Show Must Go On")

    assert extract_clean_artist_title(
        "BLACK BEATLES HARDSTYLE - SLOWED", "RXHAWS", "beatles"
    ) == ("RXHAWS", "BLACK BEATLES HARDSTYLE - SLOWED")

    assert count_unwanted_modifiers("beatles", "Live and Let Die") == 0
    assert count_unwanted_modifiers("beatles", "Song (Radio Edit)") == 0


def _make_mock_ydl(responses: dict[str, list[dict]]) -> tuple[MagicMock, list[str]]:
    calls: list[str] = []
    ydl_instance = MagicMock()

    def _extract_info(search_expr: str, download: bool = False) -> dict:
        calls.append(search_expr)
        return {"entries": responses.get(search_expr, [])}

    ydl_instance.extract_info.side_effect = _extract_info
    ydl_cm = MagicMock()
    ydl_cm.__enter__.return_value = ydl_instance
    ydl_cm.__exit__.return_value = False
    return ydl_cm, calls


def test_supplemental_the_query_triggered_when_few_exact_hits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = {
        "scsearch40:beatles": [
            _entry("p1", "Let it be - The Beatles", "Soundrift Band", 234, 2_890_000),
            _entry("p2", "Black Beatles", "Leo Walt", 164, 800_000),
        ],
        "scsearch20:the beatles": [
            _entry("s1", "Yesterday - The Beatles", "Eventide Drive", 128, 2_460_000),
            _entry("s2", "The Beatles - Eleanor Rigby", "Bowl Of Chowda", 124, 754_000),
        ],
    }
    ydl_cm, calls = _make_mock_ydl(responses)
    monkeypatch.setattr("src.providers.soundcloud.yt_dlp.YoutubeDL", lambda opts: ydl_cm)

    tracks = SoundCloudProvider()._search_sync("beatles", limit=10)
    assert calls == ["scsearch40:beatles", "scsearch20:the beatles"]
    assert {"p1", "s1", "s2"}.issubset({t.raw_id for t in tracks})


@pytest.mark.parametrize(
    ("query", "primary_entries"),
    [
        (
            "beatles",
            [
                _entry(f"e{i}", f"Track {i} - The Beatles", f"Uploader{i}", 180, 100_000)
                for i in range(6)
            ],
        ),
        (
            "кино",
            [_entry("k1", "Кино - Кукушка", "Кино", 400, 500_000)],
        ),
        (
            "the beatles",
            [_entry("tb1", "The Beatles - Yesterday", "Uploader", 128, 500_000)],
        ),
        (
            "let it be",
            [_entry("lib1", "Let it be - The Beatles", "Uploader", 234, 500_000)],
        ),
    ],
)
def test_supplemental_the_query_not_triggered(
    monkeypatch: pytest.MonkeyPatch,
    query: str,
    primary_entries: list[dict],
) -> None:
    responses = {f"scsearch40:{query}": primary_entries}
    ydl_cm, calls = _make_mock_ydl(responses)
    monkeypatch.setattr("src.providers.soundcloud.yt_dlp.YoutubeDL", lambda opts: ydl_cm)

    SoundCloudProvider()._search_sync(query, limit=10)
    assert calls == [f"scsearch40:{query}"]
