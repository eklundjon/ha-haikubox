"""End-to-end entry setup: a mocked poll wires up real entities + cleanup."""

from __future__ import annotations

import inspect
import sys
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from types import ModuleType
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store

import custom_components.haikubox as integration
from custom_components.haikubox.api import HaikuboxApiClient
from custom_components.haikubox.const import (
    CONF_AUDIO_ENABLED,
    CONF_BAT_SUPPORT,
    CONF_DEVICE_NAME,
    CONF_SERIAL,
    DOMAIN,
)
from custom_components.haikubox.coordinator import HaikuboxCoordinator
from custom_components.haikubox.image_cache import ImageCache

from .ha_compat import MockConfigEntry

SERIAL = "100000003d7c9f2b"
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


_DETECTIONS = {
    "detections": [
        {"cn": "American Robin", "sn": "Turdus migratorius", "spCode": "amerob", "dt": _iso(15)},
        {"cn": "Northern Cardinal", "sn": "Cardinalis cardinalis", "spCode": "norcar", "dt": _iso(50)},
        {"cn": "Barred Owl", "sn": "Strix varia", "spCode": "brdowl", "dt": _iso(600)},
    ]
}
_TODAY_COUNTS = {"American Robin": 120, "Northern Cardinal": 44, "Barred Owl": 2}
_HISTORY_DAY = {"American Robin": 50, "Northern Cardinal": 20, "Barred Owl": 1}


async def _fake_daily_count(self, date_str: str):
    if date_str == _TODAY.isoformat():
        return dict(_TODAY_COUNTS)
    return dict(_HISTORY_DAY)  # any past day has data -> a baseline builds


@pytest.fixture(autouse=True)
def _fast_backfill(monkeypatch):
    monkeypatch.setattr(
        "custom_components.haikubox.coordinator.BACKFILL_REQUEST_DELAY", 0
    )


def _patched_poll():
    """The network and image patches for setting up (or reloading) an entry."""
    return (
        # The component-level async_setup only registers card JS + the cache
        # static path (needs the frontend wheel); not what we're exercising.
        patch("custom_components.haikubox.async_setup", return_value=True),
        patch.object(
            HaikuboxApiClient, "fetch_detections", AsyncMock(return_value=_DETECTIONS)
        ),
        patch.object(HaikuboxApiClient, "fetch_daily_count", _fake_daily_count),
        patch.object(HaikuboxApiClient, "async_box_tz", AsyncMock(return_value=UTC)),
        # The image cache otherwise downloads species photos from S3.
        patch.object(
            ImageCache,
            "async_fetch",
            AsyncMock(return_value="/haikubox/cache/x.jpeg"),
        ),
    )


async def _setup_entry(
    hass: HomeAssistant, *, options: dict | None = None, **data
) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=SERIAL,
        data={CONF_SERIAL: SERIAL, CONF_DEVICE_NAME: "Bird Shazam", **data},
        options=options or {},
    )
    entry.add_to_hass(hass)
    with ExitStack() as stack:
        for p in _patched_poll():
            stack.enter_context(p)
        # ffmpeg isn't patched: _ffmpeg_binary now degrades gracefully when the
        # component/binary is absent, so setup must work regardless.
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


async def test_entry_setup_creates_entities_with_states(
    hass: HomeAssistant,
) -> None:
    entry = await _setup_entry(hass)

    assert entry.state is ConfigEntryState.LOADED
    assert isinstance(entry.runtime_data, HaikuboxCoordinator)

    registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(registry, entry.entry_id)
    # 14 sensors + 1 binary sensor.
    assert len(entities) == 15
    assert sum(e.domain == "sensor" for e in entities) == 14
    assert sum(e.domain == "binary_sensor" for e in entities) == 1

    def _state(unique_suffix: str) -> str:
        uid = f"{SERIAL}_{unique_suffix}"
        ent = next(e for e in entities if e.unique_id == uid)
        return hass.states.get(ent.entity_id).state

    # Today's true volume is the sum of the per-species /daily-count.
    assert _state("daily_count") == str(sum(_TODAY_COUNTS.values()))  # "166"
    # Two species in the 1-hour window (Robin 15m, Cardinal 50m; Owl is 600m).
    assert _state("recent_detections") == "2"
    # The sticky last-detection carries the most recent species.
    assert _state("last_detection") == "American Robin"


async def test_unload_entry(hass: HomeAssistant) -> None:
    entry = await _setup_entry(hass)
    assert entry.state is ConfigEntryState.LOADED

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_remove_entry_cleans_storage(hass: HomeAssistant, hass_storage) -> None:
    # The HA test package mocks Store I/O in-memory via hass_storage, so assert on that.
    entry = await _setup_entry(hass)
    prefix = f"{DOMAIN}.{SERIAL}."
    assert [k for k in hass_storage if k.startswith(prefix)]  # stores persisted

    with patch("custom_components.haikubox.async_clear_history_statistics") as clear:
        await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()

    # async_remove_entry removed this box's per-serial stores, and its
    # long-term statistics.
    assert not [k for k in hass_storage if k.startswith(prefix)]
    clear.assert_called_once_with(hass, SERIAL)


