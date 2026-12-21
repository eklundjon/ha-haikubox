"""End-to-end test of _async_update_data with canned, deterministic inputs.

A pytest port of scripts/coordinator_smoke.py: drive a full poll with a fixed
/detections payload and per-day history, and assert the headline outputs. Uses
pure-rarity notability (weight 100) so the result doesn't depend on "now".
"""

from __future__ import annotations

import inspect
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.const import MAJOR_VERSION, MINOR_VERSION
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.haikubox.api import HaikuboxApiClient, HaikuboxApiError
from custom_components.haikubox.const import (
    CONF_NOTABLE_RARITY_WEIGHT,
    CONF_WATCHED_SPECIES,
    EVENT_HAIKUBOX,
    TRIGGER_NEW_SPECIES,
    TRIGGER_WATCHED_SPECIES,
)
from custom_components.haikubox.coordinator import HaikuboxCoordinator
from custom_components.haikubox.sensor import (
    HaikuboxBatsTodaySensor,
    HaikuboxDailyTopSpeciesSensor,
    HaikuboxSpeciesDiversitySensor,
)

from .coordinator_helpers import add_entry, make_coordinator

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
        {"cn": "American Robin", "sn": "Turdus migratorius", "spCode": "amerob", "dt": _iso(40)},
        {"cn": "American Robin", "sn": "Turdus migratorius", "spCode": "amerob", "dt": _iso(200)},
        {"cn": "Northern Cardinal", "sn": "Cardinalis cardinalis", "spCode": "norcar", "dt": _iso(50)},
        {"cn": "Barred Owl", "sn": "Strix varia", "spCode": "brdowl", "dt": _iso(600)},
        {"cn": "soundscape", "sn": "", "spCode": "soundscape", "dt": _iso(5)},
    ]
}

_TODAY_COUNTS = {"American Robin": 120, "Northern Cardinal": 44, "Barred Owl": 2}


def _seed_history(c) -> None:
    """8 completed days fully covering the window, so no backfill fetch fires."""
    c._daily_counts = {}
    for n in range(1, 9):
        day = (_TODAY - timedelta(days=n)).isoformat()
        c._daily_counts[day] = {
            "American Robin": 80 + n,
            "Northern Cardinal": 30,
            "Barred Owl": 1 if n % 4 == 0 else 0,
        }
    c._backfill_complete = True
    c._backfill_cursor = (_TODAY - timedelta(days=9)).isoformat()
    c._backfill_misses = 14


async def _run_poll(hass) -> dict:
    c = make_coordinator(hass, options={CONF_NOTABLE_RARITY_WEIGHT: 100})
    _seed_history(c)

    async def fake_detections(hours):
        return _DETECTIONS

    async def fake_daily_count(date_str):
        if date_str == _TODAY.isoformat():
            return dict(_TODAY_COUNTS)
        return c._daily_counts.get(date_str, {})


    c._api.fetch_detections = fake_detections
    c._api.fetch_daily_count = fake_daily_count
    return await c._async_update_data(), c


async def test_update_data_headline_outputs(hass: HomeAssistant) -> None:
    data, coordinator = await _run_poll(hass)

    # A rich result dict, not a stub.
    assert isinstance(data, dict)
    assert len(data) > 15

    # Today's true volume is the sum of the per-species /daily-count.
    assert data["today_total"] == sum(_TODAY_COUNTS.values())  # 166

    # Most-recent event (15 min ago) is the last_detection.
    assert data["last_detection"]["species"] == "American Robin"

    # The 1-hour recent window: Robin (15/40 min) and Cardinal (50 min); the
    # Owl (600 min) and the older Robin (200 min) are outside it.
    assert {r["species"] for r in data["recent_detections"]} == {
        "American Robin",
        "Northern Cardinal",
    }

    # Rarest by the trailing baseline is the Barred Owl (lowest totals).
    assert data["rarest_species"][0]["species"] == "Barred Owl"

    # The fresh-install bootstrap seeded the lifetime log from the 24h window.
    assert coordinator._seen_species


