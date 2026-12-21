"""Bat support in a full poll: bats stay out of every bird figure, and with bat
support on they get their own records, sensors' data and events."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.core import HomeAssistant, callback

from custom_components.haikubox import bats
from custom_components.haikubox.const import (
    CONF_BAT_SUPPORT,
    CONF_NOTABLE_RARITY_WEIGHT,
    CONF_WATCHED_SPECIES,
    EVENT_HAIKUBOX,
)

from .coordinator_helpers import add_entry, make_coordinator

SERIAL = "E4B063BBB044"
# A fixed clock, 18:00 UTC (midday across the Americas, clear of both UTC and
# local midnight): the coordinator reads the clock, so a run that straddled
# midnight used to count a day off from these fixtures.
_NOW = datetime(2026, 6, 15, 18, 0, tzinfo=UTC)
_TODAY = _NOW.date()


@pytest.fixture(autouse=True)
def _frozen_clock(freezer) -> None:
    freezer.move_to(_NOW)


def _iso(minutes_ago: int) -> str:
    return (_NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


# Shaped like a real bat-capable box's /detections: bats share the feed and the
# fields, told apart only by their codes.
_DETECTIONS = {"detections": [
    {"cn": "Fringed Myotis", "sn": "Myotis thysanodes", "spCode": "MYOTHY", "dt": _iso(10)},
    {"cn": "Bat", "sn": "", "spCode": "batbatbat", "dt": _iso(20)},
    {"cn": "American Robin", "sn": "Turdus migratorius", "spCode": "amerob", "dt": _iso(30)},
    {"cn": "Northern Cardinal", "sn": "Cardinalis cardinalis", "spCode": "norcar", "dt": _iso(300)},
]}

# /daily-count names only; "California Myotis" never appears in /detections, so
# only the bundled list can identify it.
_TODAY_COUNTS = {
    "American Robin": 120, "Northern Cardinal": 44,
    "Bat": 30, "Fringed Myotis": 5, "California Myotis": 2,
}
_BAT_NAMES = {"Bat", "Fringed Myotis", "California Myotis"}


@pytest.fixture(autouse=True)
def bundled_names(monkeypatch):
    monkeypatch.setattr(bats, "_BAT_NAMES", bats._read_bat_names())


@pytest.fixture
def events(hass: HomeAssistant) -> list:
    add_entry(hass, serial=SERIAL, device=True)
    captured: list = []
    hass.bus.async_listen(EVENT_HAIKUBOX, callback(lambda e: captured.append(e.data)))
    return captured


def _coordinator(hass, *, bat_support: bool, options: dict | None = None):
    c = make_coordinator(
        hass,
        options={CONF_NOTABLE_RARITY_WEIGHT: 100, **(options or {})},
        serial=SERIAL,
        data={CONF_BAT_SUPPORT: bat_support},
    )
    c._daily_counts = {
        (_TODAY - timedelta(days=n)).isoformat(): {
            "American Robin": 80, "Northern Cardinal": 30, "Bat": 40, "California Myotis": 3,
        }
        for n in range(1, 9)
    }
    c._backfill_complete = True
    c._backfill_cursor = (_TODAY - timedelta(days=9)).isoformat()
    c._backfill_misses = 14

    async def fake_detections(hours):
        return _DETECTIONS

    async def fake_daily_count(date_str):
        if date_str == _TODAY.isoformat():
            return dict(_TODAY_COUNTS)
        return c._daily_counts.get(date_str, {})


    c._api.fetch_detections = fake_detections
    c._api.fetch_daily_count = fake_daily_count
    return c


def _species(records) -> set[str]:
    return {r["species"] for r in records or []}


def _assert_bird_figures_exclude_bats(data, c) -> None:
    assert data["today_total"] == 164
    assert set(data["today_species"]) == {"American Robin", "Northern Cardinal"}
    for key in ("recent_detections", "daily_top_species", "notable_detections",
                "rarest_species", "yearly_top_species", "new_detections", "detections_24h"):
        assert not _species(data[key]) & _BAT_NAMES, key
    assert not set(c._baseline_ranks) & _BAT_NAMES
    assert data["lifetime_species_count"] == 2


async def test_bats_ignored_without_bat_support(hass: HomeAssistant, events) -> None:
    c = _coordinator(hass, bat_support=False)
    data = await c._async_update_data()

    _assert_bird_figures_exclude_bats(data, c)
    assert data["last_detection"]["species"] == "American Robin"
    assert not _species(data["recent_events"]) & _BAT_NAMES
    assert data["bats_today"] == []
    assert data["bat_today_total"] == 0
    assert not set(c._seen_species) & _BAT_NAMES
    assert not set(c.known_species) & _BAT_NAMES


async def test_bat_support_adds_bat_data(hass: HomeAssistant, events) -> None:
    c = _coordinator(hass, bat_support=True)
    data = await c._async_update_data()

    _assert_bird_figures_exclude_bats(data, c)

    # last_detection is whatever was heard last, now a bat; the per-class
    # records split it out.
    assert data["last_detection"]["species"] == "Fringed Myotis"
    assert data["last_detection"]["classification"] == "bat"
    assert data["last_bird_detection"]["species"] == "American Robin"
    assert data["last_bat_detection"]["species"] == "Fringed Myotis"

    # Today's bats by true count, from /daily-count, including one known only
    # from the bundled list.
    assert [(r["species"], r["count"]) for r in data["bats_today"]] == [
        ("Bat", 30), ("Fringed Myotis", 5), ("California Myotis", 2),
    ]
    assert data["bat_today_total"] == 37

    # Bats are in the first-seen log (so new_species can fire for them) and
    # the watch-list picker, but not in the bird lifetime count.
    assert {"Bat", "Fringed Myotis", "California Myotis"} <= set(c._seen_species)
    assert {"Bat", "Fringed Myotis"} <= set(c.known_species)

    # Bird reference links and audio are dropped for bats; Wikipedia stays.
    bat = data["last_bat_detection"]
    assert bat["ebird_url"] is None
    assert bat["allaboutbirds_url"] is None
    assert bat["macaulay_url"] is None
    assert bat["wikipedia_url"]
    assert bat["audio_url"] is None
    assert data["last_bird_detection"]["ebird_url"]

    # The first poll establishes baselines without firing anything.
    await hass.async_block_till_done()
    assert events == []


async def test_new_bat_species_fires_new_species(hass: HomeAssistant, events) -> None:
    c = _coordinator(hass, bat_support=True)
    await c._async_update_data()

    _DETECTIONS["detections"].append(
        {"cn": "Hoary Bat", "sn": "Lasiurus cinereus", "spCode": "LASCIN", "dt": _iso(5)}
    )
    try:
        await c._async_update_data()
    finally:
        _DETECTIONS["detections"].pop()
    await hass.async_block_till_done()

    fired = [e for e in events if e["type"] == "new_species"]
    assert [e["species"] for e in fired] == ["Hoary Bat"]
    assert fired[0]["classification"] == "bat"
    assert fired[0]["ebird_url"] is None


async def test_watched_bat_fires_watched_species(hass: HomeAssistant, events) -> None:
    c = _coordinator(hass, bat_support=True, options={CONF_WATCHED_SPECIES: ["Bat"]})
    c._prev_recent_bats = set()  # not the first poll of the session
    await c._async_update_data()
    await hass.async_block_till_done()

    watched = [e for e in events if e["type"] == "watched_species"]
    assert [e["species"] for e in watched] == ["Bat"]


@pytest.mark.parametrize(
    ("prior_minutes_ago", "fires"),
    [
        (240, True),   # bats return after nearly four quiet hours
        (45, False),   # the previous bat was only 35 minutes before this one
        (None, False), # no previous bat: this poll only sets the baseline
    ],
)
async def test_bat_activity(hass: HomeAssistant, events, prior_minutes_ago, fires) -> None:
    c = _coordinator(hass, bat_support=True)
    if prior_minutes_ago is not None:
        c._last_by_class["bat"] = {
            "species": "Bat", "sp_code": "batbatbat", "classification": "bat",
            "last_seen": _iso(prior_minutes_ago),
        }
    await c._async_update_data()
    await hass.async_block_till_done()

    activity = [e for e in events if e["type"] == "bat_activity"]
    if not fires:
        assert activity == []
        return
    assert len(activity) == 1
    assert activity[0]["species"] == "Fringed Myotis"  # the newest bat
    assert activity[0]["count"] == 2                   # both bats since the prior one
    assert activity[0]["quiet_minutes"] == prior_minutes_ago - 20
    assert activity[0]["classification"] == "bat"


async def test_last_bird_survives_a_night_of_bats(hass: HomeAssistant, events) -> None:
    """A night of bats that pushes every bird out of the shared 50-event buffer
    leaves the last bird intact, through a restart too: it's stored on its own,
    not derived from the buffer."""
    c = _coordinator(hass, bat_support=True)
    await c._async_update_data()

    # 60 bats, all newer than the robin heard 30 minutes ago; no bird since.
    night = [
        {"cn": "Bat", "sn": "", "spCode": "batbatbat",
         "dt": (_NOW - timedelta(seconds=20 * i)).strftime("%Y-%m-%dT%H:%M:%SZ")}
        for i in range(1, 61)
    ]

    async def bats_only(hours):
        return {"detections": night}

    c._api.fetch_detections = bats_only
    data = await c._async_update_data()

    assert {e["species"] for e in c._event_buffer} <= _BAT_NAMES
    assert data["last_detection"]["species"] in _BAT_NAMES
    assert data["last_bird_detection"]["species"] == "American Robin"

    restarted = _coordinator(hass, bat_support=True)
    await restarted._async_setup()
    assert {e["species"] for e in restarted._event_buffer} <= _BAT_NAMES
    assert restarted._class_head("bird")["species"] == "American Robin"


async def test_last_bat_found_under_a_morning_of_birds(hass: HomeAssistant, events) -> None:
    """More birds since the last bat than the shared event list holds: the bat
    record must come from the bats' own detections. (Found on a real box,
    where the overnight bats sat behind a morning's birdsong.)"""
    c = _coordinator(hass, bat_support=True)
    morning = [
        {"cn": "American Robin", "sn": "Turdus migratorius", "spCode": "amerob", "dt": _iso(i)}
        for i in range(1, 80)
    ]
    night = [{"cn": "Bat", "sn": "", "spCode": "batbatbat", "dt": _iso(600)}]

    async def busy_morning(hours):
        return {"detections": morning + night}

    c._api.fetch_detections = busy_morning
    data = await c._async_update_data()

    assert data["last_detection"]["species"] == "American Robin"
    assert data["last_bat_detection"]["species"] == "Bat"


