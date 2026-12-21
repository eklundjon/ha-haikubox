from __future__ import annotations

import asyncio
import inspect
import json
import logging
from datetime import UTC, date, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any, NamedTuple

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import HaikuboxApiClient, HaikuboxApiError
from .audio_cache import AudioCache
from .bats import (
    BAT,
    BIRD,
    async_load_bat_names,
    classification,
    is_bat_code,
    is_bat_name,
    split_counts,
    split_detections,
)
from .const import (
    ACTIVITY_BASELINE_DAYS,
    BACKFILL_REQUEST_DELAY,
    BACKFILL_STOP_AFTER_404,
    BAT_ACTIVITY_QUIET_MINUTES,
    CONF_ABSENCE_DAYS,
    CONF_AUDIO_CACHE_DAYS,
    CONF_AUDIO_ENABLED,
    CONF_AUDIO_NORM_TARGET,
    CONF_BAT_SUPPORT,
    CONF_DEVICE_NAME,
    CONF_NEW_SPECIES_WINDOW_DAYS,
    CONF_NOTABLE_RARITY_WEIGHT,
    CONF_RARITY_WINDOW_DAYS,
    CONF_RECENT_WINDOW_HOURS,
    CONF_SCAN_INTERVAL,
    CONF_SERIAL,
    CONF_WATCHED_EXTRA,
    CONF_WATCHED_SPECIES,
    DAILY_WINDOW_HOURS,
    DEFAULT_ABSENCE_DAYS,
    DEFAULT_AUDIO_CACHE_DAYS,
    DEFAULT_AUDIO_ENABLED,
    DEFAULT_AUDIO_NORM_TARGET,
    DEFAULT_BAT_SUPPORT,
    DEFAULT_NOTABLE_RARITY_WEIGHT,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    EVENT_HAIKUBOX,
    HEADLINE_AUDIO_DAYS,
    HISTORY_BACKFILL_CHUNK,
    LAST_DETECTION_EVENT_LIMIT,
    MAX_AUDIO_BYTES,
    NEW_SPECIES_HISTORY_LIMIT,
    NEW_SPECIES_WINDOW_DAYS,
    NOTABILITY_WINDOW_HOURS,
    RARITY_BACKFILL_CHUNK,
    RARITY_WINDOW_DAYS,
    RECENT_WINDOW_HOURS,
    TRIGGER_BAT_ACTIVITY,
    TRIGGER_FIRST_OF_DAY,
    TRIGGER_NEW_SPECIES,
    TRIGGER_UNUSUAL_VISITOR,
    TRIGGER_WATCHED_SPECIES,
)
from .image_cache import ImageCache
from .normalize import (
    _allaboutbirds_url,
    _apply_notability_scores,
    _apply_rarity_scores,
    _build_recent_events,
    _ebird_url,
    _filter_by_dt,
    _first_seen_per_species,
    _latest_wav_by_species,
    _ml_url,
    _moment,
    _normalise_detections,
    _parse_dt,
    _ranked,
    _ranks_from_counts,
    _sanitize_daily_counts,
    _wikipedia_url,
)
from .statistics import async_import_history_statistics

_LOGGER = logging.getLogger(__name__)

# UpdateFailed(retry_after=...) delays the next refresh (Home Assistant 2025.12+).
# Older versions don't accept the argument, so check once.
_UPDATE_FAILED_TAKES_RETRY_AFTER = (
    "retry_after" in inspect.signature(UpdateFailed.__init__).parameters
)


def _update_failed(
    translation_key: str,
    retry_after: float | None = None,
    **placeholders: str,
) -> UpdateFailed:
    """A translated UpdateFailed, carrying retry_after where this Home Assistant
    supports it. The message comes from strings.json's `exceptions`.
    """
    kwargs: dict[str, Any] = {
        "translation_domain": DOMAIN,
        "translation_key": translation_key,
        "translation_placeholders": placeholders or None,
    }
    if retry_after is not None and _UPDATE_FAILED_TAKES_RETRY_AFTER:
        kwargs["retry_after"] = retry_after
    return UpdateFailed(**kwargs)


class _FetchLog:
    """Logs the best-effort fetches' failures once per outage.

    A fetch that fails keeps being retried on every poll. Warn on its first
    failure, log the repeats at debug, and say when it works again, so an
    outage logs a pair of lines per fetch rather than one per poll.
    """

    def __init__(self) -> None:
        self._failing: set[str] = set()

    def failed(self, what: str, err: Exception) -> None:
        if what in self._failing:
            _LOGGER.debug("Still could not fetch %s: %s", what, err)
            return
        self._failing.add(what)
        _LOGGER.warning("Could not fetch %s: %s", what, err)

    def succeeded(self, what: str) -> None:
        if what in self._failing:
            self._failing.discard(what)
            _LOGGER.info("Fetched %s again", what)


# Store(serialize_in_event_loop=False) serializes on a worker thread (Home
# Assistant 2025.12+). Older versions don't accept the argument, so check once.
_STORE_OFF_LOOP_KWARGS = (
    {"serialize_in_event_loop": False}
    if "serialize_in_event_loop" in inspect.signature(Store.__init__).parameters
    else {}
)


def async_get_entry_device(
    hass: HomeAssistant, identifier: tuple[str, str], entry_id: str
) -> dr.DeviceEntry | None:
    """The entry's device with this identifier, or None.

    device_registry.async_get_device is deprecated from 2026.9 (identifiers
    are unique per config entry now) and breaks in 2027.8. Its replacement
    doesn't exist before 2026.8, so fall back on older versions.
    """
    reg = dr.async_get(hass)
    if hasattr(reg, "async_get_device_by_identifier"):
        return reg.async_get_device_by_identifier(identifier, entry_id)
    return reg.async_get_device(identifiers={identifier})

_STORE_VERSION = 1

# Per-box .storage suffixes (each file is `haikubox.<serial>.<suffix>`). The
# current set must mirror the Store(...) constructors in __init__; the legacy
# set is the orphaned stores earlier versions wrote. Both are removed when the
# entry is removed (async_remove_stores); the legacy set is also cleaned up
# once per session at load.
_STORE_SUFFIXES = (
    "seen_species",
    "sp_codes",
    "sci_names",
    "last_seen",
    "daily_counts",
    "recent_events",
    "last_by_class",
    "seen_today",
)
_LEGACY_STORE_SUFFIXES = ("yearly", "seven_day", "sticky")

# Config entry whose runtime_data is the coordinator (lazily evaluated,
# so the forward reference to the class below is fine).
type HaikuboxConfigEntry = ConfigEntry[HaikuboxCoordinator]


# Bundled common-name → {eBird species_code, scientific name} fallback map.
# Haikubox's sp_code is the eBird species code (the image S3 is keyed by it),
# but we only *learn* a species' code and scientific name from the /detections
# sample, which omits rarely-heard species. This derived map (from the
# eBird/Clements taxonomy) lets daily-count-only species still resolve an image
# and a scientific name. See data/ebird_species_codes.json + NOTICE.
#
# Loaded once, off the event loop (~750 KB of JSON), via
# _async_load_ebird_species; _sp_code_for / _sci_name_for read the cache.
_EBIRD_SPECIES: dict[str, dict[str, str]] | None = None


def _read_ebird_species() -> dict[str, dict[str, str]]:
    """Blocking read+parse of the bundled map. Call only via the executor."""
    path = Path(__file__).parent / "data" / "ebird_species_codes.json"
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("names", {})
    except (OSError, ValueError):
        _LOGGER.warning("Could not load bundled eBird species map")
        return {}


async def _async_load_ebird_species(hass: HomeAssistant) -> None:
    """Populate the module-level eBird species cache once, off the event loop."""
    global _EBIRD_SPECIES
    if _EBIRD_SPECIES is None:
        _EBIRD_SPECIES = await hass.async_add_executor_job(_read_ebird_species)


def _ffmpeg_binary(hass: HomeAssistant) -> str | None:
    """Resolve the ffmpeg binary for audio normalization (None if unavailable).

    Prefer HA's ffmpeg component (bundled in standard installs); fall back to a
    binary on PATH. When neither exists, audio normalization is silently skipped
    and clips are served at their raw (quiet) level.
    """
    try:
        from homeassistant.components.ffmpeg import get_ffmpeg_manager

        return get_ffmpeg_manager(hass).binary
    except (KeyError, HomeAssistantError, ImportError, ValueError):
        # ValueError: get_ffmpeg_manager raises it when the ffmpeg component
        # isn't set up. ffmpeg is only an after-dependency (not forced), so on
        # a minimal install without it this is reached — fall back to PATH and,
        # failing that, None, rather than letting the whole coordinator fail to
        # construct.
        from shutil import which

        return which("ffmpeg")


def _local_day(first_seen: str, tz: tzinfo | None) -> str | None:
    """The box-local date of a first-seen value, as YYYY-MM-DD.

    The log holds two kinds of value: box-local dates, from the history, and
    UTC timestamps, from a live detection. A timestamp's own date is a day
    ahead of the box's every evening west of UTC, so convert it. `tz` None
    means the box's zone isn't known yet; use Home Assistant's, as the poll's
    `today` does.
    """
    if len(first_seen) == 10:
        return first_seen
    moment = _parse_dt(first_seen)
    if moment is None:
        return None
    local = moment.astimezone(tz) if tz else dt_util.as_local(moment)
    return local.date().isoformat()

class _BirdDaysCache(NamedTuple):
    """`_bird_days` as last computed, with the inputs it was computed from."""

    history: dict[str, dict[str, int]]  # the _daily_counts dict itself
    history_len: int
    codes: dict[str, str]  # the _sp_codes dict itself
    codes_len: int
    days: dict[str, dict[str, int]]

class HaikuboxCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Polls the Haikubox API and normalises the response for sensors."""

    def __init__(self, hass: HomeAssistant, entry: HaikuboxConfigEntry) -> None:
        serial = entry.data[CONF_SERIAL]
        # Poll interval is user-tunable (minutes); an options change reloads the
        # entry, so a new interval takes effect via this fresh coordinator.
        scan_minutes = entry.options.get(
            CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL // 60
        )
        super().__init__(
            hass,
            _LOGGER,
            # Include the serial so coordinator log lines disambiguate which box
            # they refer to when more than one Haikubox is configured.
            name=f"{DOMAIN} {serial}",
            config_entry=entry,
            update_interval=timedelta(minutes=scan_minutes),
        )
        self.serial = serial
        self.device_name = entry.data.get(CONF_DEVICE_NAME, "Haikubox")
        self._session = async_get_clientsession(hass)
        # All HTTP to the Haikubox API goes through this client (detections,
        # daily counts, and the box timezone — resolved lazily and cached there;
        # /daily-count is keyed to the box's local day, which may differ from the
        # HA host's).
        self._api = HaikuboxApiClient(self._session, serial)

        # Rarity baseline — a trailing RARITY_WINDOW_DAYS aggregate over the
        # per-day counts, rebuilt every poll (cheap). The `yearly_*` data keys /
        # `yearly_rank` record field that this feeds keep their names for
        # backward compatibility (entity ids, event payload, cards, docs).
        self._baseline_ranks: dict[str, int] = {}   # species → rank (1 = most common)
        self._baseline_species_count: int = 0
        # Whether the first-seen log has been reconciled against _daily_counts
        # at least once this session (the reconciliation otherwise runs only
        # when the per-day history changes).
        self._reconciled_once: bool = False

        # Rolling buffer of the most-recent detection EVENTS (newest-first,
        # capped at LAST_DETECTION_EVENT_LIMIT), persisted. This is what backs
        # last_detection: "the last detection" is the last detection no matter
        # how old, so it must NOT drain when the live /detections feed empties
        # (box offline). The buffer survives restarts and outages; its head is
        # the last_detection state. (Replaces the old sticky single — see #62.)
        # notable_species is deliberately NOT sticky: it's "notable observed in
        # the last 24 h", so it drains to unknown with its window.
        self._event_buffer: list[dict[str, Any]] = []

        # Bat support (entry data, changed via reconfigure, which reloads). Off:
        # bats are dropped at the door. On: they get their own sensors and
        # events. Bird figures exclude bats either way (see bats.py).
        self._bat_support: bool = entry.data.get(CONF_BAT_SUPPORT, DEFAULT_BAT_SUPPORT)
        # The newest bird and newest bat event, persisted on their own: the
        # shared 50-event buffer can be a single night of bats, so deriving
        # last_bird_detection from it would lose the bird after a restart.
        self._last_by_class: dict[str, dict[str, Any] | None] = {BIRD: None, BAT: None}
        # Bats in the recent window on the previous poll (edge detection for
        # bat watched_species), like _prev_recent_species for birds.
        self._prev_recent_bats: set[str] | None = None

        # Persistent stores. Kept as SEPARATE files on purpose — do NOT merge
        # them into one combined store. Each is saved independently (gated by its
        # own dirty flag), and they change at very different cadences: last_seen
        # and recent_events on nearly every active poll, but daily_counts (the
        # large, full-box-lifetime history) only ~once a day, and the lookup maps
        # only when a new species appears. Combining them would rewrite the whole
        # blob — including the big daily_counts — on every poll that touches the
        # frequently-changing data, multiplying disk writes (flash/SD wear) for
        # no functional gain. The current split keeps each write proportional to
        # what actually changed. (See _STORE_SUFFIXES for the removal list.)
        self._store            = Store(hass, _STORE_VERSION, f"{DOMAIN}.{serial}.seen_species")
        self._sp_codes_store   = Store(hass, _STORE_VERSION, f"{DOMAIN}.{serial}.sp_codes")
        self._sci_names_store  = Store(hass, _STORE_VERSION, f"{DOMAIN}.{serial}.sci_names")
        self._last_seen_store  = Store(hass, _STORE_VERSION, f"{DOMAIN}.{serial}.last_seen")
        # Every day of the box's life by species, by far the largest store, so
        # it's serialized off the event loop where Home Assistant supports that.
        self._daily_store      = Store(
            hass, _STORE_VERSION, f"{DOMAIN}.{serial}.daily_counts", **_STORE_OFF_LOOP_KWARGS
        )
        self._events_store     = Store(hass, _STORE_VERSION, f"{DOMAIN}.{serial}.recent_events")
        self._by_class_store   = Store(hass, _STORE_VERSION, f"{DOMAIN}.{serial}.last_by_class")
        self._seen_today_store = Store(hass, _STORE_VERSION, f"{DOMAIN}.{serial}.seen_today")
        # Which best-effort fetches are failing, so each logs once per outage.
        self._fetch_log = _FetchLog()

        # In-memory store state
        self._seen_species: dict[str, str] = {}          # species → first_seen ISO
        self._sp_codes: dict[str, str] = {}              # species → sp_code
        self._sci_names: dict[str, str] = {}             # species → scientific_name
        self._last_seen: dict[str, str] = {}             # species → last_seen ISO
        self._baseline_items: list[dict[str, Any]] = []    # trailing-window baseline [{species, count, rank}]
        self._daily_counts: dict[str, dict[str, int]] = {}  # date_str → {species: count}, full lifetime
        self._bird_days_cache: _BirdDaysCache | None = None
        self._stats_imported_date: date | None = None    # long-term statistics backfill, once per box-day
        self._backfill_complete: bool = False            # reached the pre-install 404 floor
        self._backfill_cursor: str | None = None         # oldest date the deep backfill has probed
        self._backfill_misses: int = 0                   # consecutive 404s at the leading (oldest) edge

        # Automation-event edge detection. Species present in the recent
        # window on the previous poll — used to fire unusual_visitor only on
        # a species's (re)appearance, not every poll while it lingers. None
        # until the first poll of the session establishes the baseline; that
        # first poll fires no unusual_visitor events (avoids a restart flood).
        self._prev_recent_species: set[str] | None = None

        # first_of_day: the species already announced on the box's current
        # local day, and that day's date (ISO). Persisted, so a restart mid-day
        # doesn't announce them again. `_first_of_day_primed` is False until
        # the first evaluation of a session: a fresh install, or a restart onto
        # a new day, records what's already been heard without announcing it.
        # `_first_of_day_tz` is the box timezone at the last evaluation (None
        # while it falls back to HA's), so a late-resolving zone that moves the
        # date isn't mistaken for midnight.
        self._seen_today: set[str] = set()
        self._seen_today_date: str | None = None
        self._first_of_day_primed: bool = False
        self._first_of_day_tz: tzinfo | None = None

        # Species photo cache (downloads once, served via our static path)
        self._images = ImageCache(hass, self._session)
        # Detection-audio cache (downloads recent clips, served via our static path);
        # ffmpeg (bundled with HA) is used to peak-normalize the quiet clips.
        # The whole pipeline is opt-in (read once here; options changes reload
        # the entry, so this is re-evaluated): when off, nothing is indexed,
        # fetched, normalized or pruned, and no audio_url is exposed.
        self._audio = AudioCache(
            hass,
            self._session,
            self.serial,
            _ffmpeg_binary(hass),
            entry.options.get(CONF_AUDIO_NORM_TARGET, DEFAULT_AUDIO_NORM_TARGET),
        )
        self._audio_enabled = entry.options.get(
            CONF_AUDIO_ENABLED, DEFAULT_AUDIO_ENABLED
        )
        # Per-poll map: species code → its most-recent clip URL (for audio resolve)
        self._latest_wav_by_species: dict[str, str] = {}

    @staticmethod
    async def async_remove_stores(hass: HomeAssistant, serial: str) -> None:
        """Delete this box's persistent .storage files (current + legacy).

        Called from async_remove_entry when the integration entry is removed.
        Store.async_remove() no-ops if a file is already gone. The shared image
        cache under config/.haikubox_cache/ is NOT touched here — it's keyed by
        species code, not serial, so it's cleaned up only when the last box
        goes away (see __init__.async_remove_entry)."""
        for suffix in (*_STORE_SUFFIXES, *_LEGACY_STORE_SUFFIXES):
            await Store(
                hass, _STORE_VERSION, f"{DOMAIN}.{serial}.{suffix}"
            ).async_remove()

    # ------------------------------------------------------------------
    # DataUpdateCoordinator interface
    # ------------------------------------------------------------------

    async def _async_update_data(self) -> dict[str, Any]:
        # Anchor "today" to the box's OWN timezone, NOT UTC. The /daily-count
        # endpoint is keyed to the box's local calendar day, and the per-day
        # store, 7-day window, and once-per-day refresh should all turn over on
        # that same local midnight. A UTC "today" runs ahead of the box's day
        # every evening west of UTC, so the today /daily-count request asked for
        # a not-yet-existent date (HTTP 400) and zeroed "Detections today" until
        # UTC midnight. The box's tz comes from the API (it may differ from the
        # HA host's); until it resolves, dt_util.now() falls back to HA's tz.
        # (Supersedes the earlier UTC anchoring from issue #16.)
        box_tz = await self._api.async_box_tz()
        today = dt_util.now(box_tz).date()

        # Today's TRUE per-species counts. The /detections feed is only a
        # ≤5-per-species recency sample, so daily *volume* and diversity must
        # come from /daily-count (the same source as the rarity baseline).
        # Today is a partial, still-accumulating calendar day; fetched fresh
        # each poll, first, since a box with no completed day yet ranks from
        # it (below). On a transient error, everything built from today's
        # counts is None (unknown) rather than 0 or empty: today_total and
        # bat_today_total are TOTAL_INCREASING, so a bogus 0 mid-day would be
        # treated by HA's recorder as a counter reset and double-count the day
        # on recovery, and the diversity, top-species and bats-today sensors
        # would dip to 0 for the poll.
        today_ok = True
        try:
            today_all = await self._api.fetch_daily_count(today.isoformat()) or {}
        except HaikuboxApiError as err:
            self._fetch_log.failed("today's daily count", err)
            today_all = {}
            today_ok = False
        else:
            self._fetch_log.succeeded("today's daily count")

        # Keep the per-day counts store fresh (fetch newly-completed days +
        # a throttled chunk of historical backfill), then rebuild the rarity
        # baseline by aggregating the trailing RARITY_WINDOW_DAYS. This slides
        # continuously, so it never resets on Jan 1 the way /yearly-count did.
        daily_changed, history_ok = await self._ensure_daily_counts(today)
        self._rebuild_baseline(today)

        # No baseline: no completed day in the rarity window holds a bird.
        # If a download failed, fail loudly instead of computing silently-wrong
        # rankings: that's a fresh install whose first /daily-count fetch
        # failed (any prior success rehydrates _daily_counts from .storage at
        # load time), and HA retries the first refresh automatically, so this
        # self-heals. If both succeeded, the box has no completed day with
        # data yet (set up on its first day) or was silent all window, so rank
        # from today's counts until a completed day lands. Before the box's
        # first detection there's nothing to rank, and the poll goes ahead
        # with an empty baseline rather than failing until morning.
        if not self._baseline_ranks:
            if not (history_ok and today_ok):
                raise _update_failed("no_baseline")
            today_birds, _ = split_counts(today_all, self._is_bat)
            self._baseline_ranks, self._baseline_species_count, self._baseline_items = (
                _ranks_from_counts(today_birds)
            )

        # Backfill HA long-term statistics straight from the per-day counts store
        # (no API call). Once per box-local calendar day; idempotent, so it also
        # fills days as the deep backfill keeps accumulating them. No recorder →
        # skip cleanly for the day.
        if self._stats_imported_date != today:
            if "recorder" not in self.hass.config.components:
                self._stats_imported_date = today
            elif self._daily_counts:
                try:
                    await self._import_history_statistics()
                    self._stats_imported_date = today
                except HomeAssistantError as err:
                    _LOGGER.warning("Could not import history statistics: %s", err)

        try:
            fetched_raw = await self._api.fetch_detections(DAILY_WINDOW_HOURS)
        except HaikuboxApiError as err:
            raise _update_failed(
                "cannot_connect", self._compute_retry_after(err), error=str(err)
            ) from err

        # Split off the bats. Everything below that works on `daily_raw` is the
        # bird pipeline and sees birds only; bats go through _update_bats, and
        # only when bat support is on. last_detection is the one shared view.
        daily_raw, bat_raw = split_detections(fetched_raw)
        if not self._bat_support:
            bat_raw = {"detections": []}
        # Captured before the bootstrap below seeds it, so bats seed too.
        fresh_install = not self._seen_species

        # Single API call: the 24h window is a superset of the 1h window we
        # used to fetch separately. Derive the recent subset client-side at
        # the raw level so `count` on recent_detections items reflects
        # detections-in-last-hour, not detections-in-last-24h.
        recent_hours = self.config_entry.options.get(
            CONF_RECENT_WINDOW_HOURS, RECENT_WINDOW_HOURS
        )
        recent_threshold = datetime.now(UTC) - timedelta(hours=recent_hours)
        recent_raw = {"detections": _filter_by_dt(daily_raw, recent_threshold)}

        # Map each species → its most-recent clip URL (a ~1h presigned FLAC).
        # The audio cache/resolve below works off this; empty when audio is
        # unavailable (or in the offline smoke), which short-circuits it.
        self._latest_wav_by_species = _latest_wav_by_species(daily_raw)

        detections = _normalise_detections(recent_raw)
        _apply_rarity_scores(detections, self._baseline_ranks, self._baseline_species_count)
        # The same for bats (empty when bat support is off).
        bat_recent = _normalise_detections(
            {"detections": _filter_by_dt(bat_raw, recent_threshold)}
        )

        # "Daily" sensors use a true trailing 24-hour window derived from
        # /detections (not the server-side calendar-day /daily-count),
        # ordered by detection count so daily_top_species ranks by 24h volume.
        # Normalised here (earlier than its downstream uses) so the
        # fresh-install bootstrap below sees the full 24h species list
        # before the recent-window new-species loop populates _seen_species
        # from the 1h subset — the gap that issue #14 surfaced.
        daily_count = sorted(
            _normalise_detections(daily_raw),
            key=lambda x: x.get("count", 0),
            reverse=True,
        )
        _apply_rarity_scores(daily_count, self._baseline_ranks, self._baseline_species_count)

        # Cache images and rewrite image_url to local path
        for d in detections:
            if d.get("sp_code"):
                d["image_url"] = await self._images.async_fetch(d["sp_code"])

        # Snapshot last_seen before the update loop overwrites it, so the
        # unusual_visitor event can measure each species' absence gap against
        # when we *previously* heard it (not this poll's timestamp).
        prior_last_seen = dict(self._last_seen)

        # Update sp_codes, scientific_name, and last_seen lookups. The
        # dirty flags also accumulate adds from the bootstrap below, so
        # one save per dict at the end covers both populations.
        sp_codes_dirty = False
        sci_names_dirty = False
        last_seen_dirty = False
        for d in detections:
            sp = d["species"]
            if d.get("sp_code") and sp not in self._sp_codes:
                self._sp_codes[sp] = d["sp_code"]
                sp_codes_dirty = True
            if d.get("scientific_name") and sp not in self._sci_names:
                self._sci_names[sp] = d["scientific_name"]
                sci_names_dirty = True
            ts = d.get("last_seen")
            if ts and _moment(ts) > _moment(self._last_seen.get(sp)):
                self._last_seen[sp] = ts
                last_seen_dirty = True

        seen_dirty = False

        # Reconcile the lifetime first-seen log against the per-day history —
        # only when that history actually changed this poll (new/backfilled
        # days), or once per session as a safety net. Walking all of
        # _daily_counts every poll is wasted work once the store is stable.
        if daily_changed or not self._reconciled_once:
            live = {d["species"] for d in detections + bat_recent}
            if self._reconcile_first_seen(today, box_tz, live):
                seen_dirty = True
            self._reconciled_once = True

        # Fresh-install bootstrap for _seen_species. Must run BEFORE the
        # recent-window loop below; otherwise that loop would seed
        # _seen_species from the 1h subset only and species detected 2-24h
        # ago would silently miss their "new" flagging until they next
        # appear in a recent window (issue #14). The reconciliation above
        # has already logged every species in the stored history, so this
        # adds only the ones heard today (not yet a completed day) and keeps
        # the history's dates.
        #
        # Also fills _sp_codes / _sci_names / _last_seen for all the 24h
        # species so their records in new_species.detections have full
        # metadata (image_url, scientific_name, last_seen) on poll 1 —
        # without this, the detections loop above would only have populated
        # the lookups for the 1h subset and tail species would render with
        # the placeholder until they next hit the recent window (issue #27).
        #
        # We use each species' *earliest* dt in the 24h window as
        # first_seen — accurate for our observation window (the box's
        # true lifetime first-detection date is fundamentally
        # inaccessible). daily_count carries last_seen (the max dt per
        # species); the actual earliest dt has to come from the raw
        # payload (issue #19 item F).
        # Image fetches populate the cache so _build_new_species_history
        # (which reads via url_for) returns cached URLs for seeded species.
        if fresh_install and daily_count:
            first_seen_by_species = _first_seen_per_species(daily_raw)
            for d in daily_count:
                sp = d["species"]
                if not sp:
                    continue
                if d.get("sp_code"):
                    await self._images.async_fetch(d["sp_code"])
                    if sp not in self._sp_codes:
                        self._sp_codes[sp] = d["sp_code"]
                        sp_codes_dirty = True
                if d.get("scientific_name") and sp not in self._sci_names:
                    self._sci_names[sp] = d["scientific_name"]
                    sci_names_dirty = True
                ts = d.get("last_seen")
                if ts and _moment(ts) > _moment(self._last_seen.get(sp)):
                    self._last_seen[sp] = ts
                    last_seen_dirty = True
                # Prefer the actual earliest dt; fall back to last_seen
                # then to today if neither parses (the original behaviour).
                if sp not in self._seen_species:
                    self._seen_species[sp] = (
                        first_seen_by_species.get(sp)
                        or d.get("last_seen")
                        or today.isoformat()
                    )
                    seen_dirty = True

        # Bats get the same lookups (their codes are what lets bats.is_bat_name
        # recognise them in /daily-count) and, on a fresh install, the same
        # first-seen seeding as the birds above, so they don't all fire as new.
        bat_24h = _normalise_detections(bat_raw)
        bat_first_seen = _first_seen_per_species(bat_raw) if fresh_install else {}
        for d in bat_24h:
            sp = d["species"]
            if not sp:
                continue
            if d.get("sp_code"):
                await self._images.async_fetch(d["sp_code"])
                if sp not in self._sp_codes:
                    self._sp_codes[sp] = d["sp_code"]
                    sp_codes_dirty = True
            if d.get("scientific_name") and sp not in self._sci_names:
                self._sci_names[sp] = d["scientific_name"]
                sci_names_dirty = True
            ts = d.get("last_seen")
            if ts and _moment(ts) > _moment(self._last_seen.get(sp)):
                self._last_seen[sp] = ts
                last_seen_dirty = True
            if fresh_install and sp not in self._seen_species:
                self._seen_species[sp] = bat_first_seen.get(sp) or ts or today.isoformat()
                seen_dirty = True

        if sp_codes_dirty:
            await self._sp_codes_store.async_save(self._sp_codes)
        if sci_names_dirty:
            await self._sci_names_store.async_save(self._sci_names)
        if last_seen_dirty:
            await self._last_seen_store.async_save(self._last_seen)

        # Track new (never-before-seen) species from the recent window.
        # On a fresh install this is a no-op (the bootstrap above already
        # covered everything in the 24h superset); on established installs
        # this is the live new-species detector. `newly_seen` drives the
        # new_species automation event — naturally silent on fresh install
        # since the bootstrap pre-seeded _seen_species.
        newly_seen: set[str] = set()
        for d in detections:
            sp = d["species"]
            if sp not in self._seen_species:
                self._seen_species[sp] = d.get("last_seen") or today.isoformat()
                newly_seen.add(sp)
                seen_dirty = True
        # The same for bats in the recent window (empty when bat support is off).
        for d in bat_recent:
            d["image_url"] = self._images.url_for(d.get("sp_code"))
        newly_seen_bats: set[str] = set()
        for d in bat_recent:
            sp = d["species"]
            if sp and sp not in self._seen_species:
                self._seen_species[sp] = d.get("last_seen") or today.isoformat()
                newly_seen_bats.add(sp)
                seen_dirty = True
        if seen_dirty:
            await self._store.async_save(self._seen_species)

        # Split today's counts (fetched at the top) now, so bat names learned
        # from this poll's detections count.
        today_species, today_bats = split_counts(today_all, self._is_bat)

        # rarest_species: species heard in the last 7 days, scored by the
        # trailing-window rarity baseline: the completed days in the store
        # plus today's counts. If today's counts couldn't be fetched, the 24h
        # /detections sample stands in for them, so today's species still show.
        seven_day_rare = self._build_rarest(
            today_species
            if today_ok
            else {d["species"]: d.get("count", 0) for d in daily_count if d.get("species")},
            today,
        )

        # Notability: weighted blend of rarity_score (yearly-rank-derived,
        # stable across the day) and recency_score (linear decay over a 24h
        # window). The user controls the blend via a config option; high
        # weight on rarity → stable list dominated by long-tail species; high
        # weight on recency → dynamic list of what just happened. Computed over
        # the 24h list (not the 1h subset) so recency has real dynamic range.
        # notable is deliberately NOT sticky — it drains with its 24h window
        # (#62), so notable_detection in the data dict is the current top, or
        # None when the window is empty (box quiet/offline) → sensor "unknown".
        rarity_weight = self.config_entry.options.get(
            CONF_NOTABLE_RARITY_WEIGHT, DEFAULT_NOTABLE_RARITY_WEIGHT
        ) / 100.0
        _apply_notability_scores(
            daily_count,
            datetime.now(UTC),
            NOTABILITY_WINDOW_HOURS,
            rarity_weight,
        )
        notable = sorted(
            daily_count, key=lambda x: x.get("notability_score", 0), reverse=True
        )

        # last_detection is backed by a persisted rolling buffer of recent
        # EVENTS (per-event, newest-first, capped at LAST_DETECTION_EVENT_LIMIT),
        # NOT the live feed — so "the last detection" persists across restarts
        # and outages (#62). Build this poll's events (they still carry their
        # transient `wav` for the audio fetch below), merge the new ones into the
        # buffer, and persist when it changes.
        # With bat support on, the buffer (and so last_detection) takes birds
        # and bats alike; each event is tagged with its classification.
        poll_events = _build_recent_events(
            {"detections": daily_raw["detections"] + bat_raw["detections"]},
            self._baseline_ranks,
            self._baseline_species_count,
            self._images.url_for,
            LAST_DETECTION_EVENT_LIMIT,
        )
        for ev in poll_events:
            ev["classification"] = classification(ev.get("sp_code"))
        if self._merge_event_buffer(poll_events):
            await self._events_store.async_save(self._event_buffer)

        # The newest bird and bats, each from its own class's detections: the
        # mixed list above is capped at the newest events, which on a busy
        # morning are all birds (and on a busy night all bats).
        bird_head = _build_recent_events(
            daily_raw, self._baseline_ranks, self._baseline_species_count,
            self._images.url_for, 1,
        )
        bat_events = _build_recent_events(
            bat_raw, self._baseline_ranks, self._baseline_species_count,
            self._images.url_for, LAST_DETECTION_EVENT_LIMIT,
        )
        for ev in bird_head:
            ev["classification"] = BIRD
        for ev in bat_events:
            ev["classification"] = BAT
        prior_bat = self._last_by_class[BAT]
        if self._update_last_by_class(bird_head + bat_events):
            await self._by_class_store.async_save(self._last_by_class)

        # Detection audio: download clips while their ~1h presigned URLs are
        # fresh, then prune. This runs before the automation events below, so
        # an event's audio_url finds its clip. ALWAYS cache the headline
        # records (last bird + notable) and the birds that can fire an event
        # — a couple of clips/poll, gentle on Haikubox's API — kept for
        # HEADLINE_AUDIO_DAYS. With audio_cache_days > 0, ALSO cache the full
        # recent feed for that many days (power users; heavier download). The
        # retention floor is the headline window. _with_links resolves the
        # stable /local audio_url; the signed source URL is never stored.
        if self._audio_enabled and self._latest_wav_by_species:
            full_days = self.config_entry.options.get(
                CONF_AUDIO_CACHE_DAYS, DEFAULT_AUDIO_CACHE_DAYS
            )
            if full_days > 0:
                for wav in self._latest_wav_by_species.values():
                    await self._audio.async_fetch(wav)
                for ev in poll_events:
                    if ev.get("wav") and ev.get("classification") != BAT:
                        await self._audio.async_fetch(ev["wav"])
            else:
                # Detection events only fire for a species recorded for the
                # first time or one that just entered the recent window, so
                # those are a small superset of this poll's event species.
                entered = set(newly_seen)
                if self._prev_recent_species is not None:
                    entered |= {d["species"] for d in detections} - self._prev_recent_species
                headline = {
                    (bird_head[0].get("sp_code") if bird_head else None),
                    (notable[0].get("sp_code") if notable else None),
                    *(d.get("sp_code") for d in detections if d["species"] in entered),
                }
                for code in headline:
                    wav = self._latest_wav_by_species.get(code)
                    if wav:
                        await self._audio.async_fetch(wav)
            await self._audio.async_prune(
                max(HEADLINE_AUDIO_DAYS, full_days), MAX_AUDIO_BYTES
            )

        # Fire automation events (new_species / unusual_visitor /
        # watched_species) for this poll's qualifying species, then advance
        # the recent-window baseline.
        self._fire_detection_events(detections, newly_seen, prior_last_seen)
        if self._bat_support:
            self._fire_bat_events(bat_recent, newly_seen_bats, bat_events, prior_bat)

        today_total = sum(today_species.values()) if today_ok else None

        # first_of_day comes from today's true counts, which are complete and
        # keyed to the box's local day. Skipped when they couldn't be fetched,
        # so a blip neither announces nor forgets anything.
        if today_ok:
            await self._async_fire_first_of_day(
                {**today_species, **(today_bats if self._bat_support else {})},
                daily_count + bat_24h,
                today,
                box_tz,
            )

        # Activity-vs-typical and new-species-momentum figures (store-only).
        metrics = self._compute_window_metrics(today, box_tz)
        typical_daily = metrics["typical_daily"]
        latest_day_total = metrics["latest_day_total"]
        latest_day = metrics["latest_day_date"]
        new_species_window = metrics["new_species_window"]
        days_since_new = metrics["days_since_new"]

        # last_detection's list + head come from the persisted event buffer (not
        # the live feed), so they never drain on an outage (#62). _buffer_view()
        # returns copies with fresh /local images + current rarity/links, leaving
        # the stored buffer untouched. notable stays live — its list + head drain
        # to [] / None with the 24h window.
        recent_events_out = _ranked(self._with_links(self._buffer_view()))
        notable_out = _ranked(self._with_links(notable))
        new_species_out = _ranked(self._with_links(self._build_new_species_history()))

        return {
            # key == sensor id; the public list attribute is always
            # `detections`. Singular keys are a single record (or None); plural
            # keys are ranked lists. last_detection's record + list come from the
            # persisted event buffer (per-event; survives restarts/outages);
            # notable_detection is the live current top (None when its 24h window
            # is empty → sensor "unknown"). Other lists are per-species.
            "recent_detections": _ranked(self._with_links(detections)),  # 1h, by recency (drains)
            "last_detection": recent_events_out[0] if recent_events_out else None,  # buffer head — persists
            "recent_events": recent_events_out,              # per-event buffer, newest-first
            "notable_detection": notable_out[0] if notable_out else None,  # live; None → "unknown"
            # Capped (≤5/species) trailing-24h list from /detections. NOT the
            # daily_count *sensor's* value (that's today_total) — hence the
            # distinct key, to avoid conflating the two. Kept for the
            # extended-silence emptiness check and rarest's "seen today"
            # membership, both of which only need presence, not true counts.
            "detections_24h": daily_count,
            "daily_top_species": (                           # true counts, today
                _ranked(self._with_links(self._build_today_top(today_species)))
                if today_ok else None
            ),
            "notable_detections": notable_out,               # by notability; drains with 24h window
            # Sticky lifetime-history list (N most recently first-seen
            # species, newest first). Derived from _seen_species, not from
            # the current poll's new arrivals — populated on a fresh box
            # as soon as the bootstrap fills _seen_species, and stays
            # populated forever after.
            "new_detections": new_species_out,
            "new_detection": new_species_out[0] if new_species_out else None,  # sticky
            "lifetime_species_count": self.lifetime_species_count,
            "yearly_top_species": self._with_links(self._build_baseline_top()),  # by trailing-window count (own rank)
            "rarest_species": _ranked(self._with_links(seven_day_rare)),       # by rarity
            "watched_species": _ranked(self._with_links(self._build_watched())),  # user watch-list, by recency
            "today_total": today_total,                       # true daily total (/daily-count)
            "today_species": today_species if today_ok else None,  # true per-species map (diversity)
            "typical_daily_count": typical_daily,             # mean active completed-day total
            "latest_day_total": latest_day_total,             # most recent completed day's total
            "latest_day_date": latest_day,                    # its date (ISO)
            "new_species_window": new_species_window,         # first-seen in last N days
            "days_since_new_species": days_since_new,         # since most recent lifetime-first
            # Backfill coverage (diagnostic): how far back the daily-count
            # history reaches, how many days are stored, and whether the
            # backward backfill has reached the box's install floor.
            "history_earliest": min(self._daily_counts) if self._daily_counts else None,
            "history_days_recorded": len(self._daily_counts),
            "history_complete": self._backfill_complete,
            # Bat sensors (only created with bat support on; the keys are
            # always present so turning it on needs no other change).
            "last_bird_detection": self._class_head(BIRD),
            "last_bat_detection": self._class_head(BAT),
            "bat_today_total": (
                (sum(today_bats.values()) if today_ok else None)
                if self._bat_support else 0
            ),
            "bats_today": (
                (_ranked(self._with_links(self._build_bats_today(today_bats))) if today_ok else None)
                if self._bat_support else []
            ),
        }

    # ------------------------------------------------------------------
    # Automation events
    # ------------------------------------------------------------------

    def _fire_detection_events(
        self,
        detections: list[dict[str, Any]],
        newly_seen: set[str],
        prior_last_seen: dict[str, str],
    ) -> None:
        """Fire new_species / unusual_visitor bus events for this poll.

        `detections` is the recent (1h) per-species list with rarity and
        image metadata; `newly_seen` are species first recorded this poll
        (the live new-species detector, empty on a fresh-install bootstrap);
        `prior_last_seen` is the last-seen map as it was *before* this poll's
        update — used to measure each species' absence gap.
        """
        by_species = {d["species"]: d for d in detections if d.get("species")}
        current_recent = set(by_species)

        # new_species — genuinely new arrivals. Naturally silent on a fresh
        # install (the bootstrap pre-seeds _seen_species, so newly_seen is
        # empty); on established installs these are real first-ever records.
        for sp in newly_seen:
            self._fire_event(
                TRIGGER_NEW_SPECIES,
                by_species[sp],
                lifetime_species_count=self.lifetime_species_count,
            )

        # unusual_visitor — a known species reappearing after a long absence.
        # Skipped on the first poll of the session (no baseline yet) so a
        # restart doesn't replay every long-absent bird currently in the
        # window. The "newly present vs. previous window" gate then prevents
        # re-firing while a bird lingers across polls.
        if self._prev_recent_species is not None:
            threshold_days = self.config_entry.options.get(
                CONF_ABSENCE_DAYS, DEFAULT_ABSENCE_DAYS
            )
            now = datetime.now(UTC)
            for sp in current_recent - self._prev_recent_species:
                if sp in newly_seen:
                    continue  # brand-new → already fired as new_species
                prior = _parse_dt(prior_last_seen.get(sp))
                if prior is None:
                    continue
                days_absent = (now - prior).days
                if days_absent >= threshold_days:
                    self._fire_event(
                        TRIGGER_UNUSUAL_VISITOR,
                        by_species[sp],
                        days_absent=days_absent,
                    )

        # watched_species — a user-chosen species entered the recent window.
        # Edge-gated against the previous poll (fires on appearance, not every
        # poll while it lingers) and silent on the first poll, like the others.
        # A newly-seen species that's also watched fires both events — both true.
        watched = self._watched_species()
        if watched and self._prev_recent_species is not None:
            for sp in current_recent - self._prev_recent_species:
                if sp.casefold() in watched:
                    self._fire_event(TRIGGER_WATCHED_SPECIES, by_species[sp])

        self._prev_recent_species = current_recent

    def _watched_species(self) -> set[str]:
        """Case-folded set of common names to watch, from the options flow:
        the pick-list selections plus the free-text list (one name per line)."""
        opts = self.config_entry.options
        names = list(opts.get(CONF_WATCHED_SPECIES) or [])
        names += [ln.strip() for ln in (opts.get(CONF_WATCHED_EXTRA) or "").splitlines()]
        return {n.casefold() for n in names if n.strip()}

    def _fire_bat_events(
        self,
        bat_recent: list[dict[str, Any]],
        newly_seen_bats: set[str],
        bat_events: list[dict[str, Any]],
        prior_bat: dict[str, Any] | None,
    ) -> None:
        """Fire this poll's bat events: new_species and watched_species exactly
        as for birds, and bat_activity when bats are heard after at least
        BAT_ACTIVITY_QUIET_MINUTES without one. Bats aren't rarity-ranked, so
        there's no unusual_visitor for them. `bat_events` is this poll's bat
        events; `prior_bat` is the newest bat event as it was before this
        poll."""
        by_species = {d["species"]: d for d in bat_recent if d.get("species")}
        bat_species_seen = sum(1 for sp in self._seen_species if self._is_bat(sp))
        for sp in newly_seen_bats:
            self._fire_event(
                TRIGGER_NEW_SPECIES, by_species[sp], lifetime_species_count=bat_species_seen
            )

        current = set(by_species)
        watched = self._watched_species()
        if watched and self._prev_recent_bats is not None:
            for sp in current - self._prev_recent_bats:
                if sp.casefold() in watched:
                    self._fire_event(TRIGGER_WATCHED_SPECIES, by_species[sp])
        self._prev_recent_bats = current

        # No previous bat (first run, or bats newly enabled): nothing to measure
        # a quiet spell against, so this poll only establishes the baseline.
        prior_dt = _parse_dt(prior_bat.get("last_seen")) if prior_bat else None
        if prior_dt is None:
            return
        new_bats = [
            ev for ev in bat_events
            if (dt := _parse_dt(ev.get("last_seen"))) is not None
            and dt > prior_dt
        ]
        if not new_bats:
            return
        first = min(_parse_dt(ev["last_seen"]) for ev in new_bats)
        quiet = first - prior_dt
        if quiet >= timedelta(minutes=BAT_ACTIVITY_QUIET_MINUTES):
            newest = max(new_bats, key=lambda ev: _parse_dt(ev["last_seen"]))
            self._fire_event(
                TRIGGER_BAT_ACTIVITY,
                newest,
                count=len(new_bats),
                quiet_minutes=int(quiet.total_seconds() // 60),
            )

    async def _async_fire_first_of_day(
        self,
        today_counts: dict[str, int],
        records: list[dict[str, Any]],
        today: date,
        box_tz: tzinfo | None,
    ) -> None:
        """Fire first_of_day for each species heard for the first time today.

        `today_counts` is today's per-species counts from /daily-count (birds,
        plus bats with bat support on), so its keys are exactly the species the
        box has heard on its local day. `records` are this poll's per-species
        24 h records from /detections, used for the payload when the species
        has one. The set of species already announced resets when the box-local
        date changes. The first evaluation of a session is quiet when it has to
        start a new set (a fresh install, or a restart onto a new day), so setup
        never announces a burst of species heard hours ago; a restart later the
        same day restores the saved set and carries on. If the box timezone
        resolves after the first evaluation and that moves the date, the new
        day is recorded quietly too, rather than mistaken for midnight.
        """
        local_today = today.isoformat()
        zone_changed = self._first_of_day_primed and box_tz != self._first_of_day_tz
        self._first_of_day_tz = box_tz
        changed = False
        quiet = False
        if self._seen_today_date != local_today:
            quiet = zone_changed or not self._first_of_day_primed
            self._seen_today = set()
            self._seen_today_date = local_today
            changed = True
        self._first_of_day_primed = True

        by_species = {r["species"]: r for r in records if r.get("species")}
        new = [
            sp for sp, n in today_counts.items()
            if sp and isinstance(n, int) and n > 0 and sp not in self._seen_today
        ]
        # Oldest first, by the newest sampled detection (close to the first one
        # for a species just heard); species with no sample last.
        no_sample = datetime.max.replace(tzinfo=UTC)
        new.sort(
            key=lambda sp: (
                _parse_dt((by_species.get(sp) or {}).get("last_seen")) or no_sample,
                sp,
            )
        )

        for sp in new:
            self._seen_today.add(sp)
            changed = True
            if quiet:
                continue
            record = self._first_of_day_record(sp, by_species.get(sp), today_counts[sp])
            # Fetch the call clip first, so the event's audio_url finds it (the
            # headline audio step above only covers this poll's recent species).
            wav = self._latest_wav_by_species.get(record["sp_code"])
            if wav and self._audio_enabled and record["classification"] != BAT:
                await self._audio.async_fetch(wav)
            self._fire_event(TRIGGER_FIRST_OF_DAY, record, local_date=local_today)

        if changed:
            await self._seen_today_store.async_save(
                {"date": self._seen_today_date, "species": sorted(self._seen_today)}
            )

    def _first_of_day_record(
        self, species: str, sampled: dict[str, Any] | None, count: int
    ) -> dict[str, Any]:
        """The first_of_day payload record: the species' 24 h record when the
        /detections sample has one, else built from the lookups (as for
        daily_top_species), with today's true count. Rarity is for birds only."""
        rec = dict(sampled or {})
        sp_code = rec.get("sp_code") or self._sp_code_for(species)
        bat = is_bat_code(sp_code) or self._is_bat(species)
        rec.update(
            species=species,
            sp_code=sp_code,
            scientific_name=rec.get("scientific_name") or self._sci_name_for(species),
            image_url=self._images.url_for(sp_code),
            last_seen=rec.get("last_seen") or self._last_seen.get(species),
            count=count,
            classification=BAT if bat else BIRD,
        )
        if bat:
            rec["rarity_score"] = None
            rec["yearly_rank"] = None
        elif "rarity_score" not in rec:
            rank = self._baseline_ranks.get(species, self._baseline_species_count)
            rec["rarity_score"] = round(rank / max(self._baseline_species_count, 1), 4)
            rec["yearly_rank"] = rank
        return rec

    def _update_last_by_class(self, events: list[dict[str, Any]]) -> bool:
        """Keep the newest bird and newest bat event, given candidates tagged
        with their classification. Returns whether either changed (→ persist)."""
        changed = False
        for cls in (BIRD, BAT):
            stored = self._last_by_class[cls]
            stored_dt = _parse_dt(stored.get("last_seen")) if stored else None
            for ev in events:
                if ev.get("classification") != cls:
                    continue
                dt = _parse_dt(ev.get("last_seen"))
                if dt is not None and (stored_dt is None or dt > stored_dt):
                    stored = {k: v for k, v in ev.items() if k != "wav"}
                    stored_dt = dt
                    changed = True
            self._last_by_class[cls] = stored
        return changed

    def _class_head(self, cls: str) -> dict[str, Any] | None:
        """Display copy of the newest bird or bat event (fresh image, links)."""
        rec = self._last_by_class[cls]
        if rec is None:
            return None
        rec = dict(rec)
        img = self._images.url_for(rec.get("sp_code"))
        if img:
            rec["image_url"] = img
        return self._with_links([rec])[0]

    def _build_bats_today(self, today_bats: dict[str, int]) -> list[dict[str, Any]]:
        """Today's bats by TRUE detection count (from /daily-count), the bat
        counterpart of daily_top_species — without rarity, which is a bird
        measure."""
        result = []
        for sp, count in today_bats.items():
            sp_code = self._sp_codes.get(sp, "")
            result.append({
                "species": sp,
                "scientific_name": self._sci_names.get(sp, ""),
                "sp_code": sp_code,
                "image_url": self._images.url_for(sp_code),
                "last_seen": self._last_seen.get(sp),
                "count": count,
                "classification": BAT,
            })
        result.sort(key=lambda x: x["count"], reverse=True)
        return result

    @property
    def known_species(self) -> list[str]:
        """Species this box has been seen to detect (for the watch-list picker
        in the options flow), sorted alphabetically. Bats only with bat
        support on."""
        return sorted(
            sp for sp in self._seen_species if self._bat_support or not self._is_bat(sp)
        )

    def _links_for(self, species: str, sp_code: str, scientific_name: str) -> dict[str, Any]:
        """Reference-link URLs for a record, surfaced by the integration so the
        cards just render them (no URL construction in the card). Haikubox has
        no upstream URLs, so all are templated: eBird and Macaulay Library from
        the species code, All About Birds from the common name (all share eBird's
        taxonomy), and Wikipedia from the scientific name (binomials resolve
        reliably via Wikipedia redirects). Bats get only Wikipedia: eBird, All
        About Birds and Macaulay Library are bird references."""
        bat = is_bat_code(sp_code) or self._is_bat(species)
        return {
            "ebird_url": None if bat else _ebird_url(sp_code),
            "wikipedia_url": _wikipedia_url(scientific_name),
            "allaboutbirds_url": None if bat else _allaboutbirds_url(species),
            "macaulay_url": None if bat else _ml_url(sp_code),
        }

    def _with_links(self, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Stamp eBird / Wikipedia / All About Birds URLs and the cached
        `audio_url` onto each record. Audio resolves to a stable /local path if
        the clip is cached (per-event records carry their own transient `wav`;
        per-species records use that species' most-recent clip); the raw signed
        URL is stripped so it never reaches HA state."""
        for r in records:
            r.update(
                self._links_for(
                    r.get("species", ""), r.get("sp_code", ""), r.get("scientific_name", "")
                )
            )
            wav = r.pop("wav", None) or self._latest_wav_by_species.get(r.get("sp_code", ""))
            # No audio for bats yet: their ultrasonic clips need processing to
            # be audible, which is planned separately.
            r["audio_url"] = (
                self._audio.url_for(wav)
                if (self._audio_enabled and not is_bat_code(r.get("sp_code")))
                else None
            )
        return records

    def _fire_event(
        self, trigger_type: str, record: dict[str, Any], **extra: Any
    ) -> None:
        """Assemble and fire one haikubox_event for a species record.

        Beyond the core fields the payload carries the per-record `count`, the
        reference-link URLs (templated — so automations can deep-link), and a
        local `audio_url` for the species' cached call clip when audio is enabled
        and a clip is cached (else None). Callers may add per-trigger `extra`
        (e.g. `days_absent` for unusual_visitor, `lifetime_species_count` for
        new_species).
        """
        device = async_get_entry_device(
            self.hass, (DOMAIN, self.serial), self.config_entry.entry_id
        )
        if device is None:
            return  # device not in the registry yet (only on first-ever setup)
        sp_code = record.get("sp_code", "")
        cls = record.get("classification") or classification(sp_code)
        # Resolve the species' most-recent cached clip to a stable /local URL
        # (None when audio is off or the clip isn't cached; never for bats).
        # Pure in-memory lookup.
        wav = (
            self._latest_wav_by_species.get(sp_code)
            if self._audio_enabled and cls != BAT
            else None
        )
        self.hass.bus.async_fire(
            EVENT_HAIKUBOX,
            {
                "device_id": device.id,
                "serial": self.serial,
                "device_name": self.device_name,
                "type": trigger_type,
                "classification": cls,
                "species": record.get("species"),
                "scientific_name": record.get("scientific_name"),
                "sp_code": sp_code,
                "image_url": record.get("image_url"),
                "audio_url": self._audio.url_for(wav),
                "last_seen": record.get("last_seen"),
                "count": record.get("count"),
                "rarity_score": record.get("rarity_score"),
                "yearly_rank": record.get("yearly_rank"),
                **self._links_for(
                    record.get("species", ""), sp_code, record.get("scientific_name", "")
                ),
                **extra,
            },
        )

    # ------------------------------------------------------------------
    # Store helpers
    # ------------------------------------------------------------------

    async def _async_setup(self) -> None:
        """Load persisted stores and warm caches once, before the first poll.

        This is DataUpdateCoordinator's setup hook (HA 2024.8+): it runs a
        single time during async_config_entry_first_refresh, so no "loaded yet?"
        guard or flag is needed in _async_update_data. A failure here surfaces
        as ConfigEntryNotReady and is retried by HA.
        """
        seen      = await self._store.async_load()
        sp_codes  = await self._sp_codes_store.async_load()
        sci_names = await self._sci_names_store.async_load()
        last_seen = await self._last_seen_store.async_load()
        daily     = await self._daily_store.async_load()
        events    = await self._events_store.async_load()
        by_class  = await self._by_class_store.async_load()
        seen_today = await self._seen_today_store.async_load()

        self._seen_species   = seen      if isinstance(seen, dict)      else {}
        self._sp_codes       = sp_codes  if isinstance(sp_codes, dict)  else {}
        self._sci_names      = sci_names if isinstance(sci_names, dict) else {}
        self._last_seen      = last_seen if isinstance(last_seen, dict) else {}
        if isinstance(daily, dict):
            # Sanitize on load: a corrupt/hand-edited store should rebuild via
            # backfill, not crash _rebuild_baseline on every poll.
            self._daily_counts = _sanitize_daily_counts(daily.get("days"))
            self._backfill_complete = bool(daily.get("backfill_complete"))
            cursor = daily.get("cursor")
            self._backfill_cursor = cursor if isinstance(cursor, str) else None
            misses = daily.get("misses")
            self._backfill_misses = misses if isinstance(misses, int) and misses >= 0 else 0
        else:
            self._daily_counts = {}
            self._backfill_complete = False
            self._backfill_cursor = None
            self._backfill_misses = 0

        # Rehydrate the rolling event buffer so last_detection shows its last
        # value immediately after a restart (and survives an outage) instead of
        # "unknown" until the next live detection. Keep only well-formed records,
        # newest-first, capped — a corrupt/hand-edited store can't crash us.
        if isinstance(events, list):
            self._event_buffer = [e for e in events if isinstance(e, dict) and e.get("last_seen")]
            self._event_buffer.sort(key=lambda e: _moment(e.get("last_seen")), reverse=True)
            del self._event_buffer[LAST_DETECTION_EVENT_LIMIT:]

        if isinstance(by_class, dict):
            for cls in (BIRD, BAT):
                rec = by_class.get(cls)
                if isinstance(rec, dict) and rec.get("last_seen"):
                    self._last_by_class[cls] = rec

        # first_of_day's species already announced today; a malformed file is
        # ignored (the next evaluation starts a new set, quietly).
        if (
            isinstance(seen_today, dict)
            and isinstance(seen_today.get("date"), str)
            and isinstance(seen_today.get("species"), list)
        ):
            self._seen_today_date = seen_today["date"]
            self._seen_today = {sp for sp in seen_today["species"] if isinstance(sp, str)}

        # Telling bats from birds in the stored history needs the bundled bat
        # list, so load it (off the event loop) before the bird-only view and
        # the baseline are built from that history.
        await async_load_bat_names(self.hass)
        if CONF_BAT_SUPPORT not in self.config_entry.data:
            self._decide_bat_support()

        # Rebuild the rarity baseline from the persisted daily counts so
        # rarity is available immediately on restart, before the first poll's
        # daily-count fetch. No-op-safe when the store is empty. Anchor to the
        # box's tz (resolved + cached here so the first poll reuses it — no
        # extra request); the window is 365 days, so the boundary day is moot.
        self._rebuild_baseline(dt_util.now(await self._api.async_box_tz()).date())

        # One-time cleanup of the legacy stores that earlier versions wrote.
        # The trailing-window baseline supersedes yearly/seven_day, and the
        # rolling event buffer + live notable replace the sticky store (#62);
        # all are orphaned now. async_remove no-ops if a file is already gone.
        # Runs once per session (this whole method is the one-time setup hook).
        for legacy in _LEGACY_STORE_SUFFIXES:
            await Store(
                self.hass, _STORE_VERSION, f"{DOMAIN}.{self.serial}.{legacy}"
            ).async_remove()

        await self._images.async_init()
        if self._audio_enabled:
            await self._audio.async_init()
            # Older versions cached normalized FLAC, ~6x the size of AAC.
            # Cancelled with the entry on unload.
            self.config_entry.async_create_background_task(
                self.hass,
                self._async_convert_audio(),
                f"{DOMAIN} {self.serial} audio conversion",
            )

        # Preload the bundled eBird-code fallback map off the event loop, so
        # the synchronous _sp_code_for() lookups during a poll never touch disk.
        await _async_load_ebird_species(self.hass)

    async def _async_convert_audio(self) -> None:
        """Convert older FLAC clips, then refresh so audio_urls name the .m4a
        files (the .flac ones are gone)."""
        if await self._audio.async_convert_legacy():
            await self.async_request_refresh()

    async def _ensure_daily_counts(self, today: date) -> tuple[bool, bool]:
        """Keep _daily_counts current and gap-free, then extend history.

        Returns (changed, ok): whether `_daily_counts` changed this poll (so
        callers can skip work — e.g. the first-seen reconciliation — when
        nothing new arrived), and whether every request this poll succeeded
        (so an empty baseline can be told apart from a failed download).

        Two phases per poll share one throttled budget:

          1. **Fill gaps** in `[oldest known … yesterday]`, newest-first. This
             covers newly-completed days *and* repairs holes left by HA /
             internet downtime. A 404 or empty result *in range* is stored as
             `{}` ("checked, no data") so it isn't re-fetched and contributes 0.
          2. **Extend older** than the oldest known day (deep backfill) via a
             persisted cursor, stopping at the pre-install floor. Only 404s
             *here* count toward the floor (`_backfill_misses`, persisted across
             polls); a day with data records and resets the count.

        Because the cursor advances regardless of result, a 404-gap larger than
        one poll's budget never stalls the walk; because gaps inside the known
        range are handled in phase 1, they can't be mistaken for the floor.

        Budget is two-tier (fast while the rarity window isn't covered, then
        gentle for the deep tail). A `try/finally` persists partial progress so
        a mid-chunk failure or restart never wastes work; the backfill resumes
        from the stored watermark.
        """
        yesterday = today - timedelta(days=1)
        rarity_days = self.config_entry.options.get(
            CONF_RARITY_WINDOW_DAYS, RARITY_WINDOW_DAYS
        )
        window_floor = (today - timedelta(days=rarity_days)).isoformat()
        window_covered = self._backfill_complete or (
            bool(self._daily_counts) and min(self._daily_counts) <= window_floor
        )
        budget = HISTORY_BACKFILL_CHUNK if window_covered else RARITY_BACKFILL_CHUNK
        changed = False
        ok = True
        try:
            # Phase 1 — fill gaps in [oldest known .. yesterday], newest-first.
            range_start = (
                date.fromisoformat(min(self._daily_counts))
                if self._daily_counts
                else yesterday
            )
            d = yesterday
            while budget > 0 and d >= range_start:
                ds = d.isoformat()
                if ds not in self._daily_counts:
                    res = await self._api.fetch_daily_count(ds)
                    budget -= 1
                    self._daily_counts[ds] = res if res is not None else {}
                    changed = True
                    await asyncio.sleep(BACKFILL_REQUEST_DELAY)
                d -= timedelta(days=1)

            # Phase 2 — extend older than the oldest known day, via the cursor.
            if not self._backfill_complete and budget > 0:
                if self._backfill_cursor is not None:
                    cur = date.fromisoformat(self._backfill_cursor) - timedelta(days=1)
                elif self._daily_counts:
                    cur = date.fromisoformat(min(self._daily_counts)) - timedelta(days=1)
                else:
                    cur = yesterday  # nothing known yet (phase 1 found no data)
                while budget > 0 and self._backfill_misses < BACKFILL_STOP_AFTER_404:
                    res = await self._api.fetch_daily_count(cur.isoformat())
                    budget -= 1
                    if res is None:                       # 404 → no detections: pre-install or offline
                        self._backfill_misses += 1
                    else:                                  # {} or data → the day exists
                        self._daily_counts[cur.isoformat()] = res
                        self._backfill_misses = 0
                    self._backfill_cursor = cur.isoformat()
                    changed = True
                    await asyncio.sleep(BACKFILL_REQUEST_DELAY)
                    cur -= timedelta(days=1)
                if self._backfill_misses >= BACKFILL_STOP_AFTER_404:
                    self._backfill_complete = True
        except HaikuboxApiError as err:
            # An unexpected status (e.g. a 429 rate limit, a 5xx), a timeout or
            # a connection error. Pause the backfill for this poll and keep
            # whatever we fetched; the next poll (~10 min later) resumes — a
            # natural backoff. The floor count is untouched, so a transient
            # failure can't end the backfill early. The baseline is then
            # rebuilt from the saved history.
            self._fetch_log.failed("daily counts for the history backfill", err)
            ok = False
        else:
            self._fetch_log.succeeded("daily counts for the history backfill")
        finally:
            if changed:
                # The store serializes on a worker thread while the loop runs
                # on, so hand it a snapshot. A shallow copy is enough: days are
                # only ever replaced, never edited in place.
                await self._daily_store.async_save(
                    {
                        "days": dict(self._daily_counts),
                        "backfill_complete": self._backfill_complete,
                        "cursor": self._backfill_cursor,
                        "misses": self._backfill_misses,
                    }
                )
        return changed, ok

    def _reconcile_first_seen(
        self, today: date, box_tz: tzinfo | None, live: set[str]
    ) -> bool:
        """Reconcile the lifetime first-seen log against the TRUE per-day history.

        On its own `_seen_species` only records when the *integration* first
        observed a species, so a recent (re)install makes everything look new
        (e.g. new-in-30-days == lifetime). `_daily_counts` holds the box's real
        backfilled history, so a species' first_seen should be the earliest day
        it actually appears there. Walking oldest-first, set or lower each
        species' first_seen accordingly. Also stops the live new_species event
        from firing for species already present in that history. Returns whether
        anything changed (so the caller can persist `_seen_species`).

        One exception: a species whose first day in the history is yesterday
        and that is in this poll's recent window (`live`) is left to the live
        check. It was first heard after the last poll before midnight (or
        while polls were failing), and yesterday's counts arrived in this same
        poll; logging it here would mean new_species never fires for it.
        """
        days = self._daily_counts if self._bat_support else self._bird_days
        yesterday = (today - timedelta(days=1)).isoformat()
        changed = False
        # Each logged species' first day, box-local (see _local_day), worked
        # out once rather than per history row.
        first_day: dict[str, str] = {}
        for day in sorted(days):
            for sp in days[day]:
                prev = self._seen_species.get(sp)
                if prev is None and day == yesterday and sp in live:
                    continue
                if prev is not None:
                    if sp not in first_day:
                        first_day[sp] = _local_day(prev, box_tz) or prev[:10]
                    if day >= first_day[sp]:
                        continue
                self._seen_species[sp] = day
                first_day[sp] = day
                changed = True
        return changed

    def _decide_bat_support(self) -> None:
        """One-time choice for an entry set up before bat support existed.

        Such a box has been counting any bats it hears as birds, so turn bat
        support on if its history or first-seen log holds a bat, and save the
        answer either way so this never runs again (or overrides a later
        choice made in reconfigure). Runs during the first refresh, before the
        platforms set up and before the update listener is attached, so the
        bat sensors appear on this same start without a reload.
        """
        found = any(self._is_bat(sp) for sp in self._seen_species) or any(
            self._is_bat(sp) for counts in self._daily_counts.values() for sp in counts
        )
        self._bat_support = found
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data={**self.config_entry.data, CONF_BAT_SUPPORT: found},
        )
        if found:
            _LOGGER.info(
                "%s has been hearing bats, so bat support is now on; turn it off "
                "with Reconfigure if you don't want it",
                self.device_name,
            )

    def _is_bat(self, species: str) -> bool:
        """Whether a common name is a bat (see bats.is_bat_name)."""
        return is_bat_name(species, self._sp_codes)

    @property
    def _bird_days(self) -> dict[str, dict[str, int]]:
        """The per-day history without bat rows — what every bird figure
        reads. The stored history keeps the bats, so turning bat support on
        later needs no re-download.

        Filtering a four-year history takes 20-30 ms on a desktop machine
        (more on a Raspberry Pi), and a poll reads this several times, so the
        result is cached. It's rebuilt when the
        history gains a day or the species-code map gains an entry (a newly
        learned bat code can turn a name into a bat). Days are only ever
        added, never edited in place, so the two lengths are enough to tell.
        Callers must not modify the returned dict."""
        cache = self._bird_days_cache
        if (
            cache is not None
            and cache.history is self._daily_counts
            and cache.history_len == len(self._daily_counts)
            and cache.codes is self._sp_codes
            and cache.codes_len == len(self._sp_codes)
        ):
            return cache.days
        days = {
            day: {sp: c for sp, c in counts.items() if not self._is_bat(sp)}
            for day, counts in self._daily_counts.items()
        }
        self._bird_days_cache = _BirdDaysCache(
            self._daily_counts,
            len(self._daily_counts),
            self._sp_codes,
            len(self._sp_codes),
            days,
        )
        return days

    def _rebuild_baseline(self, today: date) -> None:
        """Aggregate the trailing RARITY_WINDOW_DAYS of daily counts into the
        rarity baseline (species → rank). Replaces the calendar-year fetch;
        cheap enough to run every poll."""
        rarity_days = self.config_entry.options.get(
            CONF_RARITY_WINDOW_DAYS, RARITY_WINDOW_DAYS
        )
        cutoff = (today - timedelta(days=rarity_days)).isoformat()
        totals: dict[str, int] = {}
        for date_str, counts in self._bird_days.items():
            if date_str >= cutoff:  # ISO dates compare lexicographically
                for sp, c in counts.items():
                    totals[sp] = totals.get(sp, 0) + int(c)
        self._baseline_ranks, self._baseline_species_count, self._baseline_items = (
            _ranks_from_counts(totals)
        )

    def _merge_event_buffer(self, poll_events: list[dict[str, Any]]) -> bool:
        """Merge this poll's events into the rolling last-N buffer that backs
        last_detection. De-duped by (sp_code, last_seen), newest-first, capped at
        LAST_DETECTION_EVENT_LIMIT. The transient `wav` is stripped before
        storing (it's a ~1h presigned URL — useless once persisted; audio is
        re-resolved live). Returns whether the buffer changed (→ persist)."""
        existing = {(e.get("sp_code"), e.get("last_seen")) for e in self._event_buffer}
        added = False
        for ev in poll_events:
            key = (ev.get("sp_code"), ev.get("last_seen"))
            if ev.get("last_seen") and key not in existing:
                self._event_buffer.append({k: v for k, v in ev.items() if k != "wav"})
                existing.add(key)
                added = True
        if added:
            self._event_buffer.sort(key=lambda e: _moment(e.get("last_seen")), reverse=True)
            del self._event_buffer[LAST_DETECTION_EVENT_LIMIT:]
        return added

    def _buffer_view(self) -> list[dict[str, Any]]:
        """Display copies of the event buffer for last_detection: fresh /local
        image_url (a species' photo may have been cached after the event was
        buffered) and current rarity scores, without mutating the stored buffer.
        _with_links (applied by the caller) then stamps reference links + a live
        audio_url (None for aged events whose clip is gone). With bat support
        off, bats buffered while it was on are left out (the stored buffer
        keeps them, for turning it back on)."""
        view = []
        for stored in self._event_buffer:
            e = dict(stored)
            # Events buffered before bat support existed carry no classification.
            e.setdefault("classification", classification(e.get("sp_code")))
            if e["classification"] == BAT and not self._bat_support:
                continue
            view.append(e)
        for e in view:
            img = self._images.url_for(e.get("sp_code"))
            if img:
                e["image_url"] = img
        _apply_rarity_scores(view, self._baseline_ranks, self._baseline_species_count)
        return view

    def _compute_window_metrics(
        self, today: date, box_tz: tzinfo | None
    ) -> dict[str, Any]:
        """Activity-vs-typical and new-species-momentum figures, derived purely
        from the stored per-day counts and the first-seen log (no API calls).

        Activity compares the most recent *completed* day (not today's partial)
        to the mean of completed days over the trailing ACTIVITY_BASELINE_DAYS,
        excluding zero/offline days — a stable full-day-vs-full-day ratio.
        Momentum counts species first heard in the last NEW_SPECIES_WINDOW_DAYS
        and the gap since the most recent lifetime-first, both on box-local
        dates (see _local_day), like `today`.
        """
        today_str = today.isoformat()
        baseline_cutoff = (today - timedelta(days=ACTIVITY_BASELINE_DAYS)).isoformat()
        completed = {
            d: sum(c.values()) for d, c in self._bird_days.items() if d < today_str
        }
        window_totals = [t for d, t in completed.items() if d >= baseline_cutoff and t > 0]
        typical_daily = (
            round(sum(window_totals) / len(window_totals), 1) if window_totals else None
        )
        latest_day = max(completed) if completed else None
        latest_day_total = completed[latest_day] if latest_day else None

        new_days = self.config_entry.options.get(
            CONF_NEW_SPECIES_WINDOW_DAYS, NEW_SPECIES_WINDOW_DAYS
        )
        new_cutoff = (today - timedelta(days=new_days)).isoformat()
        first_seen_dates = [
            day
            for sp, fs in self._seen_species.items()
            if fs and not self._is_bat(sp) and (day := _local_day(fs, box_tz))
        ]
        new_species_window = sum(1 for fs in first_seen_dates if fs >= new_cutoff)
        days_since_new: int | None = None
        if first_seen_dates:
            try:
                days_since_new = (today - date.fromisoformat(max(first_seen_dates))).days
            except ValueError:
                days_since_new = None

        return {
            "typical_daily": typical_daily,
            "latest_day_total": latest_day_total,
            "latest_day_date": latest_day,
            "new_species_window": new_species_window,
            "days_since_new": days_since_new,
        }

    def _build_rarest(
        self, today_counts: dict[str, int], today: date
    ) -> list[dict[str, Any]]:
        """Species heard in the last 7 days, scored by the trailing-window
        rarity baseline, rarest first. The 7 days are the completed days in
        the store plus today, whose bird counts the caller passes (today isn't
        a completed day yet)."""
        cutoff = (today - timedelta(days=6)).isoformat()  # 7 days incl. today
        counts7: dict[str, int] = {}
        for date_str, counts in self._bird_days.items():
            if date_str >= cutoff:
                for sp, c in counts.items():
                    counts7[sp] = counts7.get(sp, 0) + int(c)
        for sp, c in today_counts.items():
            counts7[sp] = counts7.get(sp, 0) + int(c)

        denom = max(self._baseline_species_count, 1)
        out: list[dict[str, Any]] = []
        for sp, c in counts7.items():
            sp_code = self._sp_code_for(sp)
            rank = self._baseline_ranks.get(sp, self._baseline_species_count)
            out.append({
                "species": sp,
                "scientific_name": self._sci_name_for(sp),
                "sp_code": sp_code,
                "image_url": self._images.url_for(sp_code),
                "last_seen": self._last_seen.get(sp),
                "count": c,
                "rarity_score": round(rank / denom, 4),
                "yearly_rank": rank,
            })
        out.sort(key=lambda x: x["rarity_score"], reverse=True)
        return out

    # ------------------------------------------------------------------
    # Dataset builders (store-only, no API calls)
    # ------------------------------------------------------------------

    def _sp_code_for(self, species: str) -> str:
        """Resolve a species' sp_code: prefer what we learned from /detections,
        else fall back to the bundled eBird map. The fallback lets species seen
        only via /daily-count (e.g. rare birds the /detections sample misses)
        still get an image. Empty string when truly unknown."""
        return self._sp_codes.get(species) or (_EBIRD_SPECIES or {}).get(species, {}).get("code", "")

    def _sci_name_for(self, species: str) -> str:
        """Resolve a species' scientific name: prefer what we learned from
        /detections, else fall back to the bundled eBird map (so daily-count-only
        species still show a scientific name). Empty string when unknown."""
        return self._sci_names.get(species) or (_EBIRD_SPECIES or {}).get(species, {}).get("sci", "")

    def _build_baseline_top(self) -> list[dict[str, Any]]:
        """Trailing-window baseline species list enriched with sp_code,
        scientific_name, last_seen, and image. (Surfaced as the
        `yearly_top_species` sensor — the name kept for compatibility.)"""
        result = []
        for item in self._baseline_items:
            sp = item["species"]
            sp_code = self._sp_code_for(sp)
            result.append({
                **item,
                "sp_code": sp_code,
                "scientific_name": self._sci_name_for(sp),
                "last_seen": self._last_seen.get(sp),
                "image_url": self._images.url_for(sp_code),
            })
        return result

    def _build_today_top(self, today_species: dict[str, int]) -> list[dict[str, Any]]:
        """Today's species ranked by TRUE detection count (from /daily-count),
        enriched with sp_code, scientific_name, last_seen, image, and the
        trailing-window rarity score.

        Replaces the old /detections-derived list, whose per-species counts were
        clamped at the ≤5-per-species sample cap — so its "top species" ranking
        was meaningless ties at 5 (issue #44). This uses the true calendar-day
        counts instead.
        """
        denom = max(self._baseline_species_count, 1)
        result: list[dict[str, Any]] = []
        for sp, count in today_species.items():
            sp_code = self._sp_code_for(sp)
            rank = self._baseline_ranks.get(sp, self._baseline_species_count)
            result.append({
                "species": sp,
                "scientific_name": self._sci_name_for(sp),
                "sp_code": sp_code,
                "image_url": self._images.url_for(sp_code),
                "last_seen": self._last_seen.get(sp),
                "count": count,
                "rarity_score": round(rank / denom, 4),
                "yearly_rank": rank,
            })
        result.sort(key=lambda x: x["count"], reverse=True)
        return result

    def _build_new_species_history(self) -> list[dict[str, Any]]:
        """The N most recently first-seen species, sorted by first_seen desc.

        Derived from the persisted seen_species log, so the list is sticky
        across polls and HA restarts. Powers the new_species sensor's
        `detections` attribute — a "new arrivals" feed rather than a
        this-poll-only delta. The single sticky `new_detection` record is
        just the head of this list.
        """
        if not self._seen_species:
            return []
        # A bird list: bats' first sightings fire new_species but aren't
        # listed here.
        sorted_items = sorted(
            ((sp, fs) for sp, fs in self._seen_species.items() if not self._is_bat(sp)),
            key=lambda kv: _moment(kv[1]),
            reverse=True,
        )[:NEW_SPECIES_HISTORY_LIMIT]
        denom = max(self._baseline_species_count, 1)
        result: list[dict[str, Any]] = []
        for species, first_seen in sorted_items:
            sp_code = self._sp_code_for(species)
            rank = self._baseline_ranks.get(species, self._baseline_species_count)  # cap at 1.0; see _apply_rarity_scores
            result.append({
                "species": species,
                "scientific_name": self._sci_name_for(species),
                "sp_code": sp_code,
                "image_url": self._images.url_for(sp_code),
                "last_seen": self._last_seen.get(species),
                "first_seen": first_seen,
                "rarity_score": round(rank / denom, 4),
                "yearly_rank": rank,
            })
        return result

    def _build_watched(self) -> list[dict[str, Any]]:
        """Watch-list species this box has detected, most-recently-heard first —
        powers the "Birds of interest" list card. Watched species the box has
        never recorded aren't listed (nothing to render); they're still covered
        by the watched_species device trigger when they arrive. Bats only with
        bat support on."""
        watched = self._watched_species()
        if not watched:
            return []
        denom = max(self._baseline_species_count, 1)
        result: list[dict[str, Any]] = []
        for species in self._seen_species:
            if species.casefold() not in watched:
                continue
            if not self._bat_support and self._is_bat(species):
                continue
            sp_code = self._sp_code_for(species)
            rank = self._baseline_ranks.get(species, self._baseline_species_count)
            result.append({
                "species": species,
                "scientific_name": self._sci_name_for(species),
                "sp_code": sp_code,
                "image_url": self._images.url_for(sp_code),
                "last_seen": self._last_seen.get(species),
                "first_seen": self._seen_species.get(species),
                "rarity_score": round(rank / denom, 4),
                "yearly_rank": rank,
            })
        result.sort(key=lambda x: _moment(x.get("last_seen")), reverse=True)
        return result

    # ------------------------------------------------------------------
    # Public properties (used by diagnostics)
    # ------------------------------------------------------------------

    @property
    def baseline_species_count(self) -> int:
        return self._baseline_species_count

    @property
    def box_timezone(self) -> tzinfo | None:
        """The box's resolved timezone, or None until the first poll resolves
        it (callers fall back to HA's tz via dt_util)."""
        return self._api.box_tz

    @property
    def lifetime_species_count(self) -> int:
        """Bird species ever recorded (the first-seen log also holds bats)."""
        return sum(1 for sp in self._seen_species if not self._is_bat(sp))

    async def _import_history_statistics(self) -> None:
        """Backfill long-term statistics from the per-day store (the heavy
        lifting lives in statistics.py; this binds it to the coordinator)."""
        await async_import_history_statistics(
            self.hass,
            self.serial,
            self.device_name,
            self._bird_days,
            await self._api.async_box_tz(),
        )

    # ------------------------------------------------------------------
    # HTTP helpers
    # ------------------------------------------------------------------

    def _compute_retry_after(self, err: HaikuboxApiError) -> float | None:
        """The API's Retry-After for a failed request, when it's worth honoring.

        Only a delay longer than the poll interval counts: Home Assistant uses
        retry_after as the next interval, so a shorter one would poll sooner.
        """
        seconds = err.retry_after
        interval = self.update_interval
        if seconds is None or (interval and seconds <= interval.total_seconds()):
            return None
        return seconds


