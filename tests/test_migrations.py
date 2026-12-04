"""Tests for the integration's one-time migrations."""

from __future__ import annotations

import shutil
from pathlib import Path
from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.haikubox import (
    _migrate_cache_location,
    _migrate_flat_audio_cache,
    _migrate_unique_ids,
)
from custom_components.haikubox.const import (
    CACHE_DIR_NAME,
    CONF_AUDIO_ENABLED,
    CONF_SERIAL,
    DOMAIN,
)

SERIAL = "100000003d7c9f2b"


def _entry(hass: HomeAssistant, **opts) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=SERIAL, data={CONF_SERIAL: SERIAL}, options=opts
    )
    entry.add_to_hass(hass)
    return entry


# ---- unique-id migration (0.3.x -> 0.4) ------------------------------------ #


async def test_migrate_unique_ids_renames_legacy_id(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    reg = er.async_get(hass)
    ent = reg.async_get_or_create(
        "sensor", DOMAIN, f"{SERIAL}_last_detected", config_entry=entry
    )

    _migrate_unique_ids(hass, entry)

    assert reg.async_get(ent.entity_id).unique_id == f"{SERIAL}_last_detection"


async def test_migrate_unique_ids_skips_on_collision(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    reg = er.async_get(hass)
    old = reg.async_get_or_create(
        "sensor", DOMAIN, f"{SERIAL}_last_detected", config_entry=entry
    )
    reg.async_get_or_create(
        "sensor", DOMAIN, f"{SERIAL}_last_detection", config_entry=entry
    )

    _migrate_unique_ids(hass, entry)

    # target already exists -> don't collide, leave the old one as-is
    assert reg.async_get(old.entity_id).unique_id == f"{SERIAL}_last_detected"


# ---- cache relocation (config/www/haikubox, config/haikubox -> CACHE_DIR_NAME) #


def _clean_cache_dirs(hass: HomeAssistant) -> None:
    # PHACC's testing_config dir persists between tests, so start clean.
    for parts in (("haikubox",), ("www", "haikubox"), (CACHE_DIR_NAME,)):
        shutil.rmtree(Path(hass.config.path(*parts)), ignore_errors=True)


async def test_migrate_cache_location_moves_www_to_cache(hass: HomeAssistant) -> None:
    _clean_cache_dirs(hass)
    old = Path(hass.config.path("www", "haikubox"))
    (old / "audio" / SERIAL).mkdir(parents=True)
    (old / "robin.jpeg").write_bytes(b"img")
    (old / "audio" / SERIAL / "clip.flac").write_bytes(b"snd")

    _migrate_cache_location(hass)

    new = Path(hass.config.path(CACHE_DIR_NAME))
    assert (new / "robin.jpeg").read_bytes() == b"img"
    assert (new / "audio" / SERIAL / "clip.flac").exists()
    assert not old.exists()


async def test_migrate_cache_location_moves_config_haikubox(hass: HomeAssistant) -> None:
    """1.0.0's config/haikubox moves to the new folder, flat 0.7 clips included."""
    _clean_cache_dirs(hass)
    old = Path(hass.config.path("haikubox"))
    (old / "audio" / SERIAL).mkdir(parents=True)
    (old / "robin.jpeg").write_bytes(b"img")
    (old / "audio" / SERIAL / "clip.flac").write_bytes(b"snd")
    (old / "audio" / "flat.flac").write_bytes(b"old")

    _migrate_cache_location(hass)

    new = Path(hass.config.path(CACHE_DIR_NAME))
    assert (new / "robin.jpeg").read_bytes() == b"img"
    assert (new / "audio" / SERIAL / "clip.flac").read_bytes() == b"snd"
    assert (new / "audio" / "flat.flac").exists()
    assert not old.exists()


async def test_migrate_cache_location_leaves_user_files(hass: HomeAssistant) -> None:
    """Only the cache's own files move; the rest of a user's folder stays put."""
    _clean_cache_dirs(hass)
    old = Path(hass.config.path("haikubox"))
    (old / "notes").mkdir(parents=True)
    (old / "robin.jpeg").write_bytes(b"img")
    (old / "notes" / "todo.txt").write_bytes(b"mine")
    (old / "photo.png").write_bytes(b"mine")

    _migrate_cache_location(hass)

    assert (Path(hass.config.path(CACHE_DIR_NAME)) / "robin.jpeg").exists()
    assert not (old / "robin.jpeg").exists()
    assert (old / "notes" / "todo.txt").read_bytes() == b"mine"
    assert (old / "photo.png").read_bytes() == b"mine"


async def test_migrate_cache_location_merges_into_existing(hass: HomeAssistant) -> None:
    """Files already in the new folder win; the rest merge in per serial."""
    _clean_cache_dirs(hass)
    new = Path(hass.config.path(CACHE_DIR_NAME))
    (new / "audio" / SERIAL).mkdir(parents=True)
    (new / "robin.jpeg").write_bytes(b"new")
    (new / "audio" / SERIAL / "a.flac").write_bytes(b"new")
    old = Path(hass.config.path("haikubox"))
    (old / "audio" / SERIAL).mkdir(parents=True)
    (old / "robin.jpeg").write_bytes(b"old")
    (old / "wren.jpeg").write_bytes(b"old")
    (old / "audio" / SERIAL / "a.flac").write_bytes(b"old")
    (old / "audio" / SERIAL / "b.flac").write_bytes(b"old")

    _migrate_cache_location(hass)

    assert (new / "robin.jpeg").read_bytes() == b"new"
    assert (new / "wren.jpeg").read_bytes() == b"old"
    assert (new / "audio" / SERIAL / "a.flac").read_bytes() == b"new"
    assert (new / "audio" / SERIAL / "b.flac").read_bytes() == b"old"
    # The duplicates that lost stay behind, so the old folder does too.
    assert (old / "robin.jpeg").exists()
    assert (old / "audio" / SERIAL / "a.flac").exists()


async def test_remove_last_entry_spares_config_haikubox(hass: HomeAssistant) -> None:
    """Removing the last box deletes the cache folder, never config/haikubox."""
    _clean_cache_dirs(hass)
    mine = Path(hass.config.path("haikubox"))
    mine.mkdir()
    (mine / "todo.txt").write_bytes(b"mine")
    cache = Path(hass.config.path(CACHE_DIR_NAME))
    cache.mkdir()
    (cache / "robin.jpeg").write_bytes(b"img")
    entry = _entry(hass)
    entry.runtime_data = None

    with patch(
        "custom_components.haikubox.HaikuboxCoordinator.async_remove_stores",
        AsyncMock(),
    ), patch("custom_components.haikubox.async_remove_card_resources", AsyncMock()):
        await hass.config_entries.async_remove(entry.entry_id)

    assert not cache.exists()
    assert (mine / "todo.txt").read_bytes() == b"mine"


# ---- 0.7 flat audio -> per-serial ------------------------------------------ #


def _flat_audio_root(hass: HomeAssistant) -> Path:
    # Wipe the whole audio tree (incl. any per-serial subdirs) — the test
    # config dir is shared/persistent across tests.
    root = Path(hass.config.path(CACHE_DIR_NAME, "audio"))
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True, exist_ok=True)
    return root


async def test_flat_audio_claimed_when_audio_enabled(hass: HomeAssistant) -> None:
    root = _flat_audio_root(hass)
    (root / "abc.flac").write_bytes(b"x")

    await _migrate_flat_audio_cache(hass, _entry(hass, **{CONF_AUDIO_ENABLED: True}))

    assert (root / SERIAL / "abc.flac").exists()
    assert not (root / "abc.flac").exists()


async def test_flat_audio_left_when_audio_disabled(hass: HomeAssistant) -> None:
    root = _flat_audio_root(hass)
    (root / "abc.flac").write_bytes(b"x")

    await _migrate_flat_audio_cache(hass, _entry(hass, **{CONF_AUDIO_ENABLED: False}))

    # an audio-disabled box leaves the flat clips for an enabled one to claim
    assert (root / "abc.flac").exists()
    assert not (root / SERIAL).exists()