async def test_bird_new_species_excludes_bats_from_lifetime_count(
    hass: HomeAssistant, events
) -> None:
    """Bird new_species events report bird-only lifetime_species_count, not bats."""
    c = _coordinator(hass, bat_support=True)
    await c._async_update_data()
    # Baseline has 2 birds (American Robin, Northern Cardinal) + 3 bats.
    assert c.lifetime_species_count == 2
    assert len(c._seen_species) == 5

    _DETECTIONS["detections"].append(
        {"cn": "Barred Owl", "sn": "Strix varia", "spCode": "brdowl", "dt": _iso(5)}
    )
    try:
        await c._async_update_data()
    finally:
        _DETECTIONS["detections"].pop()
    await hass.async_block_till_done()

    fired = [e for e in events if e["type"] == "new_species"]
    assert [e["species"] for e in fired] == ["Barred Owl"]
    assert fired[0]["classification"] == "bird"
    assert fired[0]["lifetime_species_count"] == 3


async def test_headline_audio_caches_last_bird_when_bat_is_newest(
    hass: HomeAssistant, events
) -> None:
    """In headline audio mode, a newer bat in poll_events[0] must not skip the
    newest bird's clip.

    The rarer cardinal is notable[0], so only the last-bird slot can fetch the
    robin. Both birds are already seen and already in the recent window, so
    neither can fire a detection event (whose species are fetched too).
    """
    class _FakeAudio:
        def __init__(self) -> None:
            self.fetched: list[str] = []

        def url_for(self, wav_url: str | None) -> str | None:
            return f"/haikubox/cache/audio/{SERIAL}/clip.flac" if wav_url in self.fetched else None

        async def async_fetch(self, wav_url: str | None) -> str | None:
            if wav_url:
                self.fetched.append(wav_url)
                return self.url_for(wav_url)
            return None

        async def async_prune(self, max_age_days: int, max_bytes: int) -> None:
            return None

    c = _coordinator(hass, bat_support=True)
    audio = _FakeAudio()
    c._audio = audio
    c._audio_enabled = True

    c._seen_species = {"American Robin": "2026-01-01", "Northern Cardinal": "2026-01-01"}
    c._prev_recent_species = {"American Robin", "Northern Cardinal"}

    robin_wav = "https://example.com/robin.flac?sig=1"
    cardinal_wav = "https://example.com/cardinal.flac?sig=1"
    payload = {
        "detections": [
            {"cn": "Fringed Myotis", "sn": "Myotis thysanodes", "spCode": "MYOTHY", "dt": _iso(5)},
            {"cn": "American Robin", "sn": "Turdus migratorius", "spCode": "amerob", "dt": _iso(10), "wav": robin_wav},
            {"cn": "Northern Cardinal", "sn": "Cardinalis cardinalis", "spCode": "norcar", "dt": _iso(20), "wav": cardinal_wav},
        ]
    }

    async def fake_det(hours):
        return payload

    c._api.fetch_detections = fake_det
    data = await c._async_update_data()

    assert data["notable_detection"]["species"] == "Northern Cardinal"
    assert sorted(audio.fetched) == [cardinal_wav, robin_wav]
    assert data["last_bird_detection"]["audio_url"] == f"/haikubox/cache/audio/{SERIAL}/clip.flac"


