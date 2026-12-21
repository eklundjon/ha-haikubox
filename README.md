# Haikubox for Home Assistant

<!-- ha-marketplace:exclude-start -->
[![HACS Default](https://img.shields.io/badge/HACS-Default-41BDF5.svg)](https://www.home-assistant.io/integrations/marketplace/)
[![HA Version](https://img.shields.io/badge/Home%20Assistant-2025.4+-blue.svg?logo=homeassistant)](https://www.home-assistant.io)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
<!-- ha-marketplace:exclude-end -->

This is a Home Assistant integration for the [Haikubox](https://www.haikubox.com/) bird detector. It shows what your box has been hearing, keeps daily and yearly species counts, points out unusual visitors, and comes with two dashboard cards that show bird photos.

**Before you start:**

- **Turn on sharing for your Haikubox.** The integration reads the public Haikubox API, which can't see a box that isn't shared, and sharing is off by default. It takes a minute at listen.haikubox.com, and that's also where you get the serial number setup asks for. See [Turn on sharing](#turn-on-sharing).
- **Home Assistant 2025.4 or later.**
- If your Haikubox hears bats as well as birds, tick **Bat support** during setup.

## Features

- **Recent detections.** Species heard in the last hour, updated every 10 minutes.
- **Last detection.** The most recent bird (or, with bat support on, bat) the box heard. It keeps its value through restarts and quiet spells.
- **Notable species.** The most interesting bird of the last 24 hours, scored on how rare it is at your box and how recently it was heard. You can adjust the balance between the two in the integration's options.
- **New species.** Birds heard for the first time ever on your box.
- **24-hour counts.** Total detections and top species over the last day.
- **Top species and rarest species.** The most common birds over the last 12 months and the last 24 hours, and the rarest bird of the last week.
- **Long-term history.** The integration loads your box's full daily history into Home Assistant's Statistics, so the built-in Statistics graph card can chart years of detections. No Grafana required.
- **Dashboard cards.** A single-bird photo card and a ranked list card. Tap a list row to see a bigger photo, a Wikipedia description, and links to eBird, All About Birds and the Macaulay Library.
- **Play the call.** A play button on the cards plays the detection's recording in your browser. This is off by default. Turn it on in the integration's options.
- **Automations.** Device triggers for new species, unusual visitors, species you're watching for and the first detection of each species each day, plus five blueprints for photo notifications and playing a call on a speaker ([one-click import](https://github.com/eklundjon/ha-haikubox/blob/main/docs/automations.md#importing-a-blueprint)).
- **Watched species.** Pick birds you want to hear about and get a trigger when one shows up.
- **Bats.** On a bird-and-bat Haikubox, turn on bat support for bat sensors, a bat list card and a "bat activity" trigger. Bird counts never include bats ([details](https://github.com/eklundjon/ha-haikubox/blob/main/docs/bats.md)).
- Bird photos are cached locally, so cards keep working if the Haikubox servers are down.

## Quick start

<!-- ha-marketplace:exclude-start -->

### Install

It's in the default catalog of the Marketplace (and of HACS before it), so you can find it by name. The badge opens it directly:

[![Open this repository in your Home Assistant instance.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=eklundjon&repository=ha-haikubox&category=integration)

**Marketplace (Home Assistant 2026.11 and later)**

Go to Settings → **Marketplace**, search for **Haikubox**, open it and install it. If Home Assistant needs a restart before the integration can load, a repair notice says so.

**HACS (Home Assistant before 2026.11)**

Search HACS for **Haikubox**, open it, click **Download**, and restart Home Assistant. When you update Home Assistant to 2026.11 or later, it moves to the Marketplace along with everything else HACS installed, and keeps getting updates.

**Manual**

1. Copy the `custom_components/haikubox` folder into your Home Assistant `config/custom_components/` folder.
2. Restart Home Assistant.

<!-- ha-marketplace:exclude-end -->

### Turn on sharing

The integration reads from the public Haikubox API, which only knows about boxes whose owners have shared them. Sharing is off by default, so turn it on first:

1. Log in to [listen.haikubox.com](https://listen.haikubox.com).
2. Turn on **Share your haikubox with friends**.
3. The site now shows your public URL, `https://birds.haikubox.com/listen/<serial>`. Copy the serial from the end of it. It's a hex code, and its length depends on the model (for example `100000003d7c9f2b`). Some boxes have the serial printed on the base, but newer ones may not, so the URL is the safest place to get it.

### Add the integration

1. Go to **Settings → Devices & Services → Add Integration**.
2. Search for **Haikubox**.
3. Paste your serial number. If your Haikubox hears bats as well as birds, tick **Bat support** (see [docs/bats.md](https://github.com/eklundjon/ha-haikubox/blob/main/docs/bats.md)). You can change this later with **Reconfigure**.

The integration checks the serial with Haikubox and creates a device named after your box (mine is "Bird Shazam"). Its sensors are listed in [docs/sensors.md](https://github.com/eklundjon/ha-haikubox/blob/main/docs/sensors.md).

If you see *No shared Haikubox found for that serial*, check that the serial is right and that sharing is turned on. *Could not reach the Haikubox API* means Home Assistant couldn't connect to Haikubox at all. See [docs/troubleshooting.md](https://github.com/eklundjon/ha-haikubox/blob/main/docs/troubleshooting.md) for more.

### Add a card

The cards install themselves, including their dashboard resources, so there's nothing to add by hand. The simplest card is:

```yaml
type: custom:haikubox-bird-card
entity: sensor.bird_shazam_last_detection
```

The full card reference, including the list card and tap actions, is in [docs/cards.md](https://github.com/eklundjon/ha-haikubox/blob/main/docs/cards.md).

### Long-term history

To chart your box's history, add a **Statistics graph** card. The statistic IDs use your serial in lowercase: `haikubox:box_<serial>_daily_detections` (detections per day) and `haikubox:box_<serial>_daily_species` (species per day).

```yaml
type: statistics-graph
title: Detections per day
chart_type: bar
period: day
stat_types: [change]
entities:
  - haikubox:box_<serial>_daily_detections
```

## Tested with

These boxes have been polled continuously on the author's Home Assistant (checked December 2026). The hardware type and firmware are what Haikubox reports for each box.

| Box | Hardware, firmware | Whose | What's verified |
|---|---|---|---|
| 16-character serial | `haikubox`, 2.21 | the author's | every bird feature |
| 12-character serial | `hp`, 6.3.1EN260527 | a family member's, shared | every bird feature |
| 12-character serial, birds and bats | not known | a nature center's, public | bats (October 2026) |

The two serial formats behave the same in the integration. Their recordings come from different hosts (a 12-character box's is a 30-second clip that contains the detection), and the play button handles both. Only a bird-and-bat box reports bats, and only with **Bat support** ticked.

Any other Haikubox should work as long as it's shared, since every box answers the same public API. If yours doesn't, please [open an issue](https://github.com/eklundjon/ha-haikubox/issues) with its diagnostics attached.

## Documentation

| Topic | Doc |
|---|---|
| Every sensor, the `detections` attribute, how rarity is scored, what's saved between restarts | [docs/sensors.md](https://github.com/eklundjon/ha-haikubox/blob/main/docs/sensors.md) |
| The two cards, YAML examples, tap actions, a sample dashboard | [docs/cards.md](https://github.com/eklundjon/ha-haikubox/blob/main/docs/cards.md) |
| Device triggers, the `haikubox_event` event, notification blueprints | [docs/automations.md](https://github.com/eklundjon/ha-haikubox/blob/main/docs/automations.md) |
| Bat support: what it adds, and how bats are kept out of bird counts | [docs/bats.md](https://github.com/eklundjon/ha-haikubox/blob/main/docs/bats.md) |
| Every option and its default, polling on your own schedule, changing the serial number or bat support | [docs/advanced.md](https://github.com/eklundjon/ha-haikubox/blob/main/docs/advanced.md) |
| Setup problems, cards not loading, sensors that look empty, upgrade notes | [docs/troubleshooting.md](https://github.com/eklundjon/ha-haikubox/blob/main/docs/troubleshooting.md) |
| Which Haikubox API calls the integration makes and when | [docs/api.md](https://github.com/eklundjon/ha-haikubox/blob/main/docs/api.md) |
| How the code is organized | [docs/architecture.md](https://github.com/eklundjon/ha-haikubox/blob/main/docs/architecture.md) |
| Development setup, tests, CI, releases | [docs/contributing.md](https://github.com/eklundjon/ha-haikubox/blob/main/docs/contributing.md) |

## Troubleshooting

See [docs/troubleshooting.md](https://github.com/eklundjon/ha-haikubox/blob/main/docs/troubleshooting.md) for setup errors, sensors that are empty or `unknown`, cards that don't load, and how to file a bug report with diagnostics and debug logs.

## Known limitations

- **Polling, not push.** The integration asks Haikubox for new detections every 10 minutes by default (5 to 60 in the options), so a detection can take that long to show up.
- **Shared boxes only.** The public Haikubox API can't see a box with sharing turned off, even your own.
- **Gaps stay gaps.** Haikubox has no detections for the time a box was offline, and doesn't get them later when it reconnects. Those days stay empty in the counts and in the long-term history.
- **Individual detections are a sample.** Haikubox returns at most five detections per species, so per-detection lists like `last_detection` are a sample. Daily and yearly counts come from Haikubox's full daily counts.
- **Bats have no play button.** Their recordings are ultrasonic and would need processing to be audible.

## Removing the integration

1. Go to **Settings → Devices & services → Haikubox** and delete each box's entry (**⋮ → Delete**).
2. Remove the integration's files: open Haikubox in the Marketplace (or HACS), remove it, and restart Home Assistant.

Deleting a box removes its device and sensors, its saved state (`config/.storage/haikubox.<serial>.*`), its saved call recordings and its long-term statistics (`haikubox:box_<serial>_daily_detections` and `_daily_species`). Adding the box again rebuilds its history from the Haikubox API. Deleting the last box also removes the photo cache (`config/.haikubox_cache`) and the cards' dashboard resources.

What stays:

- Dashboard cards that use `custom:haikubox-bird-card` or `custom:haikubox-bird-list-card` show an error until you take them off the dashboard.
- Blueprints you imported, and automations made from them.

## Attribution & data licensing

**Haikubox data and photos.** Detections, species counts and bird photos come from the Haikubox API, which is powered by [BirdNET](https://birdnet.cornell.edu/). Haikubox licenses that data under **Creative Commons Attribution-NonCommercial-ShareAlike 4.0 (CC BY-NC-SA 4.0)**. If you use it for research, please cite BirdNET:

> Kahl, S., Wood, C. M., Eibl, M., & Klinck, H. (2021). BirdNET: A deep learning
> solution for avian diversity monitoring. *Ecological Informatics*, 61, 101236.

**Species codes.** To find photos for birds the box hasn't reported yet, the integration includes a common name → species code list derived from the **eBird/Clements Checklist v2025** (© Cornell Lab of Ornithology). The citation and terms are in [custom_components/haikubox/data/NOTICE.md](https://github.com/eklundjon/ha-haikubox/blob/main/custom_components/haikubox/data/NOTICE.md).

**Non-commercial use only.** The integration's code is MIT-licensed, but both data sources above are licensed for non-commercial use only. Check those licenses before using this commercially.

## License

The code is released under the MIT License (see [LICENSE](https://github.com/eklundjon/ha-haikubox/blob/main/LICENSE)). The bird data it displays is covered by the separate licenses above, not by the MIT license.

***

All product names, logos, and brands are property of their respective owners and are used here for identification purposes only. This project is not affiliated with or endorsed by Haikubox, Cornell Lab of Ornithology, or Nabu Casa.
