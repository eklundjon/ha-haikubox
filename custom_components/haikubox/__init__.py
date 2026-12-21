from __future__ import annotations

import shutil
from pathlib import Path

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.loader import async_get_integration

from .audio_cache import AudioCache
from .card_resources import async_register_card_resources, async_remove_card_resources
from .const import (
    CACHE_DIR_NAME,
    CACHE_URL_BASE,
    CONF_AUDIO_ENABLED,
    CONF_SERIAL,
    DEFAULT_AUDIO_ENABLED,
    DOMAIN,
)
from .coordinator import HaikuboxConfigEntry, HaikuboxCoordinator
from .legacy_card_loader import async_remove_legacy_card_loader
from .statistics import async_clear_history_statistics

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR]

_CARDS = [
    ("/haikubox/haikubox-bird-card.js",      "www/haikubox-bird-card.js"),
    ("/haikubox/haikubox-bird-list-card.js", "www/haikubox-details-card.js"),
]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register static paths and inject card JS once at integration load time."""
    www = Path(__file__).parent
    # Relocate any pre-existing cache out of config/www, then ensure the cache
    # dir exists *before* registering it: HA only mounts a static directory
    # whose path exists at registration time (the same rule that makes /local
    # unavailable on a fresh install until a restart). Doing it here means the
    # cache is always served, with no /local dependency.
    cache_dir = hass.config.path(CACHE_DIR_NAME)
    await hass.async_add_executor_job(_migrate_cache_location, hass)
    await hass.http.async_register_static_paths([
        StaticPathConfig(url, str(www / path)) for url, path in _CARDS
    ] + [StaticPathConfig(CACHE_URL_BASE, cache_dir, True)])
    integration = await async_get_integration(hass, DOMAIN)
    version = integration.version or "dev"
    # The ?v= query busts the browser cache on upgrade; without it, default
    # cache headers would serve a stale card after an update.
    card_urls = [f"{url}?v={version}" for url, _ in _CARDS]
    # add_extra_js_url only reaches pages rendered after this point. The
    # Lovelace resources also cover a page loaded while HA was still starting
    # (see card_resources.py). Update them first, so no page gets the new
    # extra-JS URL alongside an old resource URL.
    await async_register_card_resources(hass, card_urls)
    for url in card_urls:
        add_extra_js_url(hass, url)
    await async_remove_legacy_card_loader(hass)
    return True


def _migrate_cache_location(hass: HomeAssistant) -> None:
    """Move the cache from its old locations into config/<CACHE_DIR_NAME>, and
    ensure the destination exists.

    Two older locations:
    - config/www/haikubox (early versions), served through HA's /local, which
      put the integration's files in the user's www.
    - config/haikubox (up to 1.0.0), a name a user could pick for a folder of
      their own, and removing the last box rmtree'd it.

    Only what the cache writes is moved: `*.jpeg` photos and the `audio` tree.
    Anything else in an old folder isn't ours, so it stays, and so does the
    folder. Idempotent: once the old folders are gone this only ensures the new
    one exists (so the static path can mount).
    """
    new = Path(hass.config.path(CACHE_DIR_NAME))
    new.mkdir(parents=True, exist_ok=True)
    for old in (
        Path(hass.config.path("haikubox")),
        Path(hass.config.path("www", "haikubox")),
    ):
        if not old.is_dir():
            continue
        for item in old.iterdir():
            if item.name == "audio" and item.is_dir():
                _merge_dir(item, new / "audio")
            elif item.suffix == ".jpeg" and item.is_file():
                _move_if_absent(item, new / item.name)
        _rmdir_if_empty(old)


def _merge_dir(src: Path, dst: Path) -> None:
    """Move src's contents into dst, recursing where both have a folder.

    A file already present in dst wins (its copy in src is left behind).
    """
    if not dst.exists():
        _move_if_absent(src, dst)
        return
    for item in src.iterdir():
        target = dst / item.name
        if item.is_dir() and target.is_dir():
            _merge_dir(item, target)
        else:
            _move_if_absent(item, target)
    _rmdir_if_empty(src)


def _move_if_absent(src: Path, dst: Path) -> None:
    if dst.exists():
        return
    try:
        src.rename(dst)
    except OSError:
        pass


def _rmdir_if_empty(path: Path) -> None:
    try:
        path.rmdir()  # only succeeds if empty (anything left behind keeps it)
    except OSError:
        pass


# 0.4 renamed sensors for naming consistency; migrate their
# entity-registry entries (keyed by the last released 0.3.x unique_id)
# so existing installs keep history / entity_ids instead of orphaning.
# Note: 0.3.x already used `new_species`, which is the final 0.4 id too,
# so it needs no entry — mapping it would wrongly rename a working
# entity. (daily_species was removed and attribute renames aren't
# unique_id changes, so those aren't — and can't be — migrated.)
_UNIQUE_ID_RENAMES = {
    "last_detected": "last_detection",
    "notable_detection": "notable_species",
    "daily_top": "daily_top_species",
    "yearly_top": "yearly_top_species",
    "seven_day_rare": "rarest_species",
}


@callback
def _migrate_unique_ids(hass: HomeAssistant, entry: HaikuboxConfigEntry) -> None:
    """One-time: rename old sensor unique_ids to their 0.4 equivalents."""
    registry = er.async_get(hass)
    serial = entry.data[CONF_SERIAL]
    for old_suffix, new_suffix in _UNIQUE_ID_RENAMES.items():
        old_uid = f"{serial}_{old_suffix}"
        new_uid = f"{serial}_{new_suffix}"
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, old_uid)
        if entity_id is None:
            continue  # fresh install or already migrated
        if registry.async_get_entity_id("sensor", DOMAIN, new_uid) is not None:
            continue  # target already exists — don't collide
        registry.async_update_entity(entity_id, new_unique_id=new_uid)


async def _migrate_flat_audio_cache(
    hass: HomeAssistant, entry: HaikuboxConfigEntry
) -> None:
    """One-time relocation of 0.7's flat audio cache into the per-serial layout.

    0.7 cached "play the call" clips flat in the audio cache root (`*.flac`);
    clips are now namespaced under `audio/<serial>/`. The flat dir mixed clips from
    every box with no way to attribute one to a serial, so the first box with
    audio ENABLED to set up claims them all into its own subdir — some
    preservation beats none. Clips that actually belonged to another box are
    harmless there: that box re-caches its own on the next poll, and the
    misattributed copies age out of this box's retention window on the next
    prune. A box with audio disabled leaves the flat clips for an audio-enabled
    box (it never prunes, so it shouldn't hoard them); enabling audio later
    reloads the entry and re-runs this, claiming them then. Idempotent — a no-op
    once the flat dir holds no loose clips.
    """
    if not entry.options.get(CONF_AUDIO_ENABLED, DEFAULT_AUDIO_ENABLED):
        return
    dest = AudioCache.dir_for(hass, entry.data[CONF_SERIAL])
    await hass.async_add_executor_job(_relocate_flat_audio, hass, dest)


def _relocate_flat_audio(hass: HomeAssistant, dest: Path) -> None:
    root = Path(hass.config.path(CACHE_DIR_NAME, "audio"))
    # glob("*.flac") matches only loose files in the root, not the per-serial
    # subdirs, so this naturally no-ops once migration has run.
    flat = list(root.glob("*.flac")) if root.is_dir() else []
    if not flat:
        return
    dest.mkdir(parents=True, exist_ok=True)
    for p in flat:
        try:
            p.rename(dest / p.name)
        except OSError:
            pass


async def async_setup_entry(hass: HomeAssistant, entry: HaikuboxConfigEntry) -> bool:
    _migrate_unique_ids(hass, entry)
    await _migrate_flat_audio_cache(hass, entry)
    coordinator = HaikuboxCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    # Reload the entry when the user adjusts options. Some options are read
    # once in the coordinator's __init__ (poll interval -> update_interval,
    # audio enabled, normalization target), so a bare refresh wouldn't pick
    # them up until a restart. A reload re-runs setup — rebuilding the
    # coordinator and re-polling — so every option (the notability slider, the
    # Advanced windows, the poll interval, the audio toggle) takes effect
    # immediately instead of waiting for the next scheduled poll.
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_options_updated(
    hass: HomeAssistant, entry: HaikuboxConfigEntry
) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: HaikuboxConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: HaikuboxConfigEntry) -> None:
    """Clean up a removed box's on-disk state and long-term statistics.

    Removes this box's per-serial `.storage` files, its namespaced audio cache
    (`config/.haikubox_cache/audio/<serial>/`) and its two long-term statistics,
    all box-specific, so they're safe to delete regardless of other boxes. The image cache
    (`config/.haikubox_cache/*.jpeg`) holds global Haikubox assets shared by every box,
    so the whole cache dir is removed only once no Haikubox entries remain — by
    the time this runs HA has already dropped the entry being removed, so an
    empty list means it was the last. The cards' dashboard resources go then
    too.
    """
    serial = entry.data[CONF_SERIAL]
    await HaikuboxCoordinator.async_remove_stores(hass, serial)
    async_clear_history_statistics(hass, serial)

    # Per-box audio cache. ignore_errors=True: the dir may not exist (audio
    # never enabled) and a stray unremovable file shouldn't fail removal.
    await hass.async_add_executor_job(
        shutil.rmtree, AudioCache.dir_for(hass, serial), True
    )

    # Shared image cache (+ the now-orphaned audio parent): only wipe the whole
    # cache dir when the last box is gone.
    if not hass.config_entries.async_entries(DOMAIN):
        cache_dir = Path(hass.config.path(CACHE_DIR_NAME))
        await hass.async_add_executor_job(shutil.rmtree, cache_dir, True)
        # Without a Haikubox the static paths go away on the next restart, so
        # the cards' resources would only 404.
        await async_remove_card_resources(hass, [url for url, _ in _CARDS])
