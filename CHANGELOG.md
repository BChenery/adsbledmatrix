# Changelog

All notable user-facing changes to ADS-B LED Display.

The format is based on [Keep a Changelog](https://keepachangelog.com/).
Versions follow the `VERSION` file and GitHub releases.

## [0.1.74] - 2026-12-20

### Fixed
- Quiet sky no longer looks like a dead network feed: SBS sessions stay connected when no aircraft are transmitting, and half-open sockets are detected with TCP keepalive instead of a 45s “no data” stall

## [0.1.72] - 2026-10-05

### Added
- **Hong Kong Air Cargo (HKC)** name and logo, so flight numbers beginning with HKC show the carrier instead of a generic silhouette.

## [0.1.71] - 2026-09-29

### Fixed
- **Padded flight callsigns missed their route** — a live callsign such as VOZ045 now matches the stored route VOZ45 or VOZ0045. Only leading zeros are ignored, so VOZ45 and VOZ450 stay different flights.

## [0.1.69] - 2026-08-15

### Fixed
- **Live page empty while the matrix showed aircraft** — the live tab now seeds from `/api/aircraft/live` and reconnects if the websocket drops; the server sends a snapshot on connect and no longer stalls the feed when a client disconnects mid-broadcast

## [0.1.65] - 2026-08-02

### Added
- **Destination** layout — airline logo, callsign, destination city, altitude, and type code (shipped to all installs via additive default-layout merge)

## [0.1.63] - 2026-08-01

### Added
- **Weather condition icons** on the World Weather idle layout (sun, clouds, rain, snow, thunder, fog, drizzle) driven by live Open-Meteo WMO codes
- New layout element type **weather_icon** (designer palette + LED renderer); existing World Weather layouts get the icon appended on upgrade without replacing other elements

## [0.1.62] - 2026-08-01

### Added
- Layout designer **undo/redo** (toolbar buttons + Ctrl/Cmd+Z / Ctrl/Cmd+Shift+Z)
- Extra **shapes** for layouts: arrows, chevrons, triangle, diamond, filled box/circle, H/V/diagonal lines
- Additive default-layout merge so new shipped layouts are added by name without overwriting or deleting user layouts

### Removed
- **Pilot View** removed from shipped default layouts (existing installs keep their copy)

## [0.1.61] - 2026-08-01

### Added
- Layout designer **Duplicate** action — one click copies the current layout (including unsaved edits) as `Name (copy)` / `Name (copy 2)`, then focuses the title so you can rename immediately

### Changed
- Layout **rename** is clearer in the toolbar (document-title field with pencil affordance; Enter to save, Esc to cancel)
- Property-panel name edits now persist correctly on blur

## [0.1.60] - 2026-07-31

### Added
- Layout designer route fields for non-enthusiasts: **origin/destination IATA** (3-letter, e.g. BNE from YBBN) and **origin/destination city** (e.g. Brisbane)
- Shipped `data/airports.csv` (~9.5k airports) used to resolve ICAO/IATA codes to city names on the LED and web preview

## [0.1.59] - 2026-07-31

### Fixed
- Aircraft type enrichment now prefers **aero_fleet** and **Australian civil registry** over stale ADS-B-seen types (e.g. VH-OYV / Jetstar no longer shows as Beech 1900 instead of **A321-251NX**)
- Corrected VH-OYV (`7C4A55`) type in localadsb source data to `A21N`

## [0.1.57] - 2026-07-31

### Added
- **World Weather idle layout** — when no aircraft are in range, the display can show live weather from cities around the world (Brisbane, Tokyo, Paris, London, New York, and more), rotating cities about every 10 seconds via Open-Meteo
- Idle mode optionally **alternates** between your idle/scanning layout and World Weather (Settings → Display → “World weather when idle”)
- New layout data fields: weather city, country, temperature, condition, humidity, wind, local time

## [0.1.56] - 2026-07-28

### Fixed
- Helicopter fallback logo redesigned as a clear side-profile silhouette (rotor, cabin, boom, skids) instead of a hard-to-read blob

## [0.1.55] - 2026-07-28

### Fixed
- Aircraft without an airline logo no longer all show a generic airliner glyph: **helicopters**, **props**, and **bizjets** (e.g. R44, C172, Citation/Gulfstream) use type-aware silhouettes

## [0.1.54] - 2026-07-28

### Fixed
- Jetstar logo **Jet** wordmark is silver instead of black so it remains visible on the LED matrix
- What's New changelog page shows the correct release version (no longer `vUnreleased`)

## [0.1.53] - 2026-07-27

### Added
- Radar **aircraft symbols** now vary by type: helicopters, light GA (Cessna-class), turboprops, narrowbody jets (A320/B737), heavy widebodies (B777/B787/A330), and jumbos (B747/A380)
- Designer/LED **Airline** data field: short brand name driven by callsign first (e.g. QLK on Alliance metal → “QantasLink”), separate from full legal **Operator**

## [0.1.51] - 2026-07-23

### Fixed
- Network SBS TCP client now **reconnects after ~45s with no data** (half-open / stalled sessions no longer leave the display stuck on “No aircraft in range” while the feeder is healthy)
- Stale aircraft are pruned on idle timeouts and when listing live traffic
- Soft **Restart** schedules `systemctl` more reliably (detached session + absolute path)

## [0.1.48] - 2026-07-18

### Fixed
- Fresh install and OTA now **require** a full aircraft/route import from localadsb (`flights.db`); install aborts if enrichment data is missing or too small (no more callsign-only devices with ~65 aircraft)
- Network SBS receiver no longer dies or blocks **Save** when switching receiver host/port
- Local RTL-SDR `readsb` can start/stop again after the LED stack drops privileges to `adsb`
- Route lookups no longer permanently cache “not found”, so new routes appear after a data sync without a process restart

### Changed
- Production layouts from the field Pi are now the shipped defaults (including Radar); design-system palette/safe-margin checks relaxed for designer-customized layouts
- Heading arrow in the designer preview rotates with aircraft heading, scales with box size, and has an **Arrow Size** control

## [0.1.40] - 2026-07-15

### Added
- Layout designer **Apply** action to push a layout to the matrix without permanently saving it
- Text on the designer canvas now clips the same way it does on the LED matrix

## [0.1.39] - 2026-07-14

### Fixed
- Interesting-aircraft yellow flash alerts wait until the local baseline is ready (no early false alarms)

## [0.1.38] - 2026-07-14

### Added
- **Interesting aircraft** alerts driven by your local sighting history (rare visitors, long absences)
- Warm-up period so the device can learn “normal” traffic before rarity alerts fire
- Settings for alert range, rarity thresholds, hold time, and optional dedicated layout

## [0.1.37] - 2026-07-13

### Changed
- You can delete custom layouts, as long as at least one layout always remains

## [0.1.36] - 2026-07-12

### Changed
- Product web UI restyled to match the marketing design system (dark LED aesthetic, clearer navigation)

## [0.1.35] - 2026-07-11

### Fixed
- Night mode and sleep windows apply more reliably in the configured timezone
- Layout save and rename now persist correctly

## [0.1.34] - 2026-07-10

### Fixed
- Manual **Trigger update** from Settings works without interactive sudo on the Pi

## [0.1.33] - 2026-07-09

### Fixed
- Idle layout clock uses your configured local timezone

## [0.1.32] - 2026-07-08

### Fixed
- Settings shows real update progress instead of a stale “100% complete” state

## [0.1.31] - 2026-07-07

### Added
- Map preview for receiver coordinates in Settings

## [0.1.30] - 2026-07-06

### Fixed
- Update health checks and safer rollback that preserves the Python virtualenv

## [0.1.29] - 2026-07-05

### Added
- **Proximity focus** — lock onto very close aircraft with optional layout override
- Configurable aircraft **cycle count**
- **Layout playlist** rotation for more variety on the matrix

## [0.1.28] - 2026-07-03

### Fixed
- Update scripts no longer exit early when optional `.env` settings are missing

## [0.1.27] - 2026-07-02

### Changed
- Settings page reorganized: clearer Status, Display, and System sections
- More responsive layout pickers and form grids on phones

## [0.1.26] - 2026-07-01

### Fixed
- Update scripts tolerate missing rollout or progress files without failing the whole update

## [0.1.25] - 2026-06-30

### Fixed
- Airline logo fringe/colour dots cleaned up on the LED matrix (alpha threshold)

## [0.1.24] - 2026-06-29

### Fixed
- Sleep and dim windows are timezone-aware
- Clearer progress feedback while an update runs

## [0.1.23] - 2026-06-28

### Fixed
- Aircraft / route database sync re-imports when the DB is missing or stale

## [0.1.22] - 2026-06-27

### Fixed
- Updates fix install-directory ownership before pulling new software

## Earlier

### Added
- Real-time ADS-B reception with RTL-SDR + `readsb`
- 256×128 LED matrix display with visual layout designer
- Onboarding wizard and WiFi captive portal
- Local aircraft database, airline logos, and route enrichment
- Night mode, multi-aircraft cycling, and live web preview
- Auto-update via GitHub releases
