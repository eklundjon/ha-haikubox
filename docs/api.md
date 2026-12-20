# Haikubox API usage

This page lists every network request the integration makes: which endpoint, when, with what parameters, and what happens to the response. It's meant for debugging, estimating request volume, or understanding what happens when Haikubox is down.

The integration only reads. It uses the public Haikubox API and the Haikubox image bucket on S3, and never writes anything back.

## Endpoints

| Endpoint | When | Auth | Response |
|---|---|---|---|
| `GET https://api.haikubox.com/haikubox/<serial>` | Setup and reconfigure; for the box's time zone, until a poll gets one (once a day while the reply has no usable zone) | None | `{ "haikuboxName": "<name>", "tz": "<IANA tz>", … }` |
| `GET https://api.haikubox.com/haikubox/<serial>/detections?hours=24` | Once per poll | None | `{ "detections": [ {cn, sn, spCode, dt, wav, offset}, … ] }` |
| `GET https://api.haikubox.com/haikubox/<serial>/daily-count?date=<YYYY-MM-DD>` | Today and any newly finished days each poll, plus a one-time history download | None | `[ { "bird": "<name>", "count": <int> }, … ]`, or `404` for days before the box was installed |
| `GET https://haikubox-images.s3.amazonaws.com/<sp_code>.jpeg` | Once per species | None | JPEG |

All requests use Home Assistant's shared `aiohttp` session (`async_get_clientsession(hass)`). There are no auth headers. The serial in the URL is all Haikubox needs.

Code: [`api.py`](../custom_components/haikubox/api.py) has all the api.haikubox.com calls. [`const.py`](../custom_components/haikubox/const.py) has the URLs and intervals, [`coordinator.py`](../custom_components/haikubox/coordinator.py) runs the poll, [`config_flow.py`](../custom_components/haikubox/config_flow.py) handles setup, and [`image_cache.py`](../custom_components/haikubox/image_cache.py) and [`audio_cache.py`](../custom_components/haikubox/audio_cache.py) fetch media.

## One poll

```mermaid
sequenceDiagram
    autonumber
    participant HA as Home Assistant scheduler
    participant Coord as HaikuboxCoordinator
    participant API as api.haikubox.com
    participant S3 as haikubox-images S3
    participant Store as HA .storage JSON
    participant Sensors as Sensor entities

    Note over Coord,Store: _async_setup (once, before the first poll):<br/>load 7 .storage files + warm caches
    HA->>Coord: _async_update_data() - every 10 min

    Coord->>API: GET /daily-count?date - today
    API-->>Coord: today's species counts so far
    Coord->>API: GET /daily-count?date - newly-completed day(s) + backfill chunk
    API-->>Coord: per-day species counts, bats included (404 before install date)
    Note right of Coord: aggregate the trailing 365 days<br/>into the rarity baseline<br/>(today's counts if no day has data yet)
    Coord->>Store: save daily_counts (if changed)

    Coord->>API: GET /detections?hours=24
    API-->>Coord: 24-hour detections list
    Note right of Coord: filter by dt > now - 1h<br/>for the recent window

    loop For each new sp_code seen
        Coord->>S3: GET sp_code.jpeg
        S3-->>Coord: JPEG bytes
        Coord->>Store: write to /config/.haikubox_cache
    end

    Coord->>Store: persist any changed lookup or store
    Coord-->>Sensors: data dict for all entities
    Sensors->>HA: state and attributes updated
```

Requests run one after another. The `/daily-count` and `/detections` calls could run in parallel, but Haikubox responds quickly enough that it hasn't been worth it. History downloads are spaced out on purpose (`BACKFILL_REQUEST_DELAY`) so a new install doesn't hit the API in a burst.

## `GET /haikubox/<serial>`: device info

**Code:** `async_get_device_info` in [`api.py`](../custom_components/haikubox/api.py) for setup, and `HaikuboxApiClient.async_box_tz` for the time zone.

During setup there are three possible outcomes:

- `200`: the serial is good and the entry is created.
- Any other status: `invalid_serial` ("No shared Haikubox found for that serial").
- No response at all: `cannot_connect` ("Could not reach the Haikubox API").

