"""The first-seen log in a full poll: how a fresh install and the stored daily
history fill it, and when new_species fires."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant, callback

from custom_components.haikubox.const import (
    CONF_NOTABLE_RARITY_WEIGHT,
    EVENT_HAIKUBOX,
)

from .coordinator_helpers import add_entry, make_coordinator

SERIAL = "TESTSERIAL"
# A fixed clock, 18:00 UTC (midday across the Americas, clear of both UTC and
# local midnight): the coordinator reads the clock, so a run that straddled
# midnight used to count a day off from these fixtures.
_NOW = datetime(2026, 6, 15, 18, 0, tzinfo=UTC)
_TODAY = _NOW.date()


@pytest.fixture(autouse=True)
def _frozen_clock(freezer, monkeypatch) -> None:
    freezer.move_to(_NOW)
    # The backfill's pause between day fetches would never end on a frozen clock.
    monkeypatch.setattr("custom_components.haikubox.coordinator.BACKFILL_REQUEST_DELAY", 0)


def _iso(minutes_ago: int) -> str:
    return (_NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _day(n: int) -> str:
    return (_TODAY - timedelta(days=n)).isoformat()


def _det(cn: str, sn: str, code: str, minutes_ago: int) -> dict:
    return {"cn": cn, "sn": sn, "spCode": code, "dt": _iso(minutes_ago)}


ROBIN = ("American Robin", "Turdus migratorius", "amerob")
CARDINAL = ("Northern Cardinal", "Cardinalis cardinalis", "norcar")
OWL = ("Barred Owl", "Strix varia", "brdowl")
BUNTING = ("Painted Bunting", "Passerina ciris", "paibun")
WREN = ("Carolina Wren", "Thryothorus ludovicianus", "carwre")


@pytest.fixture
def events(hass: HomeAssistant) -> list:
    add_entry(hass, serial=SERIAL, device=True)
    captured: list = []
    hass.bus.async_listen(EVENT_HAIKUBOX, callback(lambda e: captured.append(e.data)))
    return captured


def _coordinator(hass, history: dict[str, dict[str, int]], fetched: dict[str, dict]):
    """A coordinator with `history` stored and the floor reached, so a poll
    fetches only the missing days, from `fetched` (a 404 otherwise). Set
    `c.detections` to the /detections items for the next poll."""
    c = make_coordinator(hass, options={CONF_NOTABLE_RARITY_WEIGHT: 100}, serial=SERIAL)
    c._daily_counts = dict(history)
    c._backfill_complete = True
    c.detections = []

    async def fake_detections(hours):
        return {"detections": c.detections}

    async def fake_daily_count(date_str):
        if date_str == _TODAY.isoformat():
            return {}
        return fetched.get(date_str)


    c._api.fetch_detections = fake_detections
    c._api.fetch_daily_count = fake_daily_count
    return c


def _new_species(events) -> list[str]:
    return [e["species"] for e in events if e["type"] == "new_species"]


async def test_fresh_install_seeds_todays_species_beside_history(
    hass: HomeAssistant, events
) -> None:
    """A fresh install of a box with history logs the stored days' species with
    their history dates, and also today's species that no completed day holds
    yet, with their lookups. Before, the history reconcile left the log
    non-empty, the 24-hour seed never ran, and the owl fired new_species on
    its next call."""
    history = {_day(n): {ROBIN[0]: 80, CARDINAL[0]: 30} for n in range(1, 9)}
    c = _coordinator(hass, history, {})
    # The owl was heard 200 minutes ago: in the 24 hours, not in the recent hour.
    c.detections = [_det(*ROBIN, 15), _det(*OWL, 200)]
    await c._async_update_data()

    assert c._seen_species[ROBIN[0]] == _day(8)
    assert c._seen_species[OWL[0]] == _iso(200)
    assert c._sp_codes[OWL[0]] == OWL[2]
    assert c._sci_names[OWL[0]] == OWL[1]
    assert c._last_seen[OWL[0]] == _iso(200)

    # The owl calls again: already logged, so nothing fires.
    c.detections = [_det(*OWL, 5), _det(*ROBIN, 15)]
    await c._async_update_data()
    await hass.async_block_till_done()
    assert _new_species(events) == []


async def test_species_first_heard_before_midnight_fires_new_species(
    hass: HomeAssistant, events
) -> None:
    """A species first heard after the last poll before midnight arrives in
    yesterday's counts in the same poll that hears it again. It fires
    new_species instead of being logged quietly from the history."""
    history = {_day(n): {ROBIN[0]: 80, CARDINAL[0]: 30} for n in range(2, 9)}
    yesterday = {ROBIN[0]: 70, CARDINAL[0]: 25, BUNTING[0]: 1}
    c = _coordinator(hass, history, {_day(1): yesterday})
    c._seen_species = {ROBIN[0]: _day(8), CARDINAL[0]: _day(8)}
    c._reconciled_once = True
    c.detections = [_det(*BUNTING, 5), _det(*ROBIN, 15)]
    await c._async_update_data()
    await hass.async_block_till_done()

    assert _new_species(events) == [BUNTING[0]]
    assert c._seen_species[BUNTING[0]] == _iso(5)


async def test_species_in_older_history_is_logged_quietly(
    hass: HomeAssistant, events
) -> None:
    """The exception covers only a species whose first day is yesterday. One
    the history holds from an earlier day is logged with that day, even when
    yesterday has it too, and doesn't fire."""
    history = {_day(n): {ROBIN[0]: 80, CARDINAL[0]: 30} for n in range(2, 9)}
    history[_day(3)] = {**history[_day(3)], WREN[0]: 2}
    yesterday = {ROBIN[0]: 70, WREN[0]: 1}
    c = _coordinator(hass, history, {_day(1): yesterday})
    c._seen_species = {ROBIN[0]: _day(8), CARDINAL[0]: _day(8)}
    c._reconciled_once = True
    c.detections = [_det(*WREN, 5), _det(*ROBIN, 15)]
    await c._async_update_data()
    await hass.async_block_till_done()

    assert _new_species(events) == []
    assert c._seen_species[WREN[0]] == _day(3)


