from __future__ import annotations

import math
from datetime import date, datetime

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import CONF_BAT_SUPPORT, CONF_SERIAL, DEFAULT_BAT_SUPPORT, DOMAIN
from .coordinator import HaikuboxConfigEntry, HaikuboxCoordinator
from .entity import HaikuboxEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HaikuboxConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    serial = entry.data[CONF_SERIAL]

    async_add_entities(
        [
            HaikuboxRecentDetectionsSensor(coordinator, serial),
            HaikuboxLastDetectionSensor(coordinator, serial),
            HaikuboxDailyCountSensor(coordinator, serial),
            HaikuboxDailyTopSpeciesSensor(coordinator, serial),
            HaikuboxNotableSpeciesSensor(coordinator, serial),
            HaikuboxNewSpeciesSensor(coordinator, serial),
            HaikuboxYearlyTopSpeciesSensor(coordinator, serial),
            HaikuboxRarestSpeciesSensor(coordinator, serial),
            HaikuboxLifetimeSpeciesSensor(coordinator, serial),
            HaikuboxSpeciesDiversitySensor(coordinator, serial),
            HaikuboxActivitySensor(coordinator, serial),
            HaikuboxNewSpeciesMomentumSensor(coordinator, serial),
            HaikuboxHistoryDepthSensor(coordinator, serial),
            HaikuboxWatchedSpeciesSensor(coordinator, serial),
        ]
    )

    bat_sensors = [
        HaikuboxLastBirdDetectionSensor(coordinator, serial),
        HaikuboxLastBatDetectionSensor(coordinator, serial),
        HaikuboxBatCountSensor(coordinator, serial),
        HaikuboxBatsTodaySensor(coordinator, serial),
    ]
    if entry.data.get(CONF_BAT_SUPPORT, DEFAULT_BAT_SUPPORT):
        async_add_entities(bat_sensors)
    else:
        # Bat support turned off (via reconfigure): remove the bat entities
        # rather than leave them behind as "unavailable".
        registry = er.async_get(hass)
        for sensor in bat_sensors:
            if entity_id := registry.async_get_entity_id(
                "sensor", DOMAIN, sensor.unique_id
            ):
                registry.async_remove(entity_id)


class _HaikuboxSensor(HaikuboxEntity, SensorEntity):
    """Base class for Haikubox sensors (device info comes from HaikuboxEntity)."""

    # Every listy sensor exposes its list under `detections`. It stays on
    # the live state object so the cards can read it, but the recorder must
    # not persist it on every state change — it can run to dozens of rows
    # with images/scientific names and would bloat the history DB and trip
    # HA's state-attribute size warnings.
    _unrecorded_attributes = frozenset({"detections"})


class HaikuboxRecentDetectionsSensor(_HaikuboxSensor):
    """Number of species detected in the past hour."""

    _attr_translation_key = "recent_detections"
    _attr_icon = "mdi:chart-bar"
    _attr_native_unit_of_measurement = "species"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: HaikuboxCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial)
        self._attr_unique_id = f"{serial}_recent_detections"

    @property
    def native_value(self) -> int:
        return len(self.coordinator.data.get("recent_detections", []))

    @property
    def extra_state_attributes(self) -> dict:
        return {
            "detections": self.coordinator.data.get("recent_detections", []),
        }


class HaikuboxLastDetectionSensor(_HaikuboxSensor):
    """Name of the most recently detected species — the last detection no matter
    how long ago. Backed by a persisted rolling event cache, so it survives
    restarts and outages instead of draining when the live feed empties (#62)."""

    _attr_translation_key = "last_detection"
    _attr_icon = "mdi:bird"

    def __init__(self, coordinator: HaikuboxCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial)
        self._attr_unique_id = f"{serial}_last_detection"

    def _latest(self) -> dict | None:
        return self.coordinator.data.get("last_detection")

    @property
    def native_value(self) -> str | None:
        d = self._latest()
        return d.get("species") if d else None

    @property
    def entity_picture(self) -> str | None:
        d = self._latest()
        return d.get("image_url") if d else None

    @property
    def extra_state_attributes(self) -> dict:
        # `detections` is per-event (one record per individual detection),
        # from a persisted rolling cache of the last LAST_DETECTION_EVENT_LIMIT
        # events (newest-first; survives restarts/outages — #62), in
        # contrast to recent_detections.detections which is per-species.
        # Same attribute name; same field shape per record; different
        # records-per-X semantic. The bird card reads detections[0] for
        # rich data — no top-level scientific_name/sp_code/last_seen/
        # image_url duplicates needed.
        return {"detections": self.coordinator.data.get("recent_events", [])}


