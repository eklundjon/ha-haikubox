"""Tests for the coordinator's pure parsing/sanitizing helpers."""

from __future__ import annotations

from custom_components.haikubox.normalize import (
    _build_recent_events,
    _first_seen_per_species,
    _latest_wav_by_species,
    _moment,
    _normalise_detections,
    _sanitize_daily_counts,
    clip_ref,
)


def test_first_seen_picks_earliest_and_skips_soundscape() -> None:
    raw = {
        "detections": [
            {"cn": "Robin", "spCode": "amerob", "dt": "2026-06-01T10:00:00Z"},
            {"cn": "Robin", "spCode": "amerob", "dt": "2026-06-01T08:00:00Z"},  # earlier
            {"cn": "soundscape", "spCode": "soundscape", "dt": "2026-06-01T07:00:00Z"},
            {"cn": "Owl", "spCode": "brdowl", "dt": "not-a-date"},  # unparseable
        ]
    }
    assert _first_seen_per_species(raw) == {"Robin": "2026-06-01T08:00:00Z"}


def test_first_seen_handles_bad_shapes() -> None:
    assert _first_seen_per_species(None) == {}
    assert _first_seen_per_species({"detections": "nope"}) == {}
    assert _first_seen_per_species({}) == {}


def test_sanitize_keeps_valid_and_coerces_counts() -> None:
    raw = {
        "2026-06-01": {"Robin": 5, "Owl": "2"},  # str count -> int
        "not-a-date": {"X": 1},  # bad date key dropped
        "2026-06-02": "not-a-dict",  # bad value dropped
        "2026-06-03": {"Robin": 3, 99: 1, "Bad": "x"},  # non-str key / bad count dropped
    }
    assert _sanitize_daily_counts(raw) == {
        "2026-06-01": {"Robin": 5, "Owl": 2},
        "2026-06-03": {"Robin": 3},
    }


def test_sanitize_non_dict_returns_empty() -> None:
    assert _sanitize_daily_counts("nope") == {}
    assert _sanitize_daily_counts(None) == {}


_CLIP = "https://s3.us-east-005.backblazeb2.com/b/348518979FA0_1797571100.flac?X-Amz-Signature=abc"


def test_clip_ref_appends_a_positive_offset() -> None:
    assert clip_ref({"wav": _CLIP, "offset": 14.0}) == f"{_CLIP}#t=14"
    assert clip_ref({"wav": _CLIP, "offset": 2.75}) == f"{_CLIP}#t=2.75"


def test_clip_ref_leaves_offset_zero_and_odd_values_alone() -> None:
    assert clip_ref({"wav": _CLIP, "offset": 0.0}) == _CLIP
    assert clip_ref({"wav": _CLIP}) == _CLIP
    assert clip_ref({"wav": _CLIP, "offset": None}) == _CLIP
    assert clip_ref({"wav": _CLIP, "offset": "junk"}) == _CLIP
    assert clip_ref({"wav": _CLIP, "offset": -3}) == _CLIP
    assert clip_ref({"offset": 5}) is None
    assert clip_ref({"wav": ""}) is None


def test_latest_wav_by_species_carries_the_offset() -> None:
    raw = {
        "detections": [
            {"spCode": "daejun", "dt": "2026-12-17T21:56:43Z", "wav": _CLIP, "offset": 25.25},
            {"spCode": "daejun", "dt": "2026-12-17T21:57:44Z", "wav": _CLIP, "offset": 26.5},
            {"spCode": "haiwoo", "dt": "2026-12-17T21:57:43Z", "wav": _CLIP, "offset": 0},
        ]
    }
    assert _latest_wav_by_species(raw) == {
        "daejun": f"{_CLIP}#t=26.5",  # the newer of the two
        "haiwoo": _CLIP,
    }


def test_null_names_read_as_unknown() -> None:
    """A present-but-null common or scientific name reads as missing instead of
    raising on .lower()."""
    raw = {"detections": [{"cn": None, "sn": None, "spCode": "xxxxxx", "dt": "2026-06-01T08:00:00Z"}]}
    assert _first_seen_per_species(raw) == {"Unknown": "2026-06-01T08:00:00Z"}
    [rec] = _normalise_detections(raw)
    assert (rec["species"], rec["scientific_name"]) == ("Unknown", "")
    [ev] = _build_recent_events(raw, {}, 0, lambda code: None, 5)
    assert (ev["species"], ev["scientific_name"]) == ("Unknown", "")


# The API leaves the fraction off when it's zero, so one second's detections
# can come as "...:44Z" and "...:44.5Z". As strings, "." sorts before "Z".
_WHOLE = "2026-12-17T21:57:44Z"
_LATER = "2026-12-17T21:57:44.500000Z"


def test_moment_orders_by_time_not_by_string() -> None:
    assert _LATER < _WHOLE
    assert _moment(_LATER) > _moment(_WHOLE)
    assert sorted([None, _WHOLE, "junk", _LATER], key=_moment, reverse=True)[:2] == [
        _LATER,
        _WHOLE,
    ]


def test_latest_wav_and_recent_events_order_within_a_second() -> None:
    raw = {
        "detections": [
            {"cn": "Robin", "spCode": "amerob", "dt": _LATER, "wav": f"{_CLIP}?b"},
            {"cn": "Robin", "spCode": "amerob", "dt": _WHOLE, "wav": f"{_CLIP}?a"},
        ]
    }
    assert _latest_wav_by_species(raw) == {"amerob": f"{_CLIP}?b"}
    events = _build_recent_events(raw, {}, 0, lambda code: None, 5)
    assert [e["last_seen"] for e in events] == [_LATER, _WHOLE]
