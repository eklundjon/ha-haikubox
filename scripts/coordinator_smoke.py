"""Drive the real HaikuboxCoordinator._async_update_data with canned,
deterministic inputs (no network), and print a stable structural summary of the
result. Used to prove behaviour-preserving refactors: run it before and after a
change and diff the output.

    python scripts/coordinator_smoke.py

Run it with .venv-test or .venv-min: it needs the HA test package
(pytest-homeassistant or PHACC), not just Home Assistant.

The coordinator is built the way the unit tests build it
(tests/coordinator_helpers.py): its real __init__, on a test Home Assistant
from the HA test package, with storage mocked and the network stubbed.

Determinism: detection timestamps are generated relative to "now" so the
recency/24h windows have stable membership, but raw timestamps are excluded
from the summary; notability is forced to pure-rarity (recency-independent).
"""

import asyncio
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from aiohttp.resolver import ThreadedResolver

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from custom_components.haikubox.const import CONF_NOTABLE_RARITY_WEIGHT  # noqa: E402
from tests.coordinator_helpers import make_coordinator  # noqa: E402
from tests.ha_compat import async_test_home_assistant, mock_storage  # noqa: E402

_NOW = datetime.now(UTC)


def _iso(minutes_ago: int) -> str:
    return (_NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


# Canned /detections payload: a few species, multiple events, varied recency.
_DETECTIONS = {"detections": [
    {"cn": "American Robin", "sn": "Turdus migratorius", "spCode": "amerob", "dt": _iso(15)},
    {"cn": "American Robin", "sn": "Turdus migratorius", "spCode": "amerob", "dt": _iso(40)},
    {"cn": "American Robin", "sn": "Turdus migratorius", "spCode": "amerob", "dt": _iso(200)},
    {"cn": "Northern Cardinal", "sn": "Cardinalis cardinalis", "spCode": "norcar", "dt": _iso(50)},
    {"cn": "Barred Owl", "sn": "Strix varia", "spCode": "brdowl", "dt": _iso(600)},
    {"cn": "soundscape", "sn": "", "spCode": "soundscape", "dt": _iso(5)},
]}


async def main() -> None:
    # The client session HA hands the coordinator wants an mDNS resolver, which
    # needs HA's network integration; the test plugin swaps it out the same way.
    with (
        tempfile.TemporaryDirectory() as config_dir,
        mock_storage(),
        patch(
            "homeassistant.helpers.aiohttp_client._async_make_resolver",
            return_value=ThreadedResolver(),
        ),
    ):
        async with async_test_home_assistant(config_dir=config_dir) as hass:
            await _run(hass)


async def _run(hass) -> None:
    # Pure rarity, so notability doesn't depend on "now".
    c = make_coordinator(hass, options={CONF_NOTABLE_RARITY_WEIGHT: 100})

    # Per-day history: 8 completed days + a deep tail, fully covering [today-8..
    # yesterday] with backfill_complete so _ensure_daily_counts fetches nothing.
    today = _NOW.date()
    for n in range(1, 9):
        d = (today - timedelta(days=n)).isoformat()
        c._daily_counts[d] = {"American Robin": 80 + n, "Northern Cardinal": 30,
                              "Barred Owl": 1 if n % 4 == 0 else 0}
    c._backfill_complete = True
    c._backfill_cursor = (today - timedelta(days=9)).isoformat()
    c._backfill_misses = 14

    async def fake_detections(hours): return _DETECTIONS
    async def fake_daily_count(date_str):
        if date_str == today.isoformat():
            return {"American Robin": 120, "Northern Cardinal": 44, "Barred Owl": 2}
        return c._daily_counts.get(date_str, {})
    c._api.fetch_detections = fake_detections
    c._api.fetch_daily_count = fake_daily_count

    data = await c._async_update_data()

    def summarise_list(key):
        out = []
        for r in data.get(key) or []:
            out.append((r.get("species"), r.get("count"), r.get("yearly_rank"),
                        r.get("rarity_score"), r.get("rank")))
        return out

    print("=== scalars ===")
    for k in ("today_total", "typical_daily_count", "latest_day_total", "latest_day_date",
              "new_species_window", "days_since_new_species", "lifetime_species_count",
              "history_earliest", "history_days_recorded", "history_complete"):
        print(f"  {k:24} {data.get(k)!r}")
    print("=== list keys (species, count, yearly_rank, rarity_score, rank) ===")
    for k in ("recent_detections", "recent_events", "detections_24h", "daily_top_species",
              "notable_detections", "new_detections", "yearly_top_species", "rarest_species"):
        print(f"  {k}: {summarise_list(k)}")
    print("=== sticky / sets ===")
    print(f"  last_detection:  {(data.get('last_detection') or {}).get('species')!r}")
    print(f"  notable_detection: {(data.get('notable_detection') or {}).get('species')!r}")
    print(f"  new_detection:   {(data.get('new_detection') or {}).get('species')!r}")
    print(f"  today_species:   {data.get('today_species')!r}")
    print(f"  seen_species:    {sorted(c._seen_species.items())}")


if __name__ == "__main__":
    asyncio.run(main())