class HaikuboxLastBirdDetectionSensor(HaikuboxLastDetectionSensor):
    """The most recent bird, when bat support makes last_detection a mix of
    birds and bats. Kept from its own persisted record, so a night of bats
    can't push it out across a restart."""

    _attr_translation_key = "last_bird_detection"

    def __init__(self, coordinator: HaikuboxCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial)
        self._attr_unique_id = f"{serial}_last_bird_detection"

    def _latest(self) -> dict | None:
        return self.coordinator.data.get("last_bird_detection")

    @property
    def extra_state_attributes(self) -> dict:
        d = self._latest()
        return {"detections": [d] if d else []}


class HaikuboxLastBatDetectionSensor(HaikuboxLastBirdDetectionSensor):
    """The most recent bat (bat support only)."""

    _attr_translation_key = "last_bat_detection"
    _attr_icon = "mdi:bat"

    def __init__(self, coordinator: HaikuboxCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial)
        self._attr_unique_id = f"{serial}_last_bat_detection"

    def _latest(self) -> dict | None:
        return self.coordinator.data.get("last_bat_detection")


class HaikuboxBatCountSensor(_HaikuboxSensor):
    """Bat detections so far today, from /daily-count — the bat counterpart of
    "Detections today", and like it a counter that resets at the box's local
    midnight (bat support only)."""

    _attr_translation_key = "bat_count_today"
    _attr_icon = "mdi:bat"
    _attr_native_unit_of_measurement = "detections"
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, coordinator: HaikuboxCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial)
        self._attr_unique_id = f"{serial}_bat_count_today"

    @property
    def native_value(self) -> int | None:
        return self.coordinator.data.get("bat_today_total")


class HaikuboxBatsTodaySensor(_HaikuboxSensor):
    """Today's bats by true detection count — the bat counterpart of "Top
    species (today)", and the sensor for a bat list card (bat support only)."""

    _attr_translation_key = "bats_today"
    _attr_icon = "mdi:bat"
    _attr_native_unit_of_measurement = "species"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: HaikuboxCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial)
        self._attr_unique_id = f"{serial}_bats_today"

    @property
    def native_value(self) -> int | None:
        bats = self.coordinator.data.get("bats_today", [])
        return None if bats is None else len(bats)

    @property
    def extra_state_attributes(self) -> dict:
        return {"detections": self.coordinator.data.get("bats_today") or []}


class HaikuboxDailyCountSensor(_HaikuboxSensor):
    """Total detections so far today — the box's true bird-traffic volume.

    Sourced from /daily-count (true per-species counts), not the ≤5-per-species
    /detections sample, so it reflects real volume (often thousands/day) rather
    than the old clamped ~120 (issue #44). It's a partial calendar day that
    grows through the day and resets at the box's local midnight. (True *hourly*
    volume isn't available from the API — the only accurate grain is the day.)
    """

    _attr_translation_key = "daily_count"
    _attr_icon = "mdi:counter"
    _attr_native_unit_of_measurement = "detections"
    # A running daily total that climbs through the day and resets to ~0 at the
    # box's local midnight — i.e. a resetting counter, so TOTAL_INCREASING (not
    # MEASUREMENT). HA reads the midnight drop as a reset and keeps the
    # long-term sum continuous. (The curated cross-day history is still the
    # backfilled external statistic; this is the live per-day view.)
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, coordinator: HaikuboxCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial)
        self._attr_unique_id = f"{serial}_daily_count"

    @property
    def native_value(self) -> int | None:
        return self.coordinator.data.get("today_total")


