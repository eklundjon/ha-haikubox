"""Long-term statistics backfill (extracted from the coordinator).

Builds Home Assistant external statistics from the per-day counts store — no
API call. The recorder imports stay lazy (inside the function) so importing
this module doesn't pull in recorder internals unless a backfill actually runs.
"""

from __future__ import annotations

from datetime import date, datetime, tzinfo
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.components.recorder.models import StatisticMetaData


def _statistic_ids(serial: str) -> tuple[str, str]:
    """The box's detections and species statistic IDs. statistic_id must be
    lowercase (like an entity_id); some serials are uppercase hex (e.g.
    348518979FA0), which valid_statistic_id rejects."""
    sid = serial.lower()
    return f"{DOMAIN}:box_{sid}_daily_detections", f"{DOMAIN}:box_{sid}_daily_species"


def _metadata(**fields: Any) -> StatisticMetaData:
    """StatisticMetaData with only the keys this Home Assistant's recorder takes.

    `unit_class` is required on current versions (leaving it out warns and
    breaks in 2026.11), but the recorder in 2025.4, the oldest supported,
    rejects it and drops the whole import.
    """
    from homeassistant.components.recorder.models import (  # noqa: PLC0415
        StatisticMetaData,
    )

    keys = StatisticMetaData.__required_keys__ | StatisticMetaData.__optional_keys__
    return StatisticMetaData(**{k: v for k, v in fields.items() if k in keys})


@callback
def async_clear_history_statistics(hass: HomeAssistant, serial: str) -> None:
    """Delete a box's long-term statistics, if the recorder is running.

    Called when the entry is removed. Re-adding the box rebuilds them from its
    backfilled history.
    """
    if "recorder" not in hass.config.components:
        return
    from homeassistant.components.recorder import get_instance  # noqa: PLC0415

    get_instance(hass).async_clear_statistics(list(_statistic_ids(serial)))


async def async_import_history_statistics(
    hass: HomeAssistant,
    serial: str,
    device_name: str,
    daily_counts: dict[str, dict[str, int]],
    box_tz: tzinfo | None,
) -> None:
    """Backfill HA long-term statistics from the per-day counts store (no API
    call): detection totals (cumulative `sum` → the Statistics card shows
    detections per day/week/month) and species richness (daily `mean`), over the
    box's full recorded history. Each day is anchored at the box's local midnight
    (its /daily-count days are box-local). Idempotent on (statistic_id, day), so
    it also picks up days as the deep backfill keeps extending the store."""
    # Lazy imports: only pull in recorder internals when actually backfilling.
    from homeassistant.components.recorder.models import (  # noqa: PLC0415
        StatisticData,
        StatisticMeanType,
    )
    from homeassistant.components.recorder.statistics import (  # noqa: PLC0415
        async_add_external_statistics,
    )

    detections_id, species_id = _statistic_ids(serial)
    det_stats: list[StatisticData] = []
    sp_stats: list[StatisticData] = []
    cumulative = 0.0
    # Day keys are valid ISO dates: checked when the store loads, and written
    # with date.isoformat() since.
    for day_str in sorted(daily_counts):
        day = date.fromisoformat(day_str)
        counts = daily_counts[day_str] or {}
        total = sum(counts.values())
        species = float(len(counts))
        start = (
            datetime(day.year, day.month, day.day, tzinfo=box_tz)
            if box_tz
            else dt_util.start_of_local_day(day)
        )
        cumulative += total
        det_stats.append(
            StatisticData(start=start, state=float(total), sum=cumulative)
        )
        sp_stats.append(
            StatisticData(start=start, mean=species, min=species, max=species)
        )
    if not det_stats:
        return

    async_add_external_statistics(
        hass,
        _metadata(
            has_sum=True,
            mean_type=StatisticMeanType.NONE,
            name=f"{device_name} daily detections",
            source=DOMAIN,
            statistic_id=detections_id,
            unit_of_measurement="detections",
            unit_class=None,
        ),
        det_stats,
    )
    async_add_external_statistics(
        hass,
        _metadata(
            has_sum=False,
            mean_type=StatisticMeanType.ARITHMETIC,
            name=f"{device_name} daily species",
            source=DOMAIN,
            statistic_id=species_id,
            unit_of_measurement="species",
            unit_class=None,
        ),
        sp_stats,
    )