async def test_entry_setup_without_ffmpeg(hass: HomeAssistant) -> None:
    """Setup succeeds with audio on and no ffmpeg anywhere (regression for the
    crash where _ffmpeg_binary let get_ffmpeg_manager's ValueError, raised when
    the ffmpeg component isn't set up, escape __init__)."""

    def _not_set_up(hass):
        raise ValueError("ffmpeg component not initialized")

    ffmpeg = ModuleType("homeassistant.components.ffmpeg")
    ffmpeg.get_ffmpeg_manager = _not_set_up
    with (
        patch.dict(sys.modules, {"homeassistant.components.ffmpeg": ffmpeg}),
        patch("shutil.which", return_value=None),
    ):
        entry = await _setup_entry(hass, options={CONF_AUDIO_ENABLED: True})
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data._audio_enabled is True
    assert entry.runtime_data._audio._ffmpeg is None


async def test_daily_counts_store_serializes_off_loop(hass: HomeAssistant) -> None:
    """The large per-day history store asks to serialize off the event loop
    where Home Assistant supports it (2025.12+); the other stores keep the
    default."""
    kwargs_by_store: dict[str, dict] = {}

    def spy(hass_, version, key, **kwargs):
        kwargs_by_store[key.rsplit(".", 1)[-1]] = kwargs
        return Store(hass_, version, key, **kwargs)

    with patch("custom_components.haikubox.coordinator.Store", side_effect=spy):
        await _setup_entry(hass)
    off_loop = "serialize_in_event_loop" in inspect.signature(Store.__init__).parameters
    assert kwargs_by_store["daily_counts"] == (
        {"serialize_in_event_loop": False} if off_loop else {}
    )
    assert kwargs_by_store["seen_species"] == {}


_BAT_UNIQUE_IDS = {
    f"{SERIAL}_{suffix}"
    for suffix in ("last_bird_detection", "last_bat_detection", "bat_count_today", "bats_today")
}


async def test_bat_sensors_follow_bat_support(hass: HomeAssistant) -> None:
    """Bat support adds four sensors; turning it off removes them again."""
    entry = await _setup_entry(hass, **{CONF_BAT_SUPPORT: True})
    registry = er.async_get(hass)

    def _unique_ids() -> set[str]:
        return {
            e.unique_id for e in er.async_entries_for_config_entry(registry, entry.entry_id)
        }

    assert _BAT_UNIQUE_IDS <= _unique_ids()
    assert len(_unique_ids()) == 19

    # What reconfigure does: update the entry's data and reload it.
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_BAT_SUPPORT: False}
    )
    with ExitStack() as stack:
        for p in _patched_poll():
            stack.enter_context(p)
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert not _BAT_UNIQUE_IDS & _unique_ids()
    assert len(_unique_ids()) == 15


async def test_reconfigure_reloads_once(hass: HomeAssistant) -> None:
    """Reconfiguring a loaded entry reloads it exactly once (via the update
    listener), and the new bat support setting takes effect."""
    entry = await _setup_entry(hass, **{CONF_BAT_SUPPORT: False})
    result = await entry.start_reconfigure_flow(hass)

    with ExitStack() as stack:
        for p in _patched_poll():
            stack.enter_context(p)
        stack.enter_context(
            patch(
                "custom_components.haikubox.config_flow.async_get_device_info",
                return_value={"haikuboxName": "Bird Shazam"},
            )
        )
        setup_spy = stack.enter_context(
            patch.object(
                integration, "async_setup_entry", wraps=integration.async_setup_entry
            )
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_SERIAL: SERIAL, CONF_BAT_SUPPORT: True}
        )
        await hass.async_block_till_done()

    assert result["reason"] == "reconfigure_successful"
    assert setup_spy.call_count == 1
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data[CONF_BAT_SUPPORT] is True
    registry = er.async_get(hass)
    unique_ids = {
        e.unique_id for e in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    assert _BAT_UNIQUE_IDS <= unique_ids


def _stored_history(hass_storage, days: dict) -> None:
    """Pre-seed the per-day history store, as an existing install has."""
    hass_storage[f"{DOMAIN}.{SERIAL}.daily_counts"] = {
        "version": 1,
        "key": f"{DOMAIN}.{SERIAL}.daily_counts",
        "data": {"days": days, "backfill_complete": True, "cursor": None, "misses": 14},
    }


_YESTERDAY = (_TODAY - timedelta(days=1)).isoformat()


async def test_existing_install_hearing_bats_gets_bat_support(
    hass: HomeAssistant, hass_storage
) -> None:
    """An entry from before bat support, whose history holds bats, has bat
    support turned on at upgrade, with its sensors on the same start."""
    _stored_history(hass_storage, {_YESTERDAY: {**_HISTORY_DAY, "Bat": 30}})
    entry = await _setup_entry(hass)

    assert entry.data[CONF_BAT_SUPPORT] is True
    registry = er.async_get(hass)
    uids = {e.unique_id for e in er.async_entries_for_config_entry(registry, entry.entry_id)}
    assert _BAT_UNIQUE_IDS <= uids
    assert entry.state is ConfigEntryState.LOADED


async def test_existing_install_without_bats_stays_off(hass: HomeAssistant, hass_storage) -> None:
    _stored_history(hass_storage, {_YESTERDAY: dict(_HISTORY_DAY)})
    entry = await _setup_entry(hass)
    assert entry.data[CONF_BAT_SUPPORT] is False


async def test_bat_support_choice_is_never_overridden(hass: HomeAssistant, hass_storage) -> None:
    """Someone who turned bat support off keeps it off, bats or not."""
    _stored_history(hass_storage, {_YESTERDAY: {**_HISTORY_DAY, "Bat": 30}})
    entry = await _setup_entry(hass, **{CONF_BAT_SUPPORT: False})
    assert entry.data[CONF_BAT_SUPPORT] is False
