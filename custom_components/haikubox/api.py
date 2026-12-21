"""HTTP access to the Haikubox API.

All network calls to api.haikubox.com live here: the per-box polling client
(detections, daily counts, the box timezone) and the one-shot device-info probe
used by the config flow.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, tzinfo
from email.utils import parsedate_to_datetime
from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from .const import API_BASE

# Per request. Home Assistant's shared session waits up to 5 minutes, so a
# server that accepted the connection and then stalled held the poll (or the
# setup step) that long. The slowest real request, 24 hours of detections,
# took about 2 s (2026-12-20), so this leaves wide margin.
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=60)

_LOGGER = logging.getLogger(__name__)


# A Retry-After longer than this counts as this, so a bad header can't stall
# updates for hours.
_MAX_RETRY_AFTER = 3600

# _get's answer for a /daily-count 404 (no detections that day), told apart
# from an empty JSON body.
_NOT_FOUND = object()


class CannotConnect(Exception):
    """The Haikubox API could not be reached (network/transport failure)."""


class HaikuboxApiError(Exception):
    """A request to the Haikubox API failed: no answer (including a timeout),
    an error status, or a reply that couldn't be read. The polling client raises
    only this, so callers need one `except`.

    `status` is the HTTP status when the API answered with an error, and
    `retry_after` its Retry-After header in seconds (see retry_after_seconds),
    when it sent one.
    """

    def __init__(
        self, message: str, *, status: int | None = None, retry_after: float | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def retry_after_seconds(err: aiohttp.ClientResponseError) -> float | None:
    """How long the API asked us to wait (its Retry-After header), in seconds.

    The header is either a number of seconds or an HTTP date. Returns None when
    it's missing or unparseable, and caps it at an hour.
    """
    value = (err.headers or {}).get("Retry-After")
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = (when - dt_util.utcnow()).total_seconds()
    return min(max(seconds, 0.0), _MAX_RETRY_AFTER)


async def async_get_device_info(hass: HomeAssistant, serial: str) -> dict | None:
    """Fetch the box's device info from the API (config-flow setup probe).

    Returns the info dict for a valid, shared box. Returns ``None`` when the API
    answers but rejects the serial (unknown serial, or a box that isn't shared).
    Raises ``CannotConnect`` on a network/transport failure (no answer at all),
    so the caller can tell "fix your serial/sharing" from "check your network".
    """
    session = async_get_clientsession(hass)
    try:
        async with session.get(
            f"{API_BASE}/haikubox/{serial}", timeout=REQUEST_TIMEOUT
        ) as resp:
            if resp.status != 200:
                return None
            info = await resp.json()
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        # ValueError: a JSON-labelled body that doesn't parse.
        raise CannotConnect from err
    return info if isinstance(info, dict) else None


class HaikuboxApiClient:
    """Per-box HTTP client: detections, daily counts, and the box timezone."""

    def __init__(self, session: aiohttp.ClientSession, serial: str) -> None:
        self._session = session
        self._serial = serial
        self._box_tz: tzinfo | None = None
        # The day the API last answered without a usable zone, so the lookup
        # isn't repeated every poll (see async_box_tz).
        self._tz_checked: date | None = None

    @property
    def box_tz(self) -> tzinfo | None:
        """The resolved box timezone, or None until the first lookup succeeds."""
        return self._box_tz

    async def _get(
        self, path: str, params: dict[str, Any] | None = None, *, allow_404: bool = False
    ) -> Any:
        """GET `path` and return the decoded JSON (None for an empty body), or
        _NOT_FOUND for a 404 when `allow_404`.

        Raises HaikuboxApiError for a transport failure, a timeout
        (REQUEST_TIMEOUT), an error status, or a body that doesn't parse.
        """
        try:
            async with self._session.get(
                f"{API_BASE}{path}", params=params, timeout=REQUEST_TIMEOUT
            ) as resp:
                if allow_404 and resp.status == 404:
                    return _NOT_FOUND
                resp.raise_for_status()
                return await resp.json(content_type=None)
        except aiohttp.ClientResponseError as err:
            raise HaikuboxApiError(
                f"HTTP {err.status}: {err.message}",
                status=err.status,
                retry_after=retry_after_seconds(err),
            ) from err
        except aiohttp.ClientError as err:
            raise HaikuboxApiError(f"transport error: {err}") from err
        except TimeoutError as err:
            raise HaikuboxApiError("transport error: request timed out") from err
        except ValueError as err:
            raise HaikuboxApiError("invalid JSON reply") from err

    async def async_box_tz(self) -> tzinfo | None:
        """The box's own timezone, from the box-info endpoint (cached).

        Resolved once and reused. Returns ``None`` until the lookup succeeds, in
        which case callers fall back to Home Assistant's configured tz. Day-
        boundary math needs the *box's* local day because /daily-count is keyed
        to it, and the box can live in a different timezone than the HA host.

        A failed request is retried on the next call (the next poll). A reply
        without a usable zone (missing, empty, or one Home Assistant doesn't
        know) is asked again only on a later day, by Home Assistant's clock,
        since the box's isn't known.
        """
        if self._box_tz is not None:
            return self._box_tz
        today = dt_util.now().date()
        if self._tz_checked == today:
            return None
        try:
            info = await self._get(f"/haikubox/{self._serial}")
        except HaikuboxApiError as err:
            _LOGGER.debug(
                "Could not resolve box timezone (falling back to HA tz): %s", err
            )
            return None
        name = info.get("tz") if isinstance(info, dict) else None
        tz: tzinfo | None = None
        if isinstance(name, str) and name:
            try:
                tz = await dt_util.async_get_time_zone(name)
            except (ValueError, OSError):
                # Older Home Assistant (2025.4, at least) lets a malformed name raise.
                tz = None
        if tz is None:
            self._tz_checked = today
            _LOGGER.debug(
                "Box reports no usable timezone (%r); using HA tz, checking again tomorrow",
                name,
            )
        self._box_tz = tz
        return tz

    async def fetch_detections(self, hours: int) -> dict[str, Any]:
        """The last `hours` of detections, as `{"detections": [...]}`."""
        payload = await self._get(
            f"/haikubox/{self._serial}/detections", {"hours": hours}
        )
        if not isinstance(payload, dict):
            raise HaikuboxApiError("unexpected response")
        return payload

    async def fetch_daily_count(self, date_str: str) -> dict[str, int] | None:
        """One calendar day's per-species counts as {species: count}.

        Returns **None for a 404**, which the API gives for any day with no
        detections ("No detections for this date."): a date before the box
        existed, a day it was offline, or today before its first detection. So
        a 404 alone can't tell the install date from an outage; the backfill
        tells them apart by counting consecutive 404s (BACKFILL_STOP_AFTER_404).
        A 200 with an empty body or a non-list returns `{}`. The API hasn't been
        seen to send one, but the backfill would store it as a no-data day. A
        body that doesn't parse raises HaikuboxApiError, like any failure, so
        the day is asked again rather than stored as empty.
        """
        data = await self._get(
            f"/haikubox/{self._serial}/daily-count", {"date": date_str}, allow_404=True
        )
        if data is _NOT_FOUND:
            return None
        if not isinstance(data, list):
            return {}
        out: dict[str, int] = {}
        for item in data:
            if isinstance(item, dict) and item.get("bird"):
                out[item["bird"]] = int(item.get("count") or 0)
        return out
