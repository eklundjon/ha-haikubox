"""Tests for the first_of_day event: the first detection of each species on the
box's local day, from today's /daily-count, reset at the box's local midnight."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr

from custom_components.haikubox.api import HaikuboxApiError
from custom_components.haikubox.const import (
    CONF_BAT_SUPPORT,
    CONF_SERIAL,
    DOMAIN,
    EVENT_HAIKUBOX,
    TRIGGER_FIRST_OF_DAY,
)
from custom_components.haikubox.coordinator import _STORE_SUFFIXES

from .coordinator_helpers import ENTRY_ID, make_coordinator
from .ha_compat import MockConfigEntry

SERIAL = "100000003d7c9f2b"
CHICAGO = ZoneInfo("America/Chicago")
DAY1 = date(2026, 6, 1)
DAY2 = date(2026, 6, 2)


class DataStore:
    """A Store that loads canned data and records what's saved."""

    def __init__(self, data=None) -> None:
        self.data = data
        self.saves: list = []

    async def async_load(self):
        return self.data

    async def async_save(self, data) -> None:
        self.saves.append(data)
        self.data = data

    async def async_remove(self) -> None:
        self.data = None


@pytest.fixture
def ctx(hass: HomeAssistant):
    """Register the device and capture events; return (make, events)."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=SERIAL,
        data={CONF_SERIAL: SERIAL, CONF_BAT_SUPPORT: False},
        entry_id=ENTRY_ID,
    )
    entry.add_to_hass(hass)
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, SERIAL)}
    )
    events: list = []
    hass.bus.async_listen(EVENT_HAIKUBOX, callback(lambda e: events.append(e)))

    def _make(**attrs):
        attrs.setdefault("_seen_today_store", DataStore())
        return make_coordinator(hass, config_entry=entry, serial=SERIAL, **attrs)

    return _make, events


def _fod(events: list) -> list[str]:
    return [e.data["species"] for e in events if e.data["type"] == TRIGGER_FIRST_OF_DAY]


def _rec(species: str, sp_code: str = "amerob", last_seen: str = "2026-06-01T12:00:00Z", **extra):
    """A per-species 24 h record, as daily_count holds them."""
    return {
        "species": species,
        "sp_code": sp_code,
        "scientific_name": f"{species} sci",
        "last_seen": last_seen,
        "count": 5,
        "image_url": "https://example.invalid/remote.jpg",
        "rarity_score": 0.25,
        "yearly_rank": 3,
        **extra,
    }


async def _eval(hass, c, counts: dict, records: list | None = None, today=DAY1, tz=UTC):
    await c._async_fire_first_of_day(counts, records or [], today, tz)
    await hass.async_block_till_done()


async def _primed(hass, make, counts=None, **attrs):
    """A coordinator past its quiet first evaluation of DAY1."""
    c = make(**attrs)
    await _eval(hass, c, counts or {})
    return c


# ---- the basic rule ---------------------------------------------------------- #


async def test_first_evaluation_on_a_fresh_install_is_quiet(hass: HomeAssistant, ctx) -> None:
    make, events = ctx
    c = make()
    await _eval(hass, c, {"American Robin": 12, "Blue Jay": 3})
    assert _fod(events) == []
    assert c._seen_today == {"American Robin", "Blue Jay"}
    assert c._seen_today_store.saves == [
        {"date": "2026-06-01", "species": ["American Robin", "Blue Jay"]}
    ]


async def test_a_new_species_fires_with_todays_count(hass: HomeAssistant, ctx) -> None:
    make, events = ctx
    c = await _primed(hass, make, {"American Robin": 12})
    await _eval(
        hass, c, {"American Robin": 13, "Barred Owl": 2},
        [_rec("American Robin"), _rec("Barred Owl", "brdowl", "2026-06-01T05:10:00Z")],
    )
    assert _fod(events) == ["Barred Owl"]
    data = events[-1].data
    assert data["count"] == 2  # today's true count, not the 24 h sample's
    assert data["local_date"] == "2026-06-01"
    assert data["classification"] == "bird"
    assert data["sp_code"] == "brdowl"
    assert data["last_seen"] == "2026-06-01T05:10:00Z"
    assert data["rarity_score"] == 0.25
    assert data["image_url"] == "/haikubox/cache/brdowl.jpeg"  # local cache, not remote
    assert data["ebird_url"]


async def test_a_species_fires_once_a_day(hass: HomeAssistant, ctx) -> None:
    make, events = ctx
    c = await _primed(hass, make)
    await _eval(hass, c, {"Blue Jay": 1})
    await _eval(hass, c, {"Blue Jay": 4})
    assert _fod(events) == ["Blue Jay"]


async def test_several_new_species_fire_oldest_first(hass: HomeAssistant, ctx) -> None:
    make, events = ctx
    c = await _primed(hass, make)
    await _eval(
        hass, c, {"Unsampled Wren": 1, "Blue Jay": 1, "Barred Owl": 1},
        [
            _rec("Blue Jay", "blujay", "2026-06-01T09:00:00Z"),
            _rec("Barred Owl", "brdowl", "2026-06-01T04:00:00Z"),
        ],
    )
    # sampled species by time; one with no sample goes last
    assert _fod(events) == ["Barred Owl", "Blue Jay", "Unsampled Wren"]


async def test_zero_and_malformed_counts_are_ignored(hass: HomeAssistant, ctx) -> None:
    make, events = ctx
    c = await _primed(hass, make)
    await _eval(hass, c, {"Blue Jay": 0, "Barred Owl": None, "": 3})
    assert _fod(events) == []
    assert c._seen_today == set()


async def test_a_species_with_no_sample_is_built_from_the_lookups(
    hass: HomeAssistant, ctx
) -> None:
    make, events = ctx
    c = await _primed(
        hass, make,
        _sp_codes={"Hermit Thrush": "herthr"},
        _sci_names={"Hermit Thrush": "Catharus guttatus"},
        _last_seen={"Hermit Thrush": "2026-05-30T06:00:00Z"},
        _baseline_ranks={"Hermit Thrush": 40},
        _baseline_species_count=80,
    )
    await _eval(hass, c, {"Hermit Thrush": 1})
    data = events[-1].data
    assert data["species"] == "Hermit Thrush"
    assert data["sp_code"] == "herthr"
    assert data["scientific_name"] == "Catharus guttatus"
    assert data["image_url"] == "/haikubox/cache/herthr.jpeg"
    assert data["last_seen"] == "2026-05-30T06:00:00Z"
    assert data["rarity_score"] == 0.5
    assert data["yearly_rank"] == 40
    assert data["count"] == 1


async def test_bats_fire_without_rarity(hass: HomeAssistant, ctx) -> None:
    make, events = ctx
    c = await _primed(hass, make, _bat_support=True)
    await _eval(
        hass, c, {"Big Brown Bat": 7},
        [_rec("Big Brown Bat", "EPTFUS", "2026-06-01T03:00:00Z")],
    )
    data = events[-1].data
    assert data["classification"] == "bat"
    assert data["rarity_score"] is None
    assert data["ebird_url"] is None


# ---- day boundaries ---------------------------------------------------------- #


async def test_a_new_day_resets_and_fires_again(hass: HomeAssistant, ctx) -> None:
    make, events = ctx
    c = await _primed(hass, make, {"Blue Jay": 3})
    await _eval(hass, c, {"Blue Jay": 1}, today=DAY2)
    assert _fod(events) == ["Blue Jay"]
    assert events[-1].data["local_date"] == "2026-06-02"
    assert c._seen_today_date == "2026-06-02"


async def test_a_late_zone_that_moves_the_date_re_records_quietly(
    hass: HomeAssistant, ctx
) -> None:
    """Until the box zone resolves, HA's zone is used. If resolving it moves the
    date, that's not midnight: record the box's day without firing."""
    make, events = ctx
    c = make()
    await _eval(hass, c, {"Blue Jay": 3}, today=DAY2, tz=None)
    await _eval(hass, c, {"Blue Jay": 9, "Barred Owl": 1}, today=DAY1, tz=CHICAGO)
    assert _fod(events) == []
    assert c._seen_today == {"Blue Jay", "Barred Owl"}
    # and from then on it's live
    await _eval(hass, c, {"Blue Jay": 9, "Barred Owl": 1, "Hermit Thrush": 1}, tz=CHICAGO)
    assert _fod(events) == ["Hermit Thrush"]


async def test_a_late_zone_on_the_same_date_keeps_the_set(hass: HomeAssistant, ctx) -> None:
    make, events = ctx
    c = make()
    await _eval(hass, c, {"Blue Jay": 3}, tz=None)
    await _eval(hass, c, {"Blue Jay": 4, "Barred Owl": 1}, tz=CHICAGO)
    assert _fod(events) == ["Barred Owl"]


# ---- persistence ------------------------------------------------------------- #


async def test_save_only_when_the_set_changes(hass: HomeAssistant, ctx) -> None:
    make, _events = ctx
    c = await _primed(hass, make, {"Blue Jay": 1})
    saves = len(c._seen_today_store.saves)
    await _eval(hass, c, {"Blue Jay": 2})
    assert len(c._seen_today_store.saves) == saves
    await _eval(hass, c, {"Blue Jay": 2, "Barred Owl": 1})
    assert len(c._seen_today_store.saves) == saves + 1


async def _restart(make, stored):
    c = make(_seen_today_store=DataStore(stored))
    await c._async_setup()
    return c


async def test_a_same_day_restart_restores_the_set(hass: HomeAssistant, ctx) -> None:
    make, events = ctx
    c = await _restart(make, {"date": "2026-06-01", "species": ["Blue Jay"]})
    assert c._seen_today == {"Blue Jay"}
    # Blue Jay isn't repeated; a species first heard during the downtime is
    # announced on the first poll back.
    await _eval(hass, c, {"Blue Jay": 5, "Barred Owl": 1})
    assert _fod(events) == ["Barred Owl"]


async def test_a_restart_on_a_new_day_resets_quietly(hass: HomeAssistant, ctx) -> None:
    make, events = ctx
    c = await _restart(make, {"date": "2026-05-31", "species": ["Blue Jay"]})
    await _eval(hass, c, {"Blue Jay": 5, "Barred Owl": 1})
    assert _fod(events) == []
    assert c._seen_today == {"Blue Jay", "Barred Owl"}
    assert c._seen_today_date == "2026-06-01"


@pytest.mark.parametrize(
    "stored",
    [None, "junk", [], {"date": 20260601, "species": []}, {"date": "2026-06-01"}],
)
async def test_a_bad_seen_today_file_is_ignored(hass: HomeAssistant, ctx, stored) -> None:
    make, _events = ctx
    c = await _restart(make, stored)
    assert c._seen_today == set()
    assert c._seen_today_date is None


async def test_non_string_species_in_the_file_are_dropped(hass: HomeAssistant, ctx) -> None:
    make, _events = ctx
    c = await _restart(make, {"date": "2026-06-01", "species": ["Blue Jay", 7, None]})
    assert c._seen_today == {"Blue Jay"}


def test_the_store_is_removed_with_the_entry() -> None:
    assert "seen_today" in _STORE_SUFFIXES


# ---- audio ------------------------------------------------------------------- #


class FakeAudio:
    def __init__(self) -> None:
        self.fetched: list[str] = []

    async def async_fetch(self, wav: str) -> str:
        self.fetched.append(wav)
        return f"/haikubox/audio/{wav}.m4a"

    def url_for(self, wav: str | None) -> str | None:
        return f"/haikubox/audio/{wav}.m4a" if wav in self.fetched else None


async def test_the_clip_is_fetched_before_the_event_fires(hass: HomeAssistant, ctx) -> None:
    make, events = ctx
    audio = FakeAudio()
    c = await _primed(
        hass, make,
        _audio=audio,
        _audio_enabled=True,
        _latest_wav_by_species={"brdowl": "owl-clip"},
    )
    await _eval(hass, c, {"Barred Owl": 1}, [_rec("Barred Owl", "brdowl")])
    assert audio.fetched == ["owl-clip"]
    assert events[-1].data["audio_url"] == "/haikubox/audio/owl-clip.m4a"


# ---- through a whole poll ---------------------------------------------------- #


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture(autouse=True)
def _no_backfill_delay(monkeypatch) -> None:
    """The poll sleeps between history fetches; with the clock frozen a real
    sleep never ends."""
    monkeypatch.setattr(
        "custom_components.haikubox.coordinator.BACKFILL_REQUEST_DELAY", 0
    )


def _poll_coordinator(make, today_counts: dict, detections: list, **attrs):
    """A coordinator whose poll returns canned data; `today_counts` is a dict
    the test can change between polls, or an exception to raise."""
    c = make(**attrs)
    for n in range(1, 9):
        c._daily_counts[(DAY1 - timedelta(days=n)).isoformat()] = {
            "American Robin": 80, "Blue Jay": 10,
        }
    c._backfill_complete = True
    c._backfill_cursor = (DAY1 - timedelta(days=9)).isoformat()
    c._backfill_misses = 14
    c._stats_imported_date = DAY2  # skip the statistics import
    c._reconciled_once = True

    async def fake_detections(hours):
        return {"detections": list(detections)}

    async def fake_daily_count(date_str):
        if isinstance(today_counts.get("raise"), Exception):
            raise today_counts["raise"]
        if date_str in today_counts:
            return dict(today_counts[date_str])
        return c._daily_counts.get(date_str, {})

    async def fake_box_tz():
        return CHICAGO

    c._fetch_detections = fake_detections
    c._fetch_daily_count = fake_daily_count
    c._async_box_tz = fake_box_tz
    return c


async def test_full_poll_fresh_install_then_a_new_arrival(
    hass: HomeAssistant, ctx, freezer
) -> None:
    make, events = ctx
    morning = datetime(2026, 6, 1, 7, 0, tzinfo=CHICAGO)
    today = {"2026-06-01": {"American Robin": 30}}
    detections = [{"cn": "American Robin", "sn": "Turdus migratorius",
                   "spCode": "amerob", "dt": _iso(morning - timedelta(minutes=10))}]
    c = _poll_coordinator(make, today, detections)

    freezer.move_to(morning)
    await c._async_update_data()
    await hass.async_block_till_done()
    assert _fod(events) == []  # setup is quiet

    today["2026-06-01"] = {"American Robin": 31, "Blue Jay": 1}
    detections.append({"cn": "Blue Jay", "sn": "Cyanocitta cristata",
                       "spCode": "blujay", "dt": _iso(morning + timedelta(minutes=3))})
    freezer.move_to(morning + timedelta(minutes=5))
    await c._async_update_data()
    await hass.async_block_till_done()
    assert _fod(events) == ["Blue Jay"]
    assert events[-1].data["count"] == 1
    assert events[-1].data["local_date"] == "2026-06-01"


async def test_full_poll_across_box_local_midnight(hass: HomeAssistant, ctx, freezer) -> None:
    """The day turns over at the box's midnight (Chicago), not UTC's."""
    make, events = ctx
    evening = datetime(2026, 6, 1, 23, 50, tzinfo=CHICAGO)  # already June 2 in UTC
    today = {"2026-06-01": {"Barred Owl": 4}, "2026-06-02": {}}
    detections = [{"cn": "Barred Owl", "sn": "Strix varia",
                   "spCode": "brdowl", "dt": _iso(evening - timedelta(minutes=5))}]
    c = _poll_coordinator(make, today, detections)

    freezer.move_to(evening)
    await c._async_update_data()
    assert c._seen_today_date == "2026-06-01"

    today["2026-06-02"] = {"Barred Owl": 1}
    freezer.move_to(evening + timedelta(minutes=20))
    await c._async_update_data()
    await hass.async_block_till_done()
    assert _fod(events) == ["Barred Owl"]
    assert events[-1].data["local_date"] == "2026-06-02"


async def test_full_poll_skips_first_of_day_when_todays_count_fails(
    hass: HomeAssistant, ctx, freezer
) -> None:
    make, events = ctx
    morning = datetime(2026, 6, 1, 7, 0, tzinfo=CHICAGO)
    today = {"2026-06-01": {"American Robin": 30}}
    c = _poll_coordinator(make, today, [])
    freezer.move_to(morning)
    await c._async_update_data()
    saves = len(c._seen_today_store.saves)

    # The history fetch for completed days is satisfied from the store, so only
    # today's request hits the failure.
    today["raise"] = HaikuboxApiError("blip")
    freezer.move_to(morning + timedelta(minutes=5))
    await c._async_update_data()
    await hass.async_block_till_done()
    assert _fod(events) == []
    assert len(c._seen_today_store.saves) == saves
    assert c._seen_today == {"American Robin"}