@pytest.mark.parametrize("today_ok", [True, False], ids=["counts", "fetch-failed"])
async def test_rarest_counts_use_todays_true_counts(
    hass: HomeAssistant, today_ok: bool
) -> None:
    """rarest_species' 7-day counts add today's /daily-count to the completed
    days. The /detections sample (at most 5 a species, reaching into
    yesterday) stands in only when today's counts couldn't be fetched."""
    c = make_coordinator(hass, options={CONF_NOTABLE_RARITY_WEIGHT: 100})
    _seed_history(c)

    async def fake_detections(hours):
        return _DETECTIONS

    async def fake_daily_count(date_str):
        if date_str == _TODAY.isoformat():
            if not today_ok:
                raise HaikuboxApiError("blip")
            return dict(_TODAY_COUNTS)
        return c._daily_counts.get(date_str, {})


    c._api.fetch_detections = fake_detections
    c._api.fetch_daily_count = fake_daily_count
    data = await c._async_update_data()

    counts = {r["species"]: r["count"] for r in data["rarest_species"]}
    # Completed days 1-6: Robin 81..86 = 501, Cardinal 6 x 30 = 180, Owl 1 (day 4).
    if today_ok:
        assert counts == {"American Robin": 621, "Northern Cardinal": 224, "Barred Owl": 3}
    else:  # plus the sample: 3 Robins, 1 Cardinal, 1 Owl
        assert counts == {"American Robin": 504, "Northern Cardinal": 181, "Barred Owl": 2}


async def test_update_data_filters_soundscape(hass: HomeAssistant) -> None:
    data, _ = await _run_poll(hass)
    for key in ("recent_detections", "daily_top_species", "notable_detections"):
        species = {r["species"] for r in (data.get(key) or [])}
        assert "soundscape" not in species


async def _poll_with_detections_error(hass, err: Exception):
    c = make_coordinator(hass, options={CONF_NOTABLE_RARITY_WEIGHT: 100})
    c.update_interval = timedelta(minutes=10)
    _seed_history(c)

    async def failing_detections(hours):
        raise err

    async def fake_daily_count(date_str):
        return dict(_TODAY_COUNTS) if date_str == _TODAY.isoformat() else {}


    c._api.fetch_detections = failing_detections
    c._api.fetch_daily_count = fake_daily_count
    with pytest.raises(UpdateFailed) as excinfo:
        await c._async_update_data()
    return excinfo.value


@pytest.mark.usefixtures("exception_translations")
async def test_detections_error_message_is_translated(hass: HomeAssistant) -> None:
    err = await _poll_with_detections_error(hass, HaikuboxApiError("boom"))
    assert err.translation_key == "cannot_connect"
    assert str(err) == "Error communicating with Haikubox API: boom"


@pytest.mark.usefixtures("exception_translations")
async def test_no_baseline_fails_the_poll(hass: HomeAssistant) -> None:
    """A fresh install whose history download failed has no baseline: fail, don't guess."""
    c = make_coordinator(hass)

    async def failing_daily_count(date_str):
        raise HaikuboxApiError("down")


    c._api.fetch_daily_count = failing_daily_count
    with pytest.raises(UpdateFailed) as excinfo:
        await c._async_update_data()
    assert excinfo.value.translation_key == "no_baseline"
    assert str(excinfo.value).startswith("Rarity baseline not yet available: ")


def _rate_limited(retry_after: float) -> HaikuboxApiError:
    return HaikuboxApiError(
        "HTTP 429: Too Many Requests", status=429, retry_after=retry_after
    )


async def test_rate_limit_delays_next_refresh(hass: HomeAssistant) -> None:
    """A 429 asking for longer than the poll interval sets retry_after (2025.12+).

    Gated on the version, not on the coordinator's own feature check, so a
    broken check fails here instead of taking the other branch.
    """
    err = await _poll_with_detections_error(hass, _rate_limited(1800.0))
    if (MAJOR_VERSION, MINOR_VERSION) >= (2025, 12):
        assert err.retry_after == 1800
    else:
        assert getattr(err, "retry_after", None) is None


async def test_short_retry_after_is_ignored(hass: HomeAssistant) -> None:
    """A Retry-After shorter than the poll interval would poll sooner, so it's dropped."""
    err = await _poll_with_detections_error(hass, _rate_limited(30.0))
    assert getattr(err, "retry_after", None) is None


async def test_transport_error_has_no_retry_after(hass: HomeAssistant) -> None:
    err = await _poll_with_detections_error(hass, HaikuboxApiError("transport error: down"))
    assert getattr(err, "retry_after", None) is None


async def test_base_class_attributes_dont_shadow_methods(hass: HomeAssistant) -> None:
    """No method of ours shares a name with an attribute set in __init__.

    DataUpdateCoordinator.__init__ sets instance attributes, and one with the
    same name as a method hides it: _retry_after (Home Assistant 2025.12+) did
    exactly that (#126), and the symptom showed up far from the cause.
    """
    coordinator = make_coordinator(hass)
    methods = {
        name
        for name, value in vars(HaikuboxCoordinator).items()
        if inspect.isfunction(value)
    }
    assert methods & vars(coordinator).keys() == set()


