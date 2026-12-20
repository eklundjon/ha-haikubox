# Architecture

This page covers how the code is organized: what each module does, how data gets from the Haikubox API to the sensors, what's kept where, and what runs when. If you're about to read the code, start here.

For the network requests, see [api.md](api.md). For what the sensors expose, see [sensors.md](sensors.md).

## Component map

```mermaid
graph TB
    subgraph Setup
        ConfigFlow["config_flow.py<br/>HaikuboxConfigFlow"]
    end

    subgraph Bootstrap
        InitMod["__init__.py<br/>setup_entry + migration shim<br/>card JS registration"]
    end

    subgraph Runtime
        Coord["coordinator.py<br/>HaikuboxCoordinator (orchestration)"]
        Api["api.py<br/>HaikuboxApiClient (all HTTP)"]
        Normalize["normalize.py<br/>parse / score / link helpers"]
        Stats["statistics.py<br/>long-term-statistics backfill"]
        Images["image_cache.py<br/>ImageCache"]
        Audio["audio_cache.py<br/>AudioCache"]
        Const["const.py<br/>conf keys + tuning constants"]
    end

    subgraph User-facing
        Sensors["sensor.py + binary_sensor.py<br/>14 sensors + 1 binary sensor<br/>(entity.py: shared base)"]
        Cards["www/*.js<br/>bird-card + bird-list-card"]
        Diag["diagnostics.py<br/>redacted bundle"]
    end

    subgraph External
        API["api.haikubox.com"]
        S3["haikubox-images S3"]
        HAStore["HA .storage/<br/>8 JSON files"]
        WWW["config/.haikubox_cache/<br/>cached photos + audio"]
    end

    ConfigFlow -- "validates serial (api.py)" --> API
    InitMod -- "registers" --> Cards
    InitMod -- "constructs" --> Coord
    Coord -- "fetches via" --> Api
    Coord -- "transforms with" --> Normalize
    Coord -- "backfills via" --> Stats
    Coord -- "uses" --> Images
    Coord -- "uses" --> Audio
    Coord -- "reads constants" --> Const
    Coord -- "persists + rehydrates" --> HAStore
    Api -- "GET" --> API
    Images -- "fetches" --> S3
    Audio -- "fetches clips" --> API
    Images & Audio -- "write" --> WWW
    Sensors -- "reads coordinator.data" --> Coord
    Cards -- "reads state + attrs" --> Sensors
    Diag -- "snapshots" --> Coord
```

## File layout

```text
custom_components/haikubox/
├── __init__.py           # setup and teardown, migrations, cache static path, card registration
├── api.py                # HaikuboxApiClient (all HTTP) and the setup-time device check
├── audio_cache.py        # AudioCache: download, trim, normalize and prune detection clips
├── bats.py               # telling bats from birds: codes, names, splitting feeds and counts
├── binary_sensor.py      # extended-silence binary sensor
├── card_resources.py     # keeps a Lovelace resource per card, for pages loaded during startup
├── config_flow.py        # config flow (setup and reconfigure) and options flow
├── const.py              # domain, config keys, tuning constants, event and trigger names
├── coordinator.py        # HaikuboxCoordinator: runs each poll
├── device_trigger.py     # new_species / unusual_visitor / watched_species / first_of_day / bat_activity triggers
├── diagnostics.py        # redacted state dump
├── entity.py             # HaikuboxEntity: shared device info for the platforms
├── image_cache.py        # ImageCache: download each species photo once, serve it locally
├── legacy_card_loader.py # removes the /local card loader that 0.9.0 through 1.0.0-rc1 installed
├── manifest.json         # the version here is the release version
├── normalize.py          # response parsing, rarity and notability scoring, link URLs
├── sensor.py             # 14 sensor classes, plus 4 with bat support on
├── statistics.py         # long-term statistics backfill
├── strings.json          # translation keys and display names
├── translations/
│   └── en.json
├── data/                 # eBird common name → code / scientific name map, USGS bat list, NOTICE
├── brand/                # logo and icon (also in home-assistant/brands)
└── www/
    ├── haikubox-bird-card.js     # single-bird card
    └── haikubox-details-card.js  # list card
```