class HaikuboxDailyTopSpeciesSensor(_HaikuboxSensor):
    """Top species today by TRUE detection count (the calendar day, from
    /daily-count — not the ≤5/species /detections sample). Display name
    "Top species (today)"."""

    _attr_translation_key = "daily_top_species"
    _attr_icon = "mdi:chart-bar"
    _attr_native_unit_of_measurement = "species"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: HaikuboxCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial)
        self._attr_unique_id = f"{serial}_daily_top_species"

    @property
    def native_value(self) -> int | None:
        top = self.coordinator.data.get("daily_top_species", [])
        return None if top is None else len(top)

    @property
    def extra_state_attributes(self) -> dict:
        return {"detections": self.coordinator.data.get("daily_top_species") or []}


class HaikuboxNotableSpeciesSensor(_HaikuboxSensor):
    """Most "notable" species observed in the last 24 h — a tunable rarity/
    recency blend. Rarity is measured against this box's own trailing-window
    baseline; a species ranked low (or absent) scores close to 1.0.

    Observation-windowed: unlike last_detection it does NOT persist. When
    nothing is observed in the 24 h window (box quiet/offline) the state and
    `detections[]` drain together — the state becomes `unknown` and falls back
    to the bird-off icon (#62).
    """

    _attr_translation_key = "notable_species"
    _attr_icon = "mdi:bird-off"

    def __init__(self, coordinator: HaikuboxCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial)
        self._attr_unique_id = f"{serial}_notable_species"

    def _top(self) -> dict | None:
        return self.coordinator.data.get("notable_detection")

    @property
    def native_value(self) -> str | None:
        d = self._top()
        return d.get("species") if d else None

    @property
    def entity_picture(self) -> str | None:
        d = self._top()
        return d.get("image_url") if d else None

    @property
    def extra_state_attributes(self) -> dict:
        # rarity_score / yearly_rank are kept as scalars even though they
        # also live on detections[0] — they're this sensor's signature
        # metrics for the current top entry and convenient for templates.
        # All other per-record fields are reachable via detections[0].
        d = self._top()
        attrs: dict = {
            "detections": self.coordinator.data.get("notable_detections", []),
        }
        if d:
            attrs["rarity_score"] = d.get("rarity_score")
            attrs["yearly_rank"] = d.get("yearly_rank")
        return attrs


class HaikuboxNewSpeciesSensor(_HaikuboxSensor):
    """Tracks species never previously detected on this Haikubox.

    State: common name of the species with the most recent first
    detection. Derived from the persisted seen_species log, so the value
    is sticky across polls and survives HA restarts.
    """

    _attr_translation_key = "new_species"
    _attr_icon = "mdi:new-box"

    def __init__(self, coordinator: HaikuboxCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial)
        self._attr_unique_id = f"{serial}_new_species"

    def _latest(self) -> dict | None:
        return self.coordinator.data.get("new_detection")

    @property
    def native_value(self) -> str | None:
        d = self._latest()
        return d.get("species") if d else None

    @property
    def entity_picture(self) -> str | None:
        d = self._latest()
        return d.get("image_url") if d else None

    @property
    def extra_state_attributes(self) -> dict:
        # `detections` is a sticky lifetime-history list: the N most
        # recently first-seen species, newest first. Capped at
        # NEW_SPECIES_HISTORY_LIMIT. Populated as soon as the box has any
        # species; head of the list is the sensor's sticky state.
        # lifetime_species_count is a sensor-level scalar (not a list
        # field); first_seen is the meaningful "discovered on" date for
        # the current top entry. Everything else lives on detections[0].
        d = self._latest()
        attrs: dict = {
            "detections": self.coordinator.data.get("new_detections", []),
            "lifetime_species_count": self.coordinator.data.get("lifetime_species_count", 0),
        }
        if d:
            attrs["first_seen"] = d.get("first_seen") or d.get("last_seen")
        return attrs


