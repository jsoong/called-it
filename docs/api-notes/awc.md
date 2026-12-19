# AviationWeather.gov (AWC) Data API: METAR JSON

Verified with live GETs on **2026-12-17 14:30–14:40 UTC** (T01, `scripts/spike_weather.py`). Fixture:
`tests/fixtures/awc/metar_KNYC_KMDW.json`. No key. Public domain (NOAA/NWS Aviation Weather Center).

## Endpoint

`GET https://aviationweather.gov/api/data/metar?ids=KNYC,KMDW&format=json&hours=30` → 200, a bare JSON **list**,
newest first (65 reports, ~32 KB). Documented in the OpenAPI file `https://aviationweather.gov/data/schema/openapi.yaml`
(path `/api/data/metar`; parameters `ids`, `bbox`, `format` = `raw|decoded|json|geojson|xml|iwxxm`, `taf`, `hours`
= "hours back to search", `date` = `yyyymmdd_hhmm` or ISO 8601). The docs page also shows `/api/site/metar`, which
returned the same data with slightly different fields (`slp`, `visib` as `"10+"`); we use `/api/data/metar`.

Limits from the docs page: **100 requests per minute** (exceeding it gets you blocked), at most 400 entries per
response, 30 days of history; "undocumented query parameters are restricted and will result in an error". A custom
User-Agent is recommended; a request without one still returned 200. `Cache-Control: max-age=60`.

## Fields we use

| Field | Example | Notes |
|---|---|---|
| `icaoId` | `"KNYC"` | |
| `metarType` | `"METAR"` / `"SPECI"` | **explicit routine vs special** |
| `rawOb` | `"METAR KNYC 171351Z AUTO 24005KT 10SM CLR 02/M04 A3032 RMK AO2 SLP261 T00221039"` | starts with `metarType` + station id; corrections read `METAR KMDW 171353Z COR …` and stay `METAR` |
| `obsTime` | `1797515460` | **observation time**, Unix seconds (13:51Z) |
| `reportTime` | `"2026-12-17T14:00:00.000Z"` | nominal hour (13:51 → 14:00). Don't use for matching |
| `receiptTime` | `"2026-12-17T13:54:08.581Z"` | when AWC received it: ~3 min after obs time |
| `temp`, `dewp` | `2.2`, `-3.9` | °C to 0.1, equal to the T-group value (we still parse the T-group, SPEC §5.7) |

Plus `wdir`, `wspd`, `visib`, `altim`, `clouds`, `fltCat`, `lat`, `lon`, `elev`, `name`, `qcField`, `precip`, `wxString`.

## Findings

- 30 h window: 57 METAR and 8 SPECI across both stations. AWC had **every** routine report, including those whose
  NWS `rawMessage` was empty or was blanked minutes later (KNYC 13:51Z, KMDW 13:53Z). Matching NWS and AWC by
  station + observation time (39 reports with text on both), kinds and T-group temperatures agreed every time.
- So AWC is the cleaner source for H1: an explicit type, stable raw text, ~3 min latency. D-014 makes the H1
  settlement read both and prefer AWC.

## Fixture

`metar_KNYC_KMDW.json` = `{"_fixture": {...}, "response": [<the list, unchanged>]}`. The API returns a list, so the
provenance block can't sit next to its items; read `["response"]`.

## How the app uses it (T15, H1)

- `GET /api/data/metar?ids=KNYC&format=json&hours=N`, `N` = the hours back to the start of the span we need plus one
  (at least 3, at most 48; `app/data/observations.py:awc_hours`): 4 for the 20-min observation refresh, usually 3 for
  settlement. Polls stay far under the 100 requests/min limit (≤ 2 per 5 min).
- AWC text wins over NWS for the same observation (D-014); a settlement from AWC records `source = awc_metar`,
  `product_id = METAR KNYC 171351Z` (+ ` COR`) and the AWC payload id. `receiptTime` (~3 min after `obsTime`) is why
  H1 settles from target + 10 min: the window ends at target + 5 min, plus a 5-min arrival grace (D-034).
