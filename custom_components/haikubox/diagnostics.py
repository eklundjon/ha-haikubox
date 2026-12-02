from __future__ import annotations

import re
from typing import Any

from homeassistant.components.diagnostics import REDACTED, async_redact_data
from homeassistant.core import HomeAssistant

from .const import CONF_DEVICE_NAME, CONF_SERIAL
from .coordinator import HaikuboxConfigEntry

# The serial identifies the physical device; redact it from diagnostics shared
# in bug reports. entry.as_dict() exposes it in several places, so redact them
# all: data[serial], the unique_id (which IS the serial), and title /
# device_name (both fall back to f"Haikubox {serial}" when the box reports no
# name). async_redact_data matches these keys at any depth; _redact_serial also
# scrubs the serial where it appears embedded in string values such as cached
# audio URLs (/haikubox/cache/audio/<serial>/<cid>.flac).
TO_REDACT = {CONF_SERIAL, CONF_DEVICE_NAME, "unique_id", "title"}


def _redact_serial(value: Any, pattern: re.Pattern[str]) -> Any:
    """Recursively replace embedded serial occurrences inside coordinator data."""
    if isinstance(value, str):
        return pattern.sub(REDACTED, value)
    if isinstance(value, dict):
        return {k: _redact_serial(v, pattern) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_serial(v, pattern) for v in value]
    return value


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: HaikuboxConfigEntry
) -> dict[str, Any]:
    coordinator = getattr(entry, "runtime_data", None)
    entry_data = async_redact_data(entry.as_dict(), TO_REDACT)
    if coordinator is None:
        return {"entry": entry_data, "coordinator": None, "data": None}

    serial = entry.data.get(CONF_SERIAL) or ""
    data = (
        _redact_serial(coordinator.data, re.compile(re.escape(serial), re.IGNORECASE))
        if serial
        else coordinator.data
    )

    return {
        "entry": entry_data,
        "coordinator": {
            "last_update_success": coordinator.last_update_success,
            "baseline_species_count": coordinator.baseline_species_count,
            "lifetime_species_count": coordinator.lifetime_species_count,
        },
        "data": data,
    }
