# NWS API (api.weather.gov): stations and observations

Verified with live GETs on **2026-12-17 14:25–14:40 UTC** (T01, `scripts/spike_weather.py`). Fixtures:
`tests/fixtures/nws/`. No key. Public domain (NOAA/NWS).

## User-Agent rule

A request **without** a `User-Agent` gets **403**. Any non-empty one works (`called-it-spike/1.0` did). NWS asks for
an identifying string with contact info, so the app sends `NWS_USER_AGENT` (`.env.example`:
`called-it/1.0 (contact: you@example.com)`); the spike reads it from settings and never prints it. Ask for
`Accept: application/geo+json`. Responses carry `Cache-Control: public, max-age=300, s-maxage=120`, so polling more
often than every 2–5 min returns cached data anyway.

## Station metadata — `GET /stations/<ID>` (SPEC §5.1, card item h)

GeoJSON `Feature`: `geometry.coordinates = [lon, lat]`; `properties.stationIdentifier`, `name`, `timeZone`,
`elevation.value` (m), `forecast`, `county`, `fireWeatherZone`. Values now in `app/stations.py`:

| ID | NWS name | lat | lon | elev (m) | timeZone |
|---|---|---|---|---|---|
| KNYC | New York City, Central Park | 40.78333 | −73.96667 | 46.94 | America/New_York |
| KMDW | Chicago, Chicago Midway Airport | 41.78417 | −87.75528 | 188.06 | America/Chicago |
| KMIA | Miami, Miami International Airport | 25.79056 | −80.31639 | 3.05 | America/New_York |
| KLAX | Los Angeles, Los Angeles International Airport | 33.93806 | −118.38889 | 38.10 | America/Los_Angeles |

Time zones match SPEC §5.1. (ACIS lists Central Park at 40.77898, −73.96925, a few hundred meters away; we use NWS.)

## Observations — `GET /stations/<ID>/observations?start=<ISO>&end=<ISO>` (H1, SPEC §5.7)

GeoJSON `FeatureCollection`, newest first, plus `pagination.next` (a cursor URL; present even when the window fits
in one page). Per feature, `properties` has `stationId`, `timestamp` (ISO with `+00:00`), `rawMessage`,
`textDescription`, `temperature` / `dewpoint` (`{"unitCode": "wmoUnit:degC", "value": 2.2, "qualityControl": "V"}`)
and more (wind, pressure, `maxTemperatureLast24Hours`, …). Fixtures keep `@id, stationId, timestamp, rawMessage,
textDescription, temperature, dewpoint`.

What the data looks like (26 h window ending 14:38Z Dec 17):

- **`rawMessage` never starts with `METAR` or `SPECI`.** It starts with the station id: `"KNYC 171251Z AUTO 00000KT
  10SM CLR 02/M05 A3030 RMK AO2 SLP253 T00221050"`. SPEC's "raw text starts with `METAR`" test can't work here.
  Routine reports carry the sea-level-pressure group (`SLPddd`, or `SLPNO`), specials don't. KNYC routine reports are
  at :51, specials at other minutes (12:13, 15:00, 16:21, 17:35Z on Dec 16); KMDW routine at :53. The `SLP` rule
  matched AWC's `metarType` on all 39 reports both sources had (D-012).
- **Raw text goes missing.** KNYC: 4 of 28 reports had `rawMessage: ""` (e.g. the 11:51Z routine report), with a
  rounded `temperature.value` but no T-group. KMDW: 108 of 123 rows are 5-minute ASOS rows without text, and several
  routine hours had none either.
- **Records change after the fact.** At 14:28Z the KNYC 13:51Z report had raw text (`… T00221039`) and
  `temperature.value = null` (`qualityControl: "Z"`); at 14:38Z the same timestamp had `rawMessage: ""` and
  `value: 2.2`. KMDW's 13:33Z special and 13:53Z routine report lost their raw text the same way (AWC shows the
  13:53Z one was re-sent as a correction, `COR`). So: parse the T-group from raw text, never trust `temperature`
  alone, and don't treat "no raw text on NWS" as "no report" (D-014: read AWC too).
- T-group parsing per SPEC §5.7 works on every raw report: `T00221039` → 2.2 °C, `T10061056` → −0.6 °C; the
  temperature-only form (`T0056`) didn't occur in this window but the regex allows it.

## Fixtures (`tests/fixtures/nws/`, refresh with `python scripts/spike_weather.py --only nws`)

- `station_{KNYC,KMDW,KMIA,KLAX}.json` — full feature minus `@context`.
- `observations_{KNYC,KMDW}.json` — 26 h window, trimmed properties (KNYC 28 reports: 21 routine, 3 special,
  4 without text; KMDW 123 rows, 15 routine with text).

## How the app uses it (T15, H1)

- Observation refresh (`refresh_forecasts`, every 20 min): `GET /stations/KNYC/observations?start=<now − 3 h>&end=<now>`.
- Settlement (`settle_h1`, every 5 min from target + 10 min): `start=<target − 30 min>&end=<min(target + 5 min, now)>`.
- Both read AWC in the same poll and merge per D-014; NWS only fills reports AWC lacks. Every response is stored in
  `raw_payloads` (`nws_obs`); a settlement from NWS records `source = nws_metar` and that payload's id.
- Every request sends `NWS_USER_AGENT` (set it to something with contact info on Railway; NWS asks for that).
