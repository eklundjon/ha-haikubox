"""Tests for the Haikubox API client and the device-info probe."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from unittest.mock import patch

import aiohttp
import pytest

from custom_components.haikubox import api
from custom_components.haikubox.api import (
    CannotConnect,
    HaikuboxApiClient,
    HaikuboxApiError,
)

SERIAL = "100000003d7c9f2b"
BOX_URL = f"https://api.haikubox.com/haikubox/{SERIAL}"


class _Resp:
    def __init__(self, status=200, payload=None, json_exc=None, headers=None):
        self.status = status
        self._payload = payload
        self._json_exc = json_exc
        self._headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self):
        if self.status >= 400:
            raise aiohttp.ClientResponseError(
                None, (), status=self.status, message="Error", headers=self._headers
            )

    async def json(self, content_type=None):
        if self._json_exc is not None:
            raise self._json_exc
        return self._payload


class _Session:
    """Answers every request with `resp`, or raises `exc`; records the calls."""

    def __init__(self, resp: _Resp | None = None, exc: Exception | None = None):
        self._resp = resp
        self._exc = exc
        self.calls: list[tuple[str, dict | None]] = []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params))
        if self._exc is not None:
            raise self._exc
        return self._resp


def _client(resp: _Resp | None = None, exc: Exception | None = None) -> HaikuboxApiClient:
    return HaikuboxApiClient(_Session(resp, exc), SERIAL)


# ---- fetch_daily_count: the 404 vs empty contract ------------------------- #


async def test_daily_count_404_is_none() -> None:
    # None signals "before the box existed" (the backfill floor).
    assert await _client(_Resp(status=404)).fetch_daily_count("2026-06-01") is None


async def test_daily_count_parses_list() -> None:
    c = _client(_Resp(payload=[{"bird": "Robin", "count": 5}, {"bird": "Owl", "count": "2"}]))
    assert await c.fetch_daily_count("2026-06-01") == {"Robin": 5, "Owl": 2}
    assert c._session.calls == [(f"{BOX_URL}/daily-count", {"date": "2026-06-01"})]


async def test_daily_count_empty_list_is_empty_dict() -> None:
    assert await _client(_Resp(payload=[])).fetch_daily_count("2026-06-01") == {}


async def test_daily_count_non_list_is_empty_dict() -> None:
    c = _client(_Resp(payload={"unexpected": "shape"}))
    assert await c.fetch_daily_count("2026-06-01") == {}


async def test_daily_count_bad_json_raises() -> None:
    """An unparseable body is a failure, asked again next poll, not a day
    stored as empty."""
    with pytest.raises(HaikuboxApiError, match="invalid JSON"):
        await _client(_Resp(json_exc=ValueError("x"))).fetch_daily_count("d")


async def test_daily_count_skips_entries_without_bird() -> None:
    c = _client(_Resp(payload=[{"bird": "Robin", "count": 3}, {"count": 9}, {"bird": ""}]))
    assert await c.fetch_daily_count("2026-06-01") == {"Robin": 3}


async def test_daily_count_raises_on_5xx() -> None:
    with pytest.raises(HaikuboxApiError) as excinfo:
        await _client(_Resp(status=503)).fetch_daily_count("2026-06-01")
    assert excinfo.value.status == 503
    assert excinfo.value.retry_after is None


# ---- fetch_detections ------------------------------------------------------ #


async def test_fetch_detections_returns_payload() -> None:
    payload = {"detections": [{"cn": "Robin", "spCode": "amerob"}]}
    c = _client(_Resp(payload=payload))
    assert await c.fetch_detections(24) == payload
    assert c._session.calls == [(f"{BOX_URL}/detections", {"hours": 24})]


@pytest.mark.parametrize(
    ("client", "match"),
    [
        (lambda: _client(exc=TimeoutError()), "timed out"),
        (lambda: _client(exc=aiohttp.ClientConnectionError("down")), "transport error"),
        (lambda: _client(_Resp(json_exc=ValueError("x"))), "invalid JSON"),
        (lambda: _client(_Resp(payload=None)), "unexpected response"),
        (lambda: _client(_Resp(payload=[1, 2])), "unexpected response"),
    ],
    ids=["timeout", "connection", "bad-json", "empty", "list"],
)
async def test_fetch_detections_failures_raise_api_error(client, match) -> None:
    """Every failure is a HaikuboxApiError, the one error the coordinator
    catches. A timeout used to get past its ClientError handlers."""
    with pytest.raises(HaikuboxApiError, match=match) as excinfo:
        await client().fetch_detections(24)
    assert excinfo.value.status is None


async def test_rate_limit_carries_retry_after() -> None:
    c = _client(_Resp(status=429, headers={"Retry-After": "1800"}))
    with pytest.raises(HaikuboxApiError) as excinfo:
        await c.fetch_detections(24)
    assert excinfo.value.status == 429
    assert excinfo.value.retry_after == 1800.0


# ---- async_box_tz ---------------------------------------------------------- #


async def test_box_tz_cached_without_fetching() -> None:
    c = _client(exc=aiohttp.ClientError("should not be called"))
    c._box_tz = UTC
    assert await c.async_box_tz() is UTC


async def test_box_tz_resolves_from_api() -> None:
    c = _client(_Resp(payload={"tz": "America/Chicago"}))
    tz = await c.async_box_tz()
    assert tz is not None
    assert getattr(tz, "key", str(tz)) == "America/Chicago"
    assert c.box_tz is tz  # cached
    assert c._session.calls == [(BOX_URL, None)]


@pytest.mark.parametrize("exc", [aiohttp.ClientError("boom"), TimeoutError()])
async def test_box_tz_failed_request_retried_next_call(exc) -> None:
    c = _client(exc=exc)
    assert await c.async_box_tz() is None
    assert await c.async_box_tz() is None
    assert len(c._session.calls) == 2


@pytest.mark.parametrize("payload", [{}, {"tz": ""}, {"tz": "Mars/Olympus_Mons"}, None])
async def test_box_tz_without_usable_zone_asked_once_a_day(payload) -> None:
    """A reply without a zone Home Assistant knows isn't asked again until the
    next day, instead of on every poll."""
    c = _client(_Resp(payload=payload))
    assert await c.async_box_tz() is None
    assert await c.async_box_tz() is None
    assert len(c._session.calls) == 1

    tomorrow = datetime.now(UTC) + timedelta(days=1)
    with patch.object(api.dt_util, "now", lambda: tomorrow):
        assert await c.async_box_tz() is None
    assert len(c._session.calls) == 2


# ---- async_get_device_info (config-flow probe) ----------------------------- #


async def test_device_info_ok() -> None:
    session = _Session(_Resp(payload={"haikuboxName": "Bird Shazam"}))
    with patch.object(api, "async_get_clientsession", lambda hass: session):
        assert await api.async_get_device_info(None, SERIAL) == {
            "haikuboxName": "Bird Shazam"
        }
    assert session.calls == [(BOX_URL, None)]


async def test_device_info_rejected_returns_none() -> None:
    with patch.object(
        api, "async_get_clientsession", lambda hass: _Session(_Resp(status=404))
    ):
        assert await api.async_get_device_info(None, SERIAL) is None


@pytest.mark.parametrize(
    "session",
    [
        lambda: _Session(exc=aiohttp.ClientError("boom")),
        lambda: _Session(exc=TimeoutError()),
        lambda: _Session(_Resp(json_exc=ValueError("x"))),
    ],
    ids=["connection", "timeout", "bad-json"],
)
async def test_device_info_request_failure_raises_cannot_connect(session) -> None:
    with patch.object(api, "async_get_clientsession", lambda hass: session()):
        with pytest.raises(CannotConnect):
            await api.async_get_device_info(None, SERIAL)


async def test_device_info_non_object_is_rejected() -> None:
    with patch.object(
        api, "async_get_clientsession", lambda hass: _Session(_Resp(payload=[]))
    ):
        assert await api.async_get_device_info(None, SERIAL) is None


def _response_error(retry_after: str | None) -> aiohttp.ClientResponseError:
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    return aiohttp.ClientResponseError(None, (), status=429, headers=headers)


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("120", 120.0),
        ("0", 0.0),
        (None, None),
        ("", None),
        ("soon", None),
        ("86400", 3600.0),  # capped at an hour
        ("Wed, 21 Oct 2015 07:28:00 GMT", 0.0),  # a date in the past
    ],
)
def test_retry_after_seconds(header, expected) -> None:
    assert api.retry_after_seconds(_response_error(header)) == expected


def test_retry_after_seconds_http_date() -> None:
    when = datetime.now(UTC) + timedelta(seconds=900)
    seconds = api.retry_after_seconds(_response_error(format_datetime(when, usegmt=True)))
    assert 890 <= seconds <= 900
