"""Helpers for building a HaikuboxCoordinator in unit tests.

The coordinator is built with its real __init__, from a MockConfigEntry, so it
gets every attribute production does and real Store objects (the `hass`
fixture mocks storage, so saves land in `hass_storage`). Only the collaborators
that would reach the network are swapped: the API client for a StubApi, and
the image cache for FakeImages. Construction doesn't load the stores; call
`await c._async_setup()` for that.
"""

from __future__ import annotations

from datetime import UTC, tzinfo
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from custom_components.haikubox.const import CONF_DEVICE_NAME, CONF_SERIAL, DOMAIN
from custom_components.haikubox.coordinator import HaikuboxCoordinator

from .ha_compat import MockConfigEntry

# The default config entry's id and box serial.
ENTRY_ID = "test_entry"
SERIAL = "TESTSERIAL"


class StubApi:
    """A HaikuboxApiClient stand-in with no network.

    The box timezone is UTC unless given. Serve a poll by assigning async
    callables in place of the fetch methods, e.g.
    ``c._api.fetch_detections = fake``. A fetch nobody stubbed fails the test.
    """

    def __init__(self, box_tz: tzinfo | None = UTC) -> None:
        self.box_tz = box_tz

    async def async_box_tz(self) -> tzinfo | None:
        return self.box_tz

    async def fetch_detections(self, hours: int) -> Any:
        raise AssertionError("fetch_detections called but not stubbed")

    async def fetch_daily_count(self, date_str: str) -> dict[str, int] | None:
        raise AssertionError(f"fetch_daily_count({date_str}) called but not stubbed")


class FakeImages:
    """An ImageCache stand-in that resolves URLs without touching disk."""

    async def async_init(self) -> None:
        return None

    def url_for(self, sp_code: str | None) -> str | None:
        return f"/haikubox/cache/{sp_code}.jpeg" if sp_code else None

    async def async_fetch(self, sp_code: str) -> str:
        return f"/haikubox/cache/{sp_code}.jpeg"


def add_entry(
    hass: HomeAssistant,
    *,
    serial: str = SERIAL,
    data: dict[str, Any] | None = None,
    options: dict[str, Any] | None = None,
    device: bool = False,
) -> MockConfigEntry:
    """Add a Haikubox config entry, and with `device` register its device
    (which `_fire_event` needs before it fires anything)."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=serial,
        entry_id=ENTRY_ID,
        data={CONF_SERIAL: serial, CONF_DEVICE_NAME: "Test Box", **(data or {})},
        options=options or {},
    )
    entry.add_to_hass(hass)
    if device:
        dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, serial)}
        )
    return entry


def make_coordinator(
    hass: HomeAssistant,
    *,
    serial: str = SERIAL,
    data: dict[str, Any] | None = None,
    options: dict[str, Any] | None = None,
    **attrs: Any,
) -> HaikuboxCoordinator:
    """Build a coordinator with the real __init__ and no network.

    Uses the entry a fixture already added with `add_entry` (to register the
    device), merging in `data` and replacing its options with `options`;
    otherwise adds one from `serial`, `data` and `options`. Any extra keyword
    overrides an attribute after construction (e.g. ``_daily_counts={...}``).
    """
    entry = hass.config_entries.async_get_entry(ENTRY_ID)
    if entry is None:
        entry = add_entry(hass, serial=serial, data=data, options=options)
    elif data is not None or options is not None:
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, **(data or {})},
            options=entry.options if options is None else options,
        )
    c = HaikuboxCoordinator(hass, entry)
    c._api = StubApi()
    c._images = FakeImages()
    for key, value in attrs.items():
        setattr(c, key, value)
    return c
