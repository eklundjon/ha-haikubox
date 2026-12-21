"""Tests for the long-term statistics backfill (_import_history_statistics)."""

from __future__ import annotations

import asyncio
from datetime import UTC
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.haikubox.statistics import (
    async_clear_history_statistics,
    async_import_history_statistics,
)

from .coordinator_helpers import make_coordinator

_ADD_STATS = (
    "homeassistant.components.recorder.statistics.async_add_external_statistics"
)


async def test_builds_detection_and_species_series(hass: HomeAssistant) -> None:
    c = make_coordinator(hass)
    c.serial = "10000000A684860E"  # uppercase -> lowercased in the statistic_id
    c.device_name = "Bird Shazam"
    c._daily_counts = {
        "2026-05-30": {"Robin": 5, "Owl": 1},
        "2026-05-31": {"Robin": 8},
    }

    with patch(_ADD_STATS) as mock_add:
        await c._import_history_statistics()

    assert mock_add.call_count == 2

    # detections series — metadata + a cumulative sum
    _, det_meta, det_stats = mock_add.call_args_list[0].args
    assert det_meta["statistic_id"] == "haikubox:box_10000000a684860e_daily_detections"
    assert det_meta["has_sum"] is True
    assert det_meta["unit_of_measurement"] == "detections"
    assert [s["state"] for s in det_stats] == [6.0, 8.0]
    assert [s["sum"] for s in det_stats] == [6.0, 14.0]  # cumulative

    # species series — daily richness as the mean
    _, sp_meta, sp_stats = mock_add.call_args_list[1].args
    assert sp_meta["statistic_id"] == "haikubox:box_10000000a684860e_daily_species"
    assert [s["mean"] for s in sp_stats] == [2.0, 1.0]


async def test_noop_when_no_history(hass: HomeAssistant) -> None:
    c = make_coordinator(hass)
    c._daily_counts = {}
    with patch(_ADD_STATS) as mock_add:
        await c._import_history_statistics()
    mock_add.assert_not_called()


async def _drain(recorder) -> None:
    """Wait until the recorder has run every task queued so far.

    Its own async_block_till_done can return while the thread is still running
    a task it has taken off the queue, so queue an empty clear behind them and
    wait for that to finish.
    """
    done = asyncio.Event()
    loop = asyncio.get_running_loop()
    recorder.async_clear_statistics([], on_done=lambda: loop.call_soon_threadsafe(done.set))
    await done.wait()


@pytest.fixture
def mock_recorder_before_hass(async_test_recorder) -> None:
    """Prepare the recorder's database before `hass` exists, as recorder_mock
    needs (the suite's autouse fixtures would otherwise set up `hass` first)."""


async def test_import_and_clear_against_a_real_recorder(
    recorder_mock, hass: HomeAssistant
) -> None:
    """The import reaches a real recorder on every supported version (2025.4's
    rejected `unit_class`), and the clear removes one box's statistics and
    leaves another's."""
    from homeassistant.components.recorder.statistics import (  # noqa: PLC0415
        list_statistic_ids,
    )

    for serial in ("10000000A684860E", "348518979fa0"):
        await async_import_history_statistics(
            hass, serial, "Bird Shazam", {"2026-05-30": {"Robin": 5}}, UTC
        )
    await _drain(recorder_mock)

    async def _ids() -> set[str]:
        rows = await recorder_mock.async_add_executor_job(list_statistic_ids, hass)
        return {row["statistic_id"] for row in rows}

    assert await _ids() == {
        "haikubox:box_10000000a684860e_daily_detections",
        "haikubox:box_10000000a684860e_daily_species",
        "haikubox:box_348518979fa0_daily_detections",
        "haikubox:box_348518979fa0_daily_species",
    }

    async_clear_history_statistics(hass, "10000000A684860E")
    await _drain(recorder_mock)
    assert await _ids() == {
        "haikubox:box_348518979fa0_daily_detections",
        "haikubox:box_348518979fa0_daily_species",
    }


def test_clear_without_recorder_is_a_noop(hass: HomeAssistant) -> None:
    assert "recorder" not in hass.config.components
    async_clear_history_statistics(hass, "10000000A684860E")