## The coordinator runs the poll, other modules do the work

[`coordinator.py`](../custom_components/haikubox/coordinator.py) runs each poll in order, holds the in-memory and saved state, and builds the data dict the sensors read. The pieces that don't need its state live in their own modules:

- **`api.py`**: `HaikuboxApiClient` makes every request to api.haikubox.com (detections, daily counts, the box's time zone) and raises only `HaikuboxApiError`, whatever went wrong. `async_get_device_info` and `CannotConnect`, used by setup, are here too, so all network code is in one file. The coordinator's small `_fetch_*` and `_async_box_tz` methods call the client, which lets tests stub the network per coordinator.
- **`normalize.py`**: plain functions for parsing `dt`, the recent-window filter, merging detections by species, ranking and scoring, and building reference links. No coordinator or Home Assistant state.
- **`statistics.py`**: the long-term statistics backfill (`async_import_history_statistics`). The recorder imports stay inside it so they only load when used.
- **`image_cache.py`** and **`audio_cache.py`**: the photo cache and the optional clip cache.

Everything else is thin:

- **Sensors** only read from `self.coordinator.data`. None of them call the API, keep state, or do any work. `PARALLEL_UPDATES = 0` because they all read the same dict. `entity.py` has their shared device info.
- **The config flow** checks the serial with `api.async_get_device_info` and saves it. It never talks to the coordinator. Home Assistant calls `async_setup_entry`, which builds the coordinator from `entry.data`.
- **`__init__.py`** is mostly registration: the cache static path, the card JS, migrations, and forwarding to the sensor and binary sensor platforms.

### Inside `_async_update_data`

Saved data is loaded and the caches are warmed once, in `_async_setup`. That's the `DataUpdateCoordinator` hook that runs before the first refresh, so the poll itself never has to check whether things are loaded.

```mermaid
flowchart TD
    Start([poll fires every 10 min]) --> FetchToday[GET /daily-count?date=today<br/>today's counts so far]
    FetchToday --> EnsureDaily

    EnsureDaily[_ensure_daily_counts<br/>new completed day + backfill chunk<br/>via /daily-count?date] --> Rebuild[_rebuild_baseline<br/>aggregate trailing 365d<br/>→ rank lookup;<br/>no day with data yet: today's counts]
    Rebuild --> FetchDetections

    FetchDetections[GET /detections?hours=24] --> Split[split_detections<br/>birds → the steps below<br/>bats → bat records and events]
    Split --> FilterRecent[_filter_by_dt<br/>raw items where<br/>dt &gt; now - 1h]
    FilterRecent --> NormaliseRecent[_normalise_detections<br/>on recent subset<br/>+ _apply_rarity_scores]
    NormaliseRecent --> NormaliseDaily[_normalise_detections<br/>on full 24h →<br/>daily_count + rarity]

    NormaliseDaily --> CacheImages[ImageCache.async_fetch<br/>per recent sp_code]
    CacheImages --> Lookups[update sp_codes,<br/>sci_names, last_seen]

    Lookups --> Reconcile[_reconcile_first_seen<br/>log species from the stored days<br/>when they changed]
    Reconcile --> SeedSeen{fresh install?}
    SeedSeen -- yes --> SeedFrom24h[add today's species<br/>from daily_count;<br/>warm image cache]
    SeedSeen -- no --> NewSpecies
    SeedFrom24h --> NewSpecies

    NewSpecies[track new species<br/>vs _seen_species<br/>from recent window] --> Rarest[_build_rarest<br/>last 7d of daily_counts + today<br/>scored by baseline]
    Rarest --> Notability[_apply_notability_scores<br/>on daily_count<br/>weight from entry.options]

    Notability --> Events[_build_recent_events this poll<br/>→ merge into persisted event buffer<br/>top 50 by dt; backs last_detection]
    Events --> History[_build_new_species_history<br/>top 50 by first_seen desc<br/>for new_species.detections]
    History --> Build[build output dict]

    Build --> Done([return → sensors update])
```

Each step waits for the one before it. There's no `asyncio.gather` and no background tasks, which keeps the ordering easy to follow:

- The rarity baseline has to be rebuilt before anything is scored.
- The 24-hour list has to exist before the `_seen_species` seed. The seed runs before new-species tracking so a new install is seeded from the full 24 hours, not just the last hour (issue #14). The history reconcile runs before both, so a species in the stored days keeps the first day it appears there, and the seed only adds species heard since the last completed day.
- `rarest_species` uses the last 7 days of `daily_counts` plus today's `/daily-count`, so today's birds count before the day is stored (issue #15). The 24-hour `/detections` list stands in for today only when that fetch fails, since it holds at most five detections a species, reaches back into yesterday, and leaves out one-off species.
- `last_detection` reads a saved list of recent events. Each poll's events (`_build_recent_events`) are merged in, with duplicates removed and a cap of 50, so it survives restarts and outages (issue #62). `notable_species` isn't saved. It empties with its 24-hour window and becomes `unknown`.
- Bats are split off right after the fetch (`bats.split_detections`), so every step in the diagram works on birds only. With bat support on, the bat items feed the mixed `last_detection` buffer, the per-class `last_by_class` records, bat `new_species`/`watched_species`, and `bat_activity`. The stored daily history keeps bat rows; the bird calculations read `_bird_days`, a view without them.
- Notability is scored last. It reads `notable_rarity_weight` from `entry.options` and adds `notability_score` to each 24-hour record.

### One data dict

Each poll returns one `dict[str, Any]`. Most keys match sensor names. The exceptions:

- **Single records are kept apart from their lists:** `last_detection` (the newest saved event) and `recent_events` (the list); `notable_detection` (the current top, or `None`) and `notable_detections`; `new_detection` and `new_detections`. `last_detection` and `new_detection` are saved. `notable_detection` isn't, and becomes `None` (so the sensor is `unknown`) when its 24-hour window is empty (issue #62).
- **`recent_events`** is the per-detection list behind `last_detection`'s `detections` attribute: the last 50 detections, newest first, with duplicates removed.
- **`lifetime_species_count`** is a single number, shown as an attribute on `new_species`.
- **The bat keys** (`last_bird_detection`, `last_bat_detection`, `bat_today_total`, `bats_today`) are always present, so turning bat support on changes nothing but which sensors exist. With it off they're empty, apart from `last_bird_detection`, which no sensor reads then.

This dict is the contract between the coordinator and the sensors:

> The keys the coordinator produces must match the keys the sensors read. An AST parity check enforces this.

Adding a sensor means adding one key to the dict and one sensor class. The two sides only need to agree on the key name.

See [sensors.md](sensors.md) for the `detections` attribute.

## State

The coordinator has three kinds of state.

### 1. Rebuilt every poll

Local variables in `_async_update_data`: `detections` (last hour, newest first), `daily_count` (24 hours, by count), `notable` (24 hours, by `notability_score`), `seven_day_rare` (from `_build_rarest`), and `poll_events` (this poll's events from `_build_recent_events`, merged into the saved list). The `new_species` list comes from `_build_new_species_history()`, which reads the saved `_seen_species`, so it carries over between polls.

### 2. Saved in `.storage/`

| Field | Saved as | Loaded by |
|---|---|---|
| `_seen_species: dict[str, str]` | `haikubox.<serial>.seen_species` | `_async_setup` |
| `_sp_codes: dict[str, str]` | `haikubox.<serial>.sp_codes` | `_async_setup` |
| `_sci_names: dict[str, str]` | `haikubox.<serial>.sci_names` | `_async_setup` |
| `_last_seen: dict[str, str]` | `haikubox.<serial>.last_seen` | `_async_setup` |
| `_daily_counts: dict[str, dict[str, int]]` for the life of the box. `_baseline_ranks`, `_baseline_species_count` and `_baseline_items` are rebuilt from it. | `haikubox.<serial>.daily_counts` | `_async_setup`, which also rebuilds the baseline |
| `_event_buffer: list[dict]`, the last 50 detections behind `last_detection` | `haikubox.<serial>.recent_events` | `_async_setup` |
| `_last_by_class: dict`, the newest bird and newest bat detection, kept apart from the event list so a night of bats can't push out the last bird | `haikubox.<serial>.last_by_class` | `_async_setup` |
| `_seen_today: set[str]` and `_seen_today_date`, the species `first_of_day` has already announced on the box's current day | `haikubox.<serial>.seen_today` | `_async_setup` |

Each file is only written when its data changes, tracked with a dirty flag. The event list, for example, is only written when a poll adds a new detection.

`daily_counts` is by far the largest file (more than a megabyte for a box with a few years of history), so on Home Assistant 2025.12 and later it's serialized on a worker thread instead of the event loop (`Store(serialize_in_event_loop=False)`). The event loop keeps running while that happens, so the save is handed a shallow copy of `_daily_counts`. That's enough because days are only ever replaced, never edited in place. The other files are small and use the default.

### 3. Photos and audio on disk

Photos are saved as `/config/.haikubox_cache/<sp_code>.jpeg`, and audio clips under `audio/<serial>/` in the same folder. The integration serves that folder itself at `/haikubox/cache/`. The path is registered in `async_setup` after the folder is created, so it works on a new install without HA's `/local` (which only exists if `config/www` was there at startup). `ImageCache` reads the folder once at startup into an in-memory `_cached` set, so lookups after that don't touch the disk.

`AudioCache` trims each clip to the detection's window (see [api.md](api.md#audio-clips)), normalizes it and stores it as AAC (`<cid>.m4a`), since normalized FLAC came out 5-6x the size of the raw clip (the gain lifts the noise floor, and FLAC can't compress noise). Without ffmpeg it keeps Haikubox's raw FLAC. A background task started in `_async_setup` converts FLAC clips from older versions to AAC, keeping each file's mtime so the retention window still applies. The 1 GiB per-box size cap waits until that finishes, so it can't delete clips the conversion is about to shrink.

## Lifecycle

```mermaid
sequenceDiagram
    autonumber
    participant User
    participant HA as Home Assistant
    participant Init as __init__.py
    participant CF as config_flow.py
    participant Coord as HaikuboxCoordinator
    participant Sensor as sensor.py

    Note over HA: HA starts up
    HA->>Init: async_setup(hass, config)
    Init->>HA: register /haikubox/*.js static paths
    Init->>HA: add_extra_js_url with ?v=<version>
    Init->>HA: remove the old /local card loader, if any

    Note over User: User adds the integration
    User->>HA: Settings → Add → Haikubox
    HA->>CF: async_step_user(serial)
    CF->>CF: validate serial via /haikubox/<serial>
    CF->>HA: create entry {serial, device_name}

    HA->>Init: async_setup_entry(entry)
    Init->>Init: _migrate_unique_ids (idempotent)
    Init->>Coord: construct(hass, entry)
    Init->>Coord: async_config_entry_first_refresh()
    Coord->>Coord: _async_setup (load + warm) + first poll
    Init->>HA: entry.add_update_listener(_async_options_updated)
    Init->>HA: forward to sensor + binary_sensor platforms
    HA->>Sensor: async_setup_entry(entry)
    Sensor->>Coord: read coordinator (via runtime_data)
    Sensor->>HA: add sensor + binary-sensor entities

    loop Every 10 minutes
        HA->>Coord: _async_update_data()
        Coord->>Sensor: data dict ready (CoordinatorEntity notifies)
    end

    Note over User: User changes an option
    User->>HA: Settings → Devices & Services → Haikubox → Configure
    HA->>Init: options updated
    Init->>HA: async_reload(entry) (rebuilds the coordinator and polls)

    Note over User: User removes the integration
    HA->>Init: async_unload_entry(entry)
    Init->>HA: unload sensor platforms
```

Changing an option reloads the entry rather than just refreshing it. Some options (poll interval, audio, the windows) are read once when the coordinator is created, so a refresh wouldn't pick them up.

## Migration

[`_migrate_unique_ids`](../custom_components/haikubox/__init__.py) runs on every `async_setup_entry`. It renames 0.3.x unique IDs to their 0.4 names in the entity registry:

```python
_UNIQUE_ID_RENAMES = {
    "last_detected":     "last_detection",
    "notable_detection": "notable_species",
    "daily_top":         "daily_top_species",
    "yearly_top":        "yearly_top_species",
    "seven_day_rare":    "rarest_species",
}
```

It's safe to run every time. If the old ID isn't there (a new install, or already migrated), nothing happens. If the new ID already exists, it leaves both alone. `new_species` isn't in the table because its ID didn't change, and mapping it would break a working entity.

`daily_species` was removed in 0.4 and can't be migrated. Users are left with an orphaned entity they can delete.

The other migrations in `__init__.py` move 0.7's flat audio cache into per-serial folders, and move the cache to `config/.haikubox_cache` from its two older homes: `config/www/haikubox` (served through `/local`) and `config/haikubox` (up to 1.0.0). The second name was one a user might pick for a folder of their own, which is a problem since removing the last box deletes the cache folder outright. Only what the cache writes is moved (`*.jpeg` and the `audio` tree), so anything else in an old folder stays put, and so does the folder.

### Minimum HA version

`hacs.json` sets the minimum to Home Assistant 2025.4. The reason is the recorder statistics API used by [`statistics.py`](../custom_components/haikubox/statistics.py): `StatisticMeanType` and the `mean_type` field on `StatisticMetaData` arrived in 2025.4.0. On older versions the import fails and every poll fails with it. The code also passes `unit_class=None`, which only became a real `StatisticMetaData` field in 2025.11. Older versions ignore it.

That floor also covers two older requirements from 2024.12: `OptionsFlow.config_entry` became read-only (the options flow relies on the framework setting it), and the sections grid sizing API the cards use.

Some newer APIs are used where they exist, with a fallback for older versions. Each fallback only runs on an older Home Assistant, so test those changes on the minimum too (see [contributing.md](contributing.md#setup)):

| API | Since | Used for | Fallback |
|---|---|---|---|
| `UpdateFailed(retry_after=...)` | 2025.12 | Honoring `Retry-After` from `/detections` | A plain `UpdateFailed` |
| `Store(serialize_in_event_loop=False)` | 2025.12 | Saving `daily_counts` off the event loop | The default (serialize on the loop) |
| `DeviceEntry.config_entry_id` | 2026.8 | `device_trigger` checking for bat support; `config_entries` is deprecated from 2026.10 | `config_entries` |
| `async_get_device_by_identifier` | 2026.8 | Finding the device for `haikubox_event`; `async_get_device` is deprecated from 2026.9 | `async_get_device` |

Reconfigure finishes with `async_update_entry` and then `async_abort`, rather than `async_update_and_abort`, because `ConfigFlow` doesn't have that helper on 2025.4. The entry's update listener does the single reload.

## Custom cards

The two cards in `www/` are registered in `async_setup`:

- `haikubox-bird-card` ([www/haikubox-bird-card.js](../custom_components/haikubox/www/haikubox-bird-card.js)) shows one bird. It reads `attrs.detections[position - 1]` for every sensor. It supports HA's standard `tap_action`, plus a custom `show-list`, and the `{species}`, `{species_slug}`, `{sp_code}` and `{scientific_name}` tokens, which come from the bird being shown.
- `haikubox-bird-list-card` ([www/haikubox-details-card.js](../custom_components/haikubox/www/haikubox-details-card.js)) shows a ranked list with rows that expand. It reads `attrs.detections`. The bird card's ⓘ popup reuses it in `detail_only` mode.

The cards only read sensor state through the frontend's WebSocket connection. They know nothing about the coordinator or the API.

### How the cards get onto the page

`add_extra_js_url` adds the card URLs, with `?v=<version>` to bust the browser cache, to the page HTML. HA writes that list into `index.html` when it serves the page, and the frontend never loads anything added later. (Core has had a `frontend/subscribe_extra_js` push since 2024.7, but as of frontend 20260826 nothing subscribes to it.) HA serves pages from bootstrap stage 0, and stage-2 integrations like this one run `async_setup` well after that, so a page loaded during startup gets no cards from `add_extra_js_url`. That window is exactly when pages reload: the frontend reloads itself when it reconnects to a new backend version, so after an HA update every open dashboard does. A kiosk then shows "Custom element doesn't exist" until someone refreshes it.

Anything the integration registers (static paths, extra JS) only exists once `async_setup` has run, so the fix has to come from something HA already has at stage 0:

- **Lovelace resources.** [`card_resources.py`](../custom_components/haikubox/card_resources.py) keeps one storage-mode `module` resource per card, at the same `?v=` URL as the extra-JS entry. The resource list is HA's own storage, so a page loaded during startup still asks for the cards.
- **The browser cache.** Our static path isn't registered yet when that page asks, but the card files are served with HA's static `max-age` of 31 days, so a browser that has shown the cards before loads them from its cache without asking the server. Lovelace's error card waits on `whenDefined` and rebuilds once the element exists, so the card appears with no refresh.

Some details:

- **Same URL, one module.** The resource and the extra-JS entry share a URL, so a page that has both runs each module once. Setup updates the resources before calling `add_extra_js_url`, so no page can get a new extra-JS URL alongside an old resource URL. If one ever does, `_defineElement` skips a tag that's already defined.
- **Upgrades.** The first restart after an integration upgrade still has the old `?v=` in storage when the page loads, so that page runs the previous release's cards from cache until it's refreshed. That's the same as a dashboard left open across an upgrade (see "Cards show 🐦 instead of photos after an upgrade" in [troubleshooting.md](troubleshooting.md)), and better than no cards at all.
- **What it doesn't cover.** A browser that has never loaded the cards (or has cleared its cache), and resources kept in YAML (`resource_mode: yaml`, or `mode: yaml` before HA 2026.12), which are read-only to an integration. Both still need a refresh after a restart.
- **Writes.** Setup changes the resources only on a new install, on an upgrade, or to clean up a duplicate or a hand-added entry of the wrong type. Removing the last Haikubox deletes them.

0.9.0 through 1.0.0-rc1 closed the gap differently: they copied a loader into `config/www`, which `/local` serves from the first request, and registered it as a resource. HACS review turned that down, because the user's `www` isn't ours to write to, the copy outlives an uninstall, and `/local` is served without authentication. [`legacy_card_loader.py`](../custom_components/haikubox/legacy_card_loader.py) deletes the file and that resource on every setup. 1.0.0rc2 shipped with no workaround at all, which is how the kiosk case turned up.

A second failure looks the same in the browser. HA's app bundle installs a scoped custom element registry polyfill, which replaces `window.customElements` with a registry of its own, and Lovelace looks cards up there. `index.html` starts the app bundle and the `add_extra_js_url` modules in parallel, so a card module can run first and define its elements on the native registry, which the polyfill's `get()` and `whenDefined()` never see. The card then shows "Custom element doesn't exist" on any page load where the card wins the race (on older WebKit, Safari and iPadOS before 26, that was every reload).

`_defineElement` in each card module handles it. HA installs the polyfill before it defines `<home-assistant>`, so the card waits on `whenDefined("home-assistant")` from the registry it defined on, and if `window.customElements` has changed by then, defines the same class again on the new one. The polyfill accepts a class that's already on the native registry (it reuses that definition instead of adding a stand-in), so the element Lovelace creates is the real card either way. Lovelace's pending `whenDefined` resolves and it rebuilds the error card.

### Card robustness

- **Entity picker filter.** The editors only offer Haikubox sensors with a `detections` list.
- **Broken images.** A photo that fails to load is replaced with the 🐦 placeholder, so the browser's broken-image icon never shows.
- **Relative time.** A 60-second timer, started in `connectedCallback`, rewrites just the "5m ago" text. There's no full re-render, so images don't flicker and open rows don't collapse.
- **`setConfig` / `set hass` order.** HA normally calls `setConfig` before `set hass`, but during a dashboard reload `set hass` can come first. `_render` and `_handleTapAction` return early when there's no config yet, instead of throwing and leaving the card stuck on HA's error card.
- **Loading twice.** If a card's JS runs twice on the same page (a cache hiccup during an upgrade, or YAML resources that still list the old loader), the second run skips `customElements.define` for elements that already exist and doesn't add a second card-picker entry.

## Automation events

The coordinator fires one bus event, `haikubox_event`, with a `type` field of `new_species`, `unusual_visitor`, `watched_species`, `first_of_day` or `bat_activity`. HA does the same with `deconz_event` and `bthome_ble_event`. `_fire_detection_events` runs at the end of `_async_update_data`, after the lookup tables are updated:

- **`new_species`** fires for species in `newly_seen`, the ones added to the first-seen log this poll. A new install doesn't fire, because the seed fills `_seen_species` first. The history reconcile logs species quietly, with one exception: a species whose first day in the history is yesterday, and that's in this poll's recent window, is left to the live check and fires. It was first heard after the last poll before midnight, and yesterday's counts arrived in the same poll that hears it again.
- **`unusual_visitor`** fires for species that are in the recent window now but weren't last poll (`current_recent − _prev_recent_species`), and that had been gone at least `absence_days`. `_prev_recent_species` starts as `None`, so the first poll after a restart only records a starting point. Because it only fires when a species first appears, a bird that stays for several polls fires once.
- **`watched_species`** fires when a species on the watch list enters the recent window. The watch list is the options flow's pick list plus any typed-in names. It uses the same first-appearance check as `unusual_visitor`. A brand-new watched bird fires both `new_species` and `watched_species`.
- **`first_of_day`** fires from `_async_fire_first_of_day`, after today's `/daily-count` is fetched, for each species in it that isn't in `_seen_today` yet. That count is complete and keyed to the box's local day, so unlike the other events it doesn't depend on the ≤5-per-species `/detections` sample, which only supplies the payload when it has the species. `_seen_today` resets when the date changes. The first evaluation of a session is quiet if it has to start a new set (a new install, or a restart onto a new day), and so is a date change caused by the box zone resolving late. A poll whose today fetch fails skips it.

[`device_trigger.py`](../custom_components/haikubox/device_trigger.py) offers them as device triggers (`TRIGGER_TYPES`, plus `BAT_TRIGGER_TYPES` with bat support on). `async_attach_trigger` hands off to HA's own event trigger (`homeassistant.components.homeassistant.triggers.event`), filtered on `haikubox_event`, `device_id` and `type`. The device trigger is just a filter on the event, not a separate listener.

The five blueprints are in `blueprints/automation/haikubox/` at the repo root. They also serve as examples of the event fields: photo, reference-link buttons, `lifetime_species_count` and `audio_url`. Every event carries all of those fields. An integration can't install blueprints for the user, so they're imported by URL (see [automations.md](automations.md)).

## Design decisions

- **One coordinator for everything.** All sensors share one `DataUpdateCoordinator`. Updating any entity refreshes them all, which is what makes the custom polling automation in [advanced.md](advanced.md) work.
- **`_unrecorded_attributes = {"detections"}`** on every sensor. The lists can have 50 or more records. Recording them on every state change would bloat the database and trigger HA's attribute size warnings. The cards still read them from the live state.
- **Migration runs every setup.** There's no "already migrated" flag to maintain. The shim just checks the registry.
- **Seeding `_seen_species`.** A new install logs every species in the downloaded history with the first day it appears, then adds the species from the last 24 hours that no completed day holds yet. Otherwise every bird would show up as new on the first day. See [sensors.md](sensors.md). `last_detection` doesn't need a seed, because its list fills from the first poll.
- **The box's time zone decides what "today" is.** The coordinator's today is `dt_util.now(await self._async_box_tz()).date()`, using the time zone from `/haikubox/<serial>` (HA's time zone until that's known). It sets the rarity window, the 7-day rarest window, the daily sensors, and which `/daily-count` dates to ask for. `/daily-count` is keyed by the box's local date, and using UTC ran ahead of the box every evening and caused 400 errors (issue #16). Recent-window checks compare instants, so they stay in UTC.
- **Lists that should survive are saved.** `last_detection.detections` (the last 50 detections) and `new_species.detections` (the last 50 first-time species) are saved and survive restarts and outages, so the bird card always has something to show once the box has any history. `notable_species` is a 24-hour window on purpose: going `unknown` after a day of silence is how you notice the box is down (issue #62).
- **Notability is adjustable.** `notable_species` ranks by `notability_score = w · rarity_score + (1 − w) · recency_score`, and `w` is a 0–100% slider in the options flow. Changing it reloads the entry, so the ranking updates right away.
- **Cards read state, not the coordinator.** Card YAML can be copied to another Home Assistant install and works as long as the sensors exist.
