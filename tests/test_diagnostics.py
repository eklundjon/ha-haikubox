"""Tests for diagnostics redaction."""

from __future__ import annotations

import json
from types import SimpleNamespace

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.haikubox.const import CONF_DEVICE_NAME, CONF_SERIAL, DOMAIN
from custom_components.haikubox.diagnostics import (
    async_get_config_entry_diagnostics,
)

SERIAL = "100000003d7c9f2b"


async def test_diagnostics_redacts_every_serial_bearing_field(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=SERIAL,
        title=f"Haikubox {SERIAL}",  # fallback title embeds the serial
        data={CONF_SERIAL: SERIAL, CONF_DEVICE_NAME: f"Haikubox {SERIAL}"},
        options={"audio_enabled": True},
    )
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(
        last_update_success=True,
        baseline_species_count=42,
        lifetime_species_count=87,
        data={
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
        },
    )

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
