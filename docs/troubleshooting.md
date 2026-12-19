# Troubleshooting

## Setup rejects my serial number

When you add the integration, it checks your serial with Haikubox. There are two possible errors:

- **No shared Haikubox found for that serial.** Haikubox answered, but doesn't know a shared box with that serial. Either the serial is wrong or the box isn't shared.
- **Could not reach the Haikubox API.** Home Assistant couldn't connect to Haikubox. Check the internet connection on your Home Assistant machine.

For *No shared Haikubox found*:

1. **Check the serial.** It's a hex code, and its length depends on the model (for example `100000003d7c9f2b`). The easiest place to find it is your public URL, `https://birds.haikubox.com/listen/<serial>`, which appears once sharing is on. Some boxes have the serial printed on the base, but newer ones may not.
2. **Turn on sharing.** Boxes aren't shared by default, and Haikubox won't answer for a box that isn't shared, even with the right serial.
   1. Log in to [listen.haikubox.com](https://listen.haikubox.com).
   2. Turn on **Share your haikubox with friends**. Your public URL appears once it's on, which confirms the setting took and shows your serial.
   3. Try adding the integration again.

The integration only uses Haikubox's public API, so sharing has to stay on for it to work.

The same page has a **Make Private: Hide this Haikubox on the map** setting. That only controls the public map at birds.haikubox.com and has no effect on this integration. The one that matters is **Share your haikubox with friends**.

## Sensors are empty right after installing

Most sensors fill in on the first poll, within about 10 minutes, as long as your box has heard something in the last 24 hours. Some take longer:

- `recent_detections_1_h` is empty during any hour the box doesn't hear anything.
- `last_detection`, `notable_species` and `new_species` fill in on the first poll if the box has heard anything in the last 24 hours.
- `top_species_today` and `detections_today` fill in on the first poll.
- `top_species_last_12_months` needs your box's history. On a new install the integration downloads it a month at a time, gently enough not to hammer Haikubox's servers. The last 12 months take an hour or two. `notable_species` and `rarest_species_7_d` get more accurate as it fills in.
- `rarest_species_7_d` only needs the last week of history, which comes with the first poll.
- `lifetime_species_count` starts with the species heard in the last 24 hours and grows from there. The integration can only see back 24 hours on the first day, so a species first heard in that window gets its earliest time in that window as its "first heard" date.

## `last_detection` or `notable_species` shows `unknown`

These two behave differently:

- **`last_detection`** is kept through restarts and outages, and always shows the last bird heard (or bat, with bat support on), however long ago. It's only `unknown` before your box's first ever detection. If it's `unknown` on a box that has been running a while, check the Home Assistant logs.
- **`notable_species`** only looks at the last 24 hours, so it's `unknown` whenever the box hasn't heard anything in that time. That usually means the box is offline. Check the Haikubox app to see if it's still hearing birds.

## Bird counts dropped after upgrading

If your Haikubox hears bats, earlier versions counted them as birds. Bird counts now leave bats out, so today's totals, top species, lifetime species and the long-term statistics can drop when you upgrade, and the statistics graph shows a one-time step. Turn on **Bat support** with **Reconfigure** to see the bats on their own sensors. See [bats.md](bats.md).

## Cards don't show up in the card picker

The cards install themselves, so you don't need to add them under dashboard resources. If they aren't in the card picker after installing:

1. Restart Home Assistant. The cards are set up when the integration loads.
2. Force-refresh your browser (**⇧⌘R** or **Ctrl-F5**).
3. Look in **Settings → System → Logs** for Haikubox errors. If the integration didn't load, the cards weren't set up either.

## Cards show "Custom element doesn't exist" after a restart

Home Assistant starts serving the dashboard before integrations like this one have finished loading, and an open dashboard reloads itself when Home Assistant restarts after an update. A dashboard that reloads in that gap gets a page without the cards.

The integration adds both cards to your dashboard resources (**Settings → Dashboards → ⋮ → Resources**, as `/haikubox/haikubox-bird-card.js` and `/haikubox/haikubox-bird-list-card.js`), so a browser that has shown the cards before loads them from its cache and they appear on their own once the page has loaded. That's what keeps a kiosk or wall tablet working across a Home Assistant update. You don't need to edit those entries. Setup updates them on every upgrade and adds them back on the next restart if they're deleted, and removing the integration takes them out.

A refresh is still needed after a restart in these cases:

- **A browser that has never shown the cards**, or whose cache was cleared.
- **The first restart after upgrading this integration.** The page loads the previous version's cards from the cache, and a refresh gets the new ones.
- **Dashboard resources kept in YAML**, i.e. `resource_mode: yaml` under `lovelace:` in `configuration.yaml` (`mode: yaml` before Home Assistant 2026.12). An integration can't change those resources, so the cards only arrive with `index.html`. For a kiosk on such a setup, have the kiosk app reload the page periodically.

Versions 0.9.0 through 1.0.0-rc1 used a loader they copied to `config/www/haikubox-card-loader.js` and added to your dashboard resources. An integration shouldn't write into `config/www` (the copy outlives an uninstall, and everything there is served without authentication), so newer versions delete that file and its resource on startup. If your resources are kept in YAML and you listed `/local/haikubox-card-loader.js` under `resources`, remove that entry.

If the error is still there after a refresh, see [Cards don't show up in the card picker](#cards-dont-show-up-in-the-card-picker).

## Cards show 🐦 instead of photos after an upgrade

If a dashboard was open while you upgraded the integration, cards may switch to the 🐦 placeholder. The open page is still running the old card code, which doesn't understand the new version's data. Force-refresh the page (**⇧⌘R** or **Ctrl-F5**) and the photos come back.

## The audio cache shrinks after an upgrade

Versions up to 1.0.0 saved call recordings as normalized FLAC. Turning up a quiet clip turns up its background hiss too, and FLAC can't compress hiss, so each clip took about 350 KB (3-second clips) or 1.6 MB (the 30-second clips some boxes send). Newer versions save AAC (`.m4a`) instead, about a sixth of the size. After the upgrade, the integration converts the clips it already has in the background, one at a time, so the cache in `config/.haikubox_cache/audio/` shrinks over the next few minutes (about 1,500 clips took 8 minutes on a Mac; a Raspberry Pi is slower). Each clip keeps its age, so it's deleted when it would have been anyway. Clips that haven't been converted yet keep playing in the meantime.

## Entity IDs don't match the docs

The examples use my box's name, "Bird Shazam". Your sensors will be named after your box instead, for example `sensor.backyard_box_last_detection`.

The rest of the ID comes from the entity's name, e.g. "Top species (today)" becomes `top_species_today`, and the docs show the IDs a new install gets. Home Assistant sets the ID once, when the entity is first created, and never changes it, so an install that's older than a sensor rename keeps the old ID. To find the real ID, open the entity from the device page and check its settings. You can rename it there to match the docs, but anything that already uses the old ID (dashboards, automations) has to be updated by hand.

## Upgrading from 0.3.x

0.4.0 renamed most sensors. Your existing sensors are moved to the new names automatically and keep their history. The exception is `daily_species`, which was removed. Change any automations or cards that used it to `top_species_today`, which has the same list.

## Filing a bug report

Open the Haikubox device page and choose **⋮ → Download diagnostics**. The download is a snapshot of the integration's state, including the latest poll's data. The serial number is removed, so it's safe to attach.

**Debug logs.** The quickest way to get them is **Settings → Devices & services → Haikubox → ⋮ → Enable debug logging**. Reproduce the problem, then choose **Disable debug logging**, and Home Assistant downloads the log.

To keep debug logging on across restarts (e.g. for a problem during startup), add this to `configuration.yaml` and restart:

```yaml
logger:
  logs:
    custom_components.haikubox: debug
```

Remove it again afterwards, since debug logging is chatty.

Then [open an issue](https://github.com/eklundjon/ha-haikubox/issues/new/choose) and attach both. The bug report form asks for your Home Assistant and integration versions too.