Keeping those last two apart lets the user know whether to check their serial or their network.

`haikuboxName` from the response becomes the device name, for example "Bird Shazam". If it's missing, the name is `Haikubox <serial>`. The user can rename the device afterwards.

After setup the name is stored in `entry.data[CONF_DEVICE_NAME]`, and this endpoint is only called again for the time zone or if the user reconfigures.

## `GET /haikubox/<serial>/detections?hours=24`: detections

**Code:** `HaikuboxApiClient.fetch_detections` in [`api.py`](../custom_components/haikubox/api.py), called once per poll by the coordinator's `_async_update_data`.

`hours` can be 1 to 24. The integration always asks for 24, once per poll. Everything else comes from that one response by filtering on each item's `dt`: the 1-hour `recent_detections`, the `last_detection` event list and new-species tracking.

`_normalise_detections` in [`normalize.py`](../custom_components/haikubox/normalize.py) then:

1. Drops `soundscape` entries, which aren't birds.
2. Merges the list into one record per species, adding up the counts and keeping the latest `dt` as `last_seen`.
3. Renames the fields:

| API field | Integration field |
|---|---|
| `cn` | `species` (common name) |
| `sn` | `scientific_name` |
| `spCode` | `sp_code` |
| `dt` | `last_seen` (ISO 8601) |

Records are sorted newest first. `_apply_rarity_scores` then adds `rarity_score` and `yearly_rank` from the rarity baseline (below).

### The recent window

`_filter_by_dt(raw, threshold)` keeps the raw items with `dt` within the last `RECENT_WINDOW_HOURS` (1 by default). That filtered list is normalized separately from the 24-hour list. Filtering happens first so that `count` on `recent_detections` means "times heard in the last hour", not "in the last 24 hours".

