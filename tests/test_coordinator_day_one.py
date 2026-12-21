"""A box with no completed day of detections yet: set up on its first day, or
before its first detection. It ranks from today's counts instead of failing
setup until midnight."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.haikubox import bats
from custom_components.haikubox.api import HaikuboxApiError
from custom_components.haikubox.const import CONF_NOTABLE_RARITY_WEIGHT

from .coordinator_helpers import make_coordinator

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


@pytest.fixture(autouse=True)
def _no_backfill_delay(monkeypatch):
    monkeypatch.setattr(
        "custom_components.haikubox.coordinator.BACKFILL_REQUEST_DELAY", 0
    )


@pytest.fixture(autouse=True)
def bundled_names(monkeypatch):
    monkeypatch.setattr(bats, "_BAT_NAMES", bats._read_bat_names())


def _new_box(hass, today_counts, detections=()):
    """A fresh install whose history is all 404 (no day before today had a
    detection), with `today_counts` for today (None: a 404 too)."""
    c = make_coordinator(hass, options={CONF_NOTABLE_RARITY_WEIGHT: 100})

    async def fake_daily_count(date_str):
        return today_counts if date_str == _TODAY.isoformat() else None

    async def fake_detections(hours):
        return {"detections": list(detections)}


    c._api.fetch_daily_count = fake_daily_count
    c._api.fetch_detections = fake_detections
    return c


async def test_box_set_up_on_its_first_day_ranks_from_today(hass: HomeAssistant) -> None:
    """Setup succeeds on the box's first day, with the baseline taken from
    today's bird counts. It used to fail with no_baseline until midnight."""
    today = {"American Robin": 40, "Northern Cardinal": 12, "Barred Owl": 1, "Bat": 9}
    c = _new_box(hass, today, [
        {"cn": "Barred Owl", "sn": "Strix varia", "spCode": "brdowl", "dt": _iso(10)},
        {"cn": "American Robin", "sn": "Turdus migratorius", "spCode": "amerob", "dt": _iso(20)},
    ])
    data = await c._async_update_data()

    assert c._backfill_complete  # the history really is empty
    assert [r["species"] for r in data["yearly_top_species"]] == [
        "American Robin", "Northern Cardinal", "Barred Owl",
    ]
    assert data["rarest_species"][0]["species"] == "Barred Owl"
    assert data["today_total"] == 53


async def test_box_before_its_first_detection_sets_up(hass: HomeAssistant) -> None:
    """With nothing heard yet (today is a 404 too), the poll goes ahead with an
    empty baseline instead of failing."""
    c = _new_box(hass, None)
    data = await c._async_update_data()

    assert c._baseline_ranks == {}
    assert data["today_total"] == 0
    assert data["last_detection"] is None


async def test_no_baseline_when_todays_fetch_fails(hass: HomeAssistant) -> None:
    """No completed day and no today's counts to rank from: fail and retry."""
    c = _new_box(hass, None)

    async def failing_daily_count(date_str):
        if date_str == _TODAY.isoformat():
            raise HaikuboxApiError("transport error: down")
        return None

    c._api.fetch_daily_count = failing_daily_count
    with pytest.raises(UpdateFailed) as excinfo:
        await c._async_update_data()
    assert excinfo.value.translation_key == "no_baseline"