async def test_daily_count_error_returns_none_instead_of_zero(
    hass: HomeAssistant,
) -> None:
    """A transient /daily-count failure must yield None (unknown), not 0, so
    TOTAL_INCREASING sensors don't false-reset and double-count the day."""
    c = make_coordinator(
        hass, options={CONF_NOTABLE_RARITY_WEIGHT: 100}, _bat_support=True
    )
    _seed_history(c)

    async def fake_detections(hours):
        return _DETECTIONS

    async def failing_today(date_str):
        if date_str == _TODAY.isoformat():
            raise HaikuboxApiError("transport error: transient blip")
        return c._daily_counts.get(date_str, {})


    c._api.fetch_detections = fake_detections
    c._api.fetch_daily_count = failing_today

    data = await c._async_update_data()
    assert data["today_total"] is None
    assert data["bat_today_total"] is None
    # Everything else built from today's counts is unknown too, not empty,
    # so diversity, today's top species and bats today don't dip to 0.
    assert data["today_species"] is None
    assert data["daily_top_species"] is None
    assert data["bats_today"] is None


def test_today_sensors_unknown_when_daily_count_failed() -> None:
    """The sensors built from today's counts report unknown on a failed fetch,
    and keep an empty `detections` list so the cards still render."""
    failed = SimpleNamespace(
        data={"today_species": None, "daily_top_species": None, "bats_today": None}
    )
    diversity = HaikuboxSpeciesDiversitySensor(failed, "SERIAL")
    assert diversity.native_value is None
    assert diversity.extra_state_attributes == {}
    for cls in (HaikuboxDailyTopSpeciesSensor, HaikuboxBatsTodaySensor):
        sensor = cls(failed, "SERIAL")
        assert sensor.native_value is None
        assert sensor.extra_state_attributes == {"detections": []}

    ok = SimpleNamespace(
        data={"today_species": {"American Robin": 3, "Northern Cardinal": 3}}
    )
    diversity = HaikuboxSpeciesDiversitySensor(ok, "SERIAL")
    assert diversity.native_value == 0.69
    assert diversity.extra_state_attributes == {"richness": 2, "evenness": 1.0}


async def test_audio_downloaded_before_events_fire(hass: HomeAssistant) -> None:
    """In headline audio mode, clips for triggered events (new_species /
    watched_species) are cached BEFORE events fire so event.data['audio_url']
    is populated on fresh detections."""
    serial = "TESTSERIAL"
    add_entry(hass, serial=serial, device=True)
    captured: list[dict] = []
    hass.bus.async_listen(EVENT_HAIKUBOX, callback(lambda e: captured.append(e.data)))

    class _FakeAudio:
        def __init__(self) -> None:
            self.cached: dict[str, str] = {}
            self.fetched: list[str] = []

        def url_for(self, wav_url: str | None) -> str | None:
            return self.cached.get(wav_url or "")

        async def async_fetch(self, wav_url: str | None) -> str | None:
            if wav_url:
                self.fetched.append(wav_url)
                name = wav_url.rsplit('/', 1)[-1].partition("#")[0]
                url = f"/haikubox/cache/audio/{serial}/{name}"
                self.cached[wav_url] = url
                return url
            return None

        async def async_prune(self, max_age_days: int, max_bytes: int) -> None:
            return None

    c = make_coordinator(
        hass,
        serial=serial,
        options={
            CONF_NOTABLE_RARITY_WEIGHT: 100,
            CONF_WATCHED_SPECIES: ["Northern Cardinal"],
        },
    )
    _seed_history(c)
    c._seen_species = {"American Robin": "2026-01-01", "Northern Cardinal": "2026-01-01", "Barred Owl": "2026-01-01"}
    c._prev_recent_species = set()
    audio = _FakeAudio()
    c._audio = audio
    c._audio_enabled = True

    robin_wav = "https://example.com/robin.flac"
    cardinal_wav = "https://example.com/cardinal.flac"
    wren_wav = "https://example.com/wren.flac"

    async def fake_detections(hours):
        return {
            "detections": [
                {"cn": "American Robin", "sn": "Turdus migratorius", "spCode": "amerob", "dt": _iso(5), "wav": robin_wav},
                # Partway into a shared 30 s file: the offset rides along as #t=.
                {"cn": "Northern Cardinal", "sn": "Cardinalis cardinalis", "spCode": "norcar", "dt": _iso(10), "wav": cardinal_wav, "offset": 14.0},
                {"cn": "Carolina Wren", "sn": "Thryothorus ludovicianus", "spCode": "carwre", "dt": _iso(12), "wav": wren_wav},
                {"cn": "Barred Owl", "sn": "Strix varia", "spCode": "brdowl", "dt": _iso(300)},
            ]
        }

    async def fake_daily_count(date_str):
        return dict(_TODAY_COUNTS) if date_str == _TODAY.isoformat() else c._daily_counts.get(date_str, {})


    c._api.fetch_detections = fake_detections
    c._api.fetch_daily_count = fake_daily_count

    await c._async_update_data()
    await hass.async_block_till_done()

    by_type = {e["type"]: e for e in captured}
    assert by_type[TRIGGER_NEW_SPECIES]["species"] == "Carolina Wren"
    assert by_type[TRIGGER_NEW_SPECIES]["audio_url"] == f"/haikubox/cache/audio/{serial}/wren.flac"
    assert by_type[TRIGGER_WATCHED_SPECIES]["species"] == "Northern Cardinal"
    assert by_type[TRIGGER_WATCHED_SPECIES]["audio_url"] == f"/haikubox/cache/audio/{serial}/cardinal.flac"
    assert f"{cardinal_wav}#t=14" in audio.fetched
    assert wren_wav in audio.fetched  # offset absent: the plain URL, as before