async def test_bats_hidden_after_bat_support_turned_off(hass: HomeAssistant, events) -> None:
    """With bat support turned off, bats buffered or logged while it was on
    stay out of last_detection, recent_events and the watched list."""
    c = _coordinator(
        hass,
        bat_support=False,
        options={CONF_WATCHED_SPECIES: ["Fringed Myotis", "American Robin"]},
    )
    c._seen_species = {"Fringed Myotis": "2026-01-01", "American Robin": "2026-01-01"}
    c._sp_codes = {"Fringed Myotis": "MYOTHY", "American Robin": "amerob"}
    c._event_buffer = [{
        "species": "Fringed Myotis", "scientific_name": "Myotis thysanodes",
        "sp_code": "MYOTHY", "last_seen": _iso(1), "classification": "bat",
    }]
    data = await c._async_update_data()

    assert data["last_detection"]["species"] == "American Robin"
    assert not _species(data["recent_events"]) & _BAT_NAMES
    assert _species(data["watched_species"]) == {"American Robin"}
    # The stored buffer keeps the bat, for turning bat support back on.
    assert any(e["species"] == "Fringed Myotis" for e in c._event_buffer)


async def test_bird_days_cache_follows_history_and_codes(hass: HomeAssistant) -> None:
    """_bird_days is cached, and rebuilt when the history gains a day or a new
    code identifies a bat the bundled list doesn't name."""
    c = make_coordinator(hass, serial=SERIAL)
    day1 = (_TODAY - timedelta(days=2)).isoformat()
    day2 = (_TODAY - timedelta(days=1)).isoformat()
    c._daily_counts = {day1: {"American Robin": 5, "Bat": 2, "Hoary Shadow": 1}}

    first = c._bird_days
    assert first == {day1: {"American Robin": 5, "Hoary Shadow": 1}}
    assert c._bird_days is first  # reused, not rebuilt

    c._daily_counts[day2] = {"Northern Cardinal": 3}
    assert c._bird_days == {
        day1: {"American Robin": 5, "Hoary Shadow": 1},
        day2: {"Northern Cardinal": 3},
    }

    c._sp_codes["Hoary Shadow"] = "HOASHA"  # learned from /detections: a bat
    assert c._bird_days == {day1: {"American Robin": 5}, day2: {"Northern Cardinal": 3}}