class HaikuboxYearlyTopSpeciesSensor(_HaikuboxSensor):
    """Top species by detection count over the trailing 12-month window.

    (Sensor id / unique_id stay `yearly_top_species` for compatibility; the
    baseline is a rolling window, not a calendar year — display name is
    "Top species (last 12 months)".)"""

    _attr_translation_key = "yearly_top_species"
    _attr_icon = "mdi:chart-bar"
    _attr_native_unit_of_measurement = "species"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: HaikuboxCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial)
        self._attr_unique_id = f"{serial}_yearly_top_species"

    @property
    def native_value(self) -> int:
        return len(self.coordinator.data.get("yearly_top_species", []))

    @property
    def extra_state_attributes(self) -> dict:
        return {"detections": self.coordinator.data.get("yearly_top_species", [])}


class HaikuboxRarestSpeciesSensor(_HaikuboxSensor):
    """Rarest species over the rolling 7-day window (highest rarity score)."""

    _attr_translation_key = "rarest_species"
    _attr_icon = "mdi:chart-bar"
    _attr_native_unit_of_measurement = "species"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: HaikuboxCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial)
        self._attr_unique_id = f"{serial}_rarest_species"

    @property
    def native_value(self) -> int:
        return len(self.coordinator.data.get("rarest_species", []))

    @property
    def extra_state_attributes(self) -> dict:
        return {"detections": self.coordinator.data.get("rarest_species", [])}


class HaikuboxLifetimeSpeciesSensor(_HaikuboxSensor):
    """Count of distinct species ever detected on this Haikubox.

    Monotonically rising (the seen_species log only grows), so with a
    MEASUREMENT state class HA's long-term statistics chart it as a
    "life list" curve climbing over weeks and months. No `detections`
    list — this is a plain scalar; the value also appears as the
    `lifetime_species_count` attribute on `new_species` for templates.
    """

    _attr_translation_key = "lifetime_species"
    _attr_icon = "mdi:binoculars"
    _attr_native_unit_of_measurement = "species"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: HaikuboxCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial)
        self._attr_unique_id = f"{serial}_lifetime_species"

    @property
    def native_value(self) -> int:
        return self.coordinator.data.get("lifetime_species_count", 0)


class HaikuboxSpeciesDiversitySensor(_HaikuboxSensor):
    """Shannon diversity index (H′) over today's detections.

    H′ = −Σ pᵢ·ln(pᵢ), where pᵢ is each species' share of today's TRUE
    per-species counts (from /daily-count — the ≤5/species /detections sample
    would flatten the distribution and make this meaningless). One number for
    how varied activity is, not just how much: ~0 when one species dominates,
    higher with more species detected evenly. Exposes species richness and
    Pielou evenness (H′/ln S, 0–1) as attributes.
    """

    _attr_translation_key = "species_diversity"
    _attr_icon = "mdi:sprout"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: HaikuboxCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial)
        self._attr_unique_id = f"{serial}_species_diversity"

    def _shannon(self) -> tuple[float, int] | None:
        """(H′, richness), or None when today's counts couldn't be fetched."""
        today = self.coordinator.data.get("today_species", {})
        if today is None:
            return None
        counts = [c for c in today.values() if c > 0]
        total = sum(counts)
        if total <= 0:
            return 0.0, 0
        h = -sum((c / total) * math.log(c / total) for c in counts)
        return (h if h > 0 else 0.0), len(counts)  # normalise -0.0 → 0.0

    @property
    def native_value(self) -> float | None:
        shannon = self._shannon()
        return None if shannon is None else round(shannon[0], 2)

    @property
    def extra_state_attributes(self) -> dict:
        shannon = self._shannon()
        if shannon is None:
            return {}
        h, richness = shannon
        if richness > 1:
            evenness = round(h / math.log(richness), 2)
        else:
            evenness = 1.0 if richness == 1 else 0.0
        return {"richness": richness, "evenness": evenness}