On a bird-and-bat box, the feed mixes bats in with birds, in the same shape. The poll splits them off first by species code, so everything in the table below except `last_detection` and the bat entries sees birds only. See [bats.md](bats.md#how-bats-are-recognized).

Both the integration's clock and `dt` are in UTC. `dt` is parsed with `datetime.fromisoformat`, which accepts a trailing `Z` on Python 3.11 and later. A `dt` with no time zone is assumed to be UTC, and a missing or unreadable `dt` is skipped.

| Sensor or feature | Data used |
|---|---|
| `recent_detections`, new-species tracking | Items from the last hour |
| `daily_count`, `daily_top_species`, `notable_species`, the first-install `_seen_species` seed | All 24 hours |
| `last_detection.detections` | A saved list of the last 50 detections, topped up from each poll's 24-hour data |
| `last_bird_detection`, `last_bat_detection`, bat `new_species` and `bat_activity` | The bats in the 24-hour data, with bat support on |
| `new_species.detections` | The saved `_seen_species` log |

### Request volume

One `/detections` call per poll, so 144 a day per box at the default 10 minutes. The interval can be anything from 5 to 60 minutes (see [advanced.md](advanced.md)). On top of that there's about one `/daily-count` call a day once history is downloaded, and one image per species, ever.

A new install also downloads its history. It fetches `RARITY_BACKFILL_CHUNK` (30) days per poll until it has a year, then `HISTORY_BACKFILL_CHUNK` (10) days per poll for anything older, with `BACKFILL_REQUEST_DELAY` between requests, back to the day the box was installed. The first year takes an hour or two and older history longer.

### Audio clips

Each item's `wav` is a presigned URL to a FLAC recording, good for about an hour, and `offset` is where the detection starts inside that file, in seconds. The files come in two shapes, roughly by box generation:

- 16-character serials: one 3-second file per detection on AWS S3, `offset` always 0.
- 12-character serials and bird-and-bat boxes: 30-second files on Backblaze B2, named `<serial>_<epoch>.flac`, which several detections can share. `offset` points at the 3-second window BirdNET flagged. (Bat clips on those boxes are 3 seconds at 192 kHz, `offset` 0.)

`clip_ref` in [`normalize.py`](../custom_components/haikubox/normalize.py) appends a positive `offset` to the URL as a media fragment (`…flac?…#t=14`), so it travels with `wav` through the coordinator without a second field. [`audio_cache.py`](../custom_components/haikubox/audio_cache.py) splits it off before downloading, then has ffmpeg measure the peak and encode only that window plus a second either side (`AUDIO_TRIM_PAD_S`). The cache key is the object path plus the offset, so two detections in one file get a clip each. With offset 0 the key is the path alone, the same as before trimming existed. Without ffmpeg the whole file is kept, untrimmed.

A clip download that runs past `MAX_CLIP_DOWNLOAD_BYTES` (32 MiB) is dropped; the largest real clips are about 1 MB. An ffmpeg run that goes past `AUDIO_FFMPEG_TIMEOUT_S` (30 s) is killed, as it should take well under a second. A measurement that fails or times out counts as no level, and a failed encode keeps the raw FLAC, so a stuck ffmpeg costs one clip's normalization, not the poll.

## `GET /haikubox/<serial>/daily-count?date=<YYYY-MM-DD>`: daily counts

**Code:** `HaikuboxApiClient.fetch_daily_count` in [`api.py`](../custom_components/haikubox/api.py), called for today by `_async_update_data` and for past days by `_ensure_daily_counts`.

Returns one calendar day's count per species as `[{bird, count}]`. A day with no detections returns `404` ("No detections for this date."), not an empty list: before the box existed, a day it was offline, and today before the first detection all look the same. The useful part is that it accepts any past `date`, so the integration can build its own rolling 12-month rarity baseline. The alternative, `/yearly-count`, covers the calendar year: it resets every January 1st, and rarity drifts as the year goes on.

**Storage.** Daily counts are saved in `.storage/haikubox.<serial>.daily_counts` as `{ "YYYY-MM-DD": { species: count } }`. Only finished days are stored, and they're kept for the life of the box. Each poll, `_ensure_daily_counts`:

1. Fetches any days that have finished since the last run, newest first, until it reaches days it already has.
2. Fetches older history toward the install date, `RARITY_BACKFILL_CHUNK` (30) days per poll until `RARITY_WINDOW_DAYS` is covered, then `HISTORY_BACKFILL_CHUNK` (10) per poll, spaced by `BACKFILL_REQUEST_DELAY`. A `404` usually means the box didn't exist yet, but an offline day looks the same. After `BACKFILL_STOP_AFTER_404` (14) 404s in a row older than anything stored, the download is marked complete. Fourteen is enough to get past an outage of several days and keep going.
3. Saves once if anything changed. A `try/finally` keeps partial progress if a download is interrupted. Once history is complete, that's about one write a day.

**Scoring.** `_rebuild_baseline` adds up the last `RARITY_WINDOW_DAYS` (365) of stored counts and turns them into a species → rank map with `_ranks_from_counts`. Rarity is the rank divided by the number of species: ranked 50th of 200 scores 0.25. A species that isn't in the map scores 1.0, the same as the rarest species that is. Because the window rolls, a species' score doesn't jump at New Year.

**Failures.** `_async_setup` loads `_daily_counts` and rebuilds the baseline at startup, so rarity works right away after a restart. A `404` or empty response means no data for that day and isn't an error. Any other failure during the history download (a `429`, a 5xx, a timeout, a connection error) stops the download until the next poll, and doesn't count toward the 404 limit, so a rate limit or an outage on Haikubox's side can't be mistaken for the install date. The poll raises `UpdateFailed` only when there's no baseline and a download failed, i.e. a new install whose first history download, or today's count, didn't come through. The sensors are unavailable until Home Assistant's automatic retry succeeds. A box with no completed day of detections in the rarity window (usually one set up on its first day) ranks from today's counts until a day completes. Before its first detection there's nothing to rank, and the poll goes ahead without a baseline.

## Images

**Code:** [`image_cache.py`](../custom_components/haikubox/image_cache.py)

Photos come from `https://haikubox-images.s3.amazonaws.com/<sp_code>.jpeg`, a public bucket.

Each species is downloaded once:

1. For each detection, the coordinator calls `ImageCache.async_fetch(sp_code)`.
2. If the code is already in the in-memory `_cached` set, the local URL comes back without a request.
3. Otherwise the JPEG is downloaded, written to a temporary file and moved into place as `/config/.haikubox_cache/<sp_code>.jpeg`, and added to `_cached`. The move means a crash mid-write can't leave a truncated photo to be served from then on; `_index` deletes a leftover temporary file at startup.
4. `image_url` becomes `/haikubox/cache/<sp_code>.jpeg`. That path is served by the integration itself (registered in `async_setup`, after creating the folder), so it works offline and doesn't depend on HA's `/local`.

If the download fails, `async_fetch` returns the S3 URL instead. The card can still show the photo, and the next poll tries to save it again. `url_for(sp_code)`, used by `_build_today_top` and `_build_baseline_top`, does the same thing without downloading.

The cache folder is scanned once at startup (`async_init` → `_index`). After that, every lookup is an in-memory check.

## Polling

| Constant | Value | Where |
|---|---|---|
| `DEFAULT_SCAN_INTERVAL` | 600 s (10 min); adjustable 5–60 min | [`const.py`](../custom_components/haikubox/const.py) |
| `RECENT_WINDOW_HOURS` | 1 h; applied by the integration, not sent to the API; adjustable 1–24 h | [`const.py`](../custom_components/haikubox/const.py) |
| `DAILY_WINDOW_HOURS` | 24 h | [`const.py`](../custom_components/haikubox/const.py) |

Each poll asks for 24 hours of data, so a missed poll loses nothing: the next one picks up the same detections. 24 hours is the most the API allows.

The poll interval and recent window are in the options flow's **Advanced** section, along with the rarity and new-species windows (see [advanced.md](advanced.md)). For polling on a schedule, or outside 5–60 minutes, turn off Home Assistant's **Enable polling for updates** and refresh from an automation (also in advanced.md).

## Failure handling

| Failure | What happens |
|---|---|
| `/detections` fails (connection error, timeout, error status, or a reply that isn't a JSON object) | `_async_update_data` raises `UpdateFailed`, and sensors are unavailable until the next good poll |
| `/detections` fails with a `Retry-After` header (usually a `429`) | Same, and on Home Assistant 2025.12 and later the next poll waits as long as the header asks, capped at an hour. A delay shorter than the poll interval is ignored, since Home Assistant would otherwise poll sooner than usual. |
| `/daily-count` returns `404` | No data for that day, or the box didn't exist yet. Not an error. |
| `/daily-count` fails during history download (`429`, 5xx, timeout, connection error, unreadable reply) | Warning logged, download stops until the next poll, progress is saved, the 404 count isn't advanced, and the baseline is rebuilt from saved history |
| Today's `/daily-count` fails | Today's figures (detections and species today, diversity, the bat counts) are `unknown` for the poll, not 0, which the recorder would take as a counter reset. `rarest_species` counts today from the 24-hour `/detections` sample instead. |
| No completed day with detections, and a download failed | `UpdateFailed`; sensors unavailable until the next good poll. HA retries a new install's first refresh automatically. |
| No completed day with detections yet (a box set up today) | Rarity ranks from today's counts until a day completes; before the first detection there's nothing to rank |
| Image download returns non-200 | Card uses the S3 URL; the next poll tries to save it again |
| Image download raises or times out, runs past `MAX_IMAGE_DOWNLOAD_BYTES` (10 MiB), or the photo can't be saved (a disk error) | Same, and it's logged at DEBUG |
| `/haikubox/<serial>` fails after setup (the time zone lookup) | HA's time zone is used and the next poll asks again. A reply with no usable zone is asked again the next day. |
| `/haikubox/<serial>` returns non-200 during setup | `invalid_serial` ("No shared Haikubox found"); no entry created |
| `/haikubox/<serial>` can't be reached during setup (connection error, timeout, unreadable reply) | `cannot_connect` ("Could not reach the Haikubox API"); no entry created |

Failed requests aren't retried within a poll. The next poll tries again. `HaikuboxApiClient` turns every failure into `HaikuboxApiError`, with the HTTP status and `Retry-After` when there are any, so the coordinator has one error to catch.

## Diagnostics

The diagnostics download ([`diagnostics.py`](../custom_components/haikubox/diagnostics.py)) includes the coordinator's data and the entry's data, with the serial removed. It's safe to attach to a bug report.