@pytest.mark.parametrize(
    ("first_seen", "days_since"),
    [
        # A live first sighting at 19:15 Pacific, logged in UTC as the next day.
        ("2026-12-20T03:15:00Z", 0),
        ("2026-12-19T07:59:00Z", 1),  # 23:59 Pacific on the 18th
        ("2026-12-19", 0),  # a date from the history is already box-local
    ],
)
async def test_days_since_new_species_uses_the_box_day(
    hass: HomeAssistant, first_seen: str, days_since: int
) -> None:
    """The gap since the newest first sighting compares box-local dates, so an
    evening sighting west of UTC doesn't come out at -1 days."""
    c = make_coordinator(hass)
    c._seen_species = {"American Robin": "2026-11-02", "Lazuli Bunting": first_seen}
    metrics = c._compute_window_metrics(
        date(2026, 12, 19), ZoneInfo("America/Los_Angeles")
    )
    assert metrics["days_since_new"] == days_since


async def test_reconcile_keeps_an_evening_first_sighting_west_of_utc(
    hass: HomeAssistant,
) -> None:
    """A species first heard at 19:00 Pacific is logged with a UTC timestamp
    dated the next day. When that box-local day lands in the history, the
    reconciliation sees the same day and keeps the timestamp; only an earlier
    day replaces it."""
    c = make_coordinator(hass)
    evening = "2026-12-19T03:00:00Z"  # 19:00 on the 18th, Pacific
    c._seen_species = {"Lazuli Bunting": evening, "Varied Thrush": evening}
    c._daily_counts = {
        "2026-12-10": {"Varied Thrush": 1},
        "2026-12-18": {"Lazuli Bunting": 2, "Varied Thrush": 3},
    }
    pacific = ZoneInfo("America/Los_Angeles")

    assert c._reconcile_first_seen(date(2026, 12, 19), pacific, set())
    assert c._seen_species == {"Lazuli Bunting": evening, "Varied Thrush": "2026-12-10"}