class HaikuboxActivitySensor(_HaikuboxSensor):
    """Most recent full day's detection volume relative to a typical day.

    Ratio of the latest *completed* day's total to the mean total over the last
    30 active days (both true /daily-count figures): 1.0 ≈ a normal day, 2.0 ≈
    twice as busy, 0.5 ≈ half. A completed-day comparison (not today's partial),
    so it's stable rather than ramping through the day. `unknown` until there's
    a baseline. Exposes the day, its total, and the typical figure.
    """

    _attr_translation_key = "activity_level"
    _attr_icon = "mdi:speedometer"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: HaikuboxCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial)
        self._attr_unique_id = f"{serial}_activity_level"

    @property
    def native_value(self) -> float | None:
        typical = self.coordinator.data.get("typical_daily_count")
        latest = self.coordinator.data.get("latest_day_total")
        if not typical or latest is None:
            return None
        return round(latest / typical, 2)

    @property
    def extra_state_attributes(self) -> dict:
        return {
            "as_of_date": self.coordinator.data.get("latest_day_date"),
            "day_total": self.coordinator.data.get("latest_day_total"),
            "typical_daily_count": self.coordinator.data.get("typical_daily_count"),
        }


class HaikuboxNewSpeciesMomentumSensor(_HaikuboxSensor):
    """How many species were first heard on this box in the last 30 days.

    A "discovery momentum" counter — high while your life list is growing fast
    (new install, spring migration), settling toward 0 once the box has heard
    most local regulars. Exposes `days_since_new_species` (gap since the most
    recent lifetime-first) as an attribute. Derived from the seen_species
    first-seen log, independent of detection counts.
    """

    _attr_translation_key = "new_species_window"
    _attr_icon = "mdi:trending-up"
    _attr_native_unit_of_measurement = "species"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: HaikuboxCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial)
        self._attr_unique_id = f"{serial}_new_species_window"

    @property
    def native_value(self) -> int:
        return self.coordinator.data.get("new_species_window", 0)

    @property
    def extra_state_attributes(self) -> dict:
        return {
            "days_since_new_species": self.coordinator.data.get("days_since_new_species"),
        }


class HaikuboxHistoryDepthSensor(_HaikuboxSensor):
    """Diagnostic: how far back the per-day detection history reaches.

    State is the earliest day we have `/daily-count` data for. On a fresh
    install it walks backward each poll (the throttled backfill) until it
    reaches the box's install date, then holds. Attributes report how many days
    are stored, the calendar span, and whether the backfill is complete.
    """

    _attr_translation_key = "history_start"
    _attr_icon = "mdi:history"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: HaikuboxCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial)
        self._attr_unique_id = f"{serial}_history_start"

    @property
    def native_value(self) -> datetime | None:
        earliest = self.coordinator.data.get("history_earliest")
        if not earliest:
            return None
        try:
            # `history_earliest` is a box-local calendar day; anchor the
            # timestamp to the box's tz (HA's tz until it resolves).
            tz = self.coordinator.box_timezone or dt_util.now().tzinfo
            return datetime.fromisoformat(earliest).replace(tzinfo=tz)
        except ValueError:
            return None

    @property
    def extra_state_attributes(self) -> dict:
        earliest = self.coordinator.data.get("history_earliest")
        span = None
        if earliest:
            try:
                today = dt_util.now(self.coordinator.box_timezone).date()
                span = (today - date.fromisoformat(earliest)).days
            except ValueError:
                span = None
        return {
            "days_recorded": self.coordinator.data.get("history_days_recorded", 0),
            "days_span": span,
            "backfill_complete": self.coordinator.data.get("history_complete", False),
        }


class HaikuboxWatchedSpeciesSensor(_HaikuboxSensor):
    """Your watch-list species that this box has detected ("Birds of
    interest"), most-recently-heard first. State = how many are on record;
    `detections` is the list for the bird-list card. Configure the watch-list
    in the integration's options. Species you watch but the box hasn't
    recorded don't appear here — the watched-species device trigger covers
    their arrival.
    """

    _attr_translation_key = "watched_species"
    _attr_icon = "mdi:star"
    _attr_native_unit_of_measurement = "species"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: HaikuboxCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial)
        self._attr_unique_id = f"{serial}_watched_species"

    @property
    def native_value(self) -> int:
        return len(self.coordinator.data.get("watched_species", []))

    @property
    def extra_state_attributes(self) -> dict:
        return {"detections": self.coordinator.data.get("watched_species", [])}