@pytest.mark.parametrize(("converted", "refreshes"), [(3, 1), (0, 0)])
async def test_audio_conversion_refreshes_when_clips_changed(
    hass: HomeAssistant, converted: int, refreshes: int
) -> None:
    """Converted clips change their URLs (.flac -> .m4a), so refresh at once."""
    c = make_coordinator(hass)
    c._audio = SimpleNamespace(async_convert_legacy=AsyncMock(return_value=converted))
    c.async_request_refresh = AsyncMock()

    await c._async_convert_audio()

    assert c.async_request_refresh.await_count == refreshes


async def test_new_detection_is_head_of_new_detections(hass: HomeAssistant) -> None:
    """new_detection is the first record of new_detections, links included."""
    data, _ = await _run_poll(hass)
    assert data["new_detections"]
    assert data["new_detection"] == data["new_detections"][0]
    assert data["new_detection"]["ebird_url"]


class _JsonResp:
    def __init__(self, payload) -> None:
        self.status = 200
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self) -> None:
        return None

    async def json(self, content_type=None):
        return self._payload


class _RoutedSession:
    def __init__(self, answer) -> None:
        self._answer = answer

    def get(self, url, params=None, timeout=None):
        return self._answer(url, params or {})


@pytest.mark.parametrize("failing_day", [0, 1], ids=["today", "backfill"])
async def test_timeout_in_a_side_fetch_doesnt_fail_the_poll(
    hass: HomeAssistant, failing_day: int
) -> None:
    """A timeout fetching today's counts, or a day of history, costs only that
    step, through the real API client. A bare TimeoutError used to get past
    every ClientError handler and fail the whole poll."""
    c = make_coordinator(hass, options={CONF_NOTABLE_RARITY_WEIGHT: 100})
    _seed_history(c)
    timeout_day = (_TODAY - timedelta(days=failing_day)).isoformat()
    c._daily_counts.pop(timeout_day, None)

    def answer(url, params):
        if url.endswith("/detections"):
            return _JsonResp(_DETECTIONS)
        if params["date"] == timeout_day:
            raise TimeoutError
        assert params["date"] == _TODAY.isoformat()
        return _JsonResp([{"bird": sp, "count": n} for sp, n in _TODAY_COUNTS.items()])

    c._api = HaikuboxApiClient(_RoutedSession(answer), c.serial)
    c._api._box_tz = UTC
    data = await c._async_update_data()

    if failing_day == 0:
        assert data["today_total"] is None
    else:
        assert data["today_total"] == sum(_TODAY_COUNTS.values())
        assert timeout_day not in c._daily_counts  # asked again next poll
    assert data["rarest_species"][0]["species"] == "Barred Owl"


async def test_failing_daily_count_warns_once_and_logs_the_recovery(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Today's counts failing on every poll of an outage warn once, then log at
    debug until a poll gets them again, which is logged once."""
    c = make_coordinator(hass, options={CONF_NOTABLE_RARITY_WEIGHT: 100})
    _seed_history(c)
    failing = True

    def answer(url, params):
        if url.endswith("/detections"):
            return _JsonResp(_DETECTIONS)
        if failing:
            raise TimeoutError
        return _JsonResp([{"bird": sp, "count": n} for sp, n in _TODAY_COUNTS.items()])

    c._api = HaikuboxApiClient(_RoutedSession(answer), c.serial)
    c._api._box_tz = UTC
    caplog.set_level(logging.DEBUG, logger="custom_components.haikubox")

    def _count(level: int, text: str) -> int:
        return sum(r.levelno == level and text in r.getMessage() for r in caplog.records)

    for _ in range(3):
        await c._async_update_data()
    assert _count(logging.WARNING, "Could not fetch today's daily count") == 1
    assert _count(logging.DEBUG, "Still could not fetch today's daily count") == 2

    failing = False
    await c._async_update_data()
    await c._async_update_data()
    assert _count(logging.INFO, "Fetched today's daily count again") == 1
