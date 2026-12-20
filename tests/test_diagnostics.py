"""Tests for diagnostics redaction."""

from __future__ import annotations

import json

from homeassistant.core import HomeAssistant

from custom_components.haikubox.const import CONF_DEVICE_NAME, CONF_SERIAL, DOMAIN
from custom_components.haikubox.diagnostics import (
    async_get_config_entry_diagnostics,
)

from .coordinator_helpers import make_coordinator
from .ha_compat import MockConfigEntry

SERIAL = "100000003d7c9f2b"


async def test_diagnostics_redacts_every_serial_bearing_field(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(
        hass,
        serial=SERIAL,
        data={CONF_DEVICE_NAME: f"Haikubox {SERIAL}"},
        options={"audio_enabled": True},
    )
    entry = coordinator.config_entry
    # The fallback title embeds the serial.
    hass.config_entries.async_update_entry(entry, title=f"Haikubox {SERIAL}")
    entry.runtime_data = coordinator
    coordinator._baseline_species_count = 42
    coordinator._seen_species = {f"Bird {n}": "2026-01-01" for n in range(87)}
    coordinator.data = {
        "recent_detections": [],
        "last_detection": {
            "species": "American Robin",
            "audio_url": f"/haikubox/cache/audio/{SERIAL}/abc123.flac",
        },
        "recent_events": [
            {
                "species": "American Robin",
                "audio_url": f"/haikubox/cache/audio/{SERIAL.upper()}/abc123.flac",
            }
        ],
    }

    diag = await async_get_config_entry_diagnostics(hass, entry)

    # The serial must not survive anywhere in the dump (case-insensitive).
    dumped = json.dumps(diag, default=str)
    assert SERIAL.lower() not in dumped.lower()
    e = diag["entry"]
    assert e["data"][CONF_SERIAL] == "**REDACTED**"
    assert e["data"][CONF_DEVICE_NAME] == "**REDACTED**"
    assert e["unique_id"] == "**REDACTED**"
    assert e["title"] == "**REDACTED**"
    # Non-sensitive options pass through.
    assert e["options"] == {"audio_enabled": True}

    # Coordinator summary + data are included, with embedded serial scrubbed.
    assert diag["coordinator"]["baseline_species_count"] == 42
    assert diag["coordinator"]["lifetime_species_count"] == 87
    assert (
        diag["data"]["last_detection"]["audio_url"]
        == "/haikubox/cache/audio/**REDACTED**/abc123.flac"
    )
    assert (
        diag["data"]["recent_events"][0]["audio_url"]
        == "/haikubox/cache/audio/**REDACTED**/abc123.flac"
    )


async def test_diagnostics_handles_unloaded_entry(hass: HomeAssistant) -> None:
    """Downloading diagnostics before runtime_data exists must not crash."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=SERIAL,
        title=f"Haikubox {SERIAL}",
        data={CONF_SERIAL: SERIAL, CONF_DEVICE_NAME: f"Haikubox {SERIAL}"},
    )
    entry.add_to_hass(hass)

    diag = await async_get_config_entry_diagnostics(hass, entry)

    assert SERIAL not in json.dumps(diag, default=str)
    assert diag["coordinator"] is None
    assert diag["data"] is None
