# NOAA RCC ACIS: `StnData` daily max (CLI fallback, benchmark)

Verified with live GETs on **2026-12-17 14:38 UTC** (T01, `scripts/spike_weather.py`). Fixtures:
`tests/fixtures/acis/`. No key. Data: NOAA Regional Climate Centers' Applied Climate Information System.

## Endpoint

`GET https://data.rcc-acis.org/StnData?sid=KNYC&sdate=2026-12-01&edate=2026-12-17&elems=maxt&meta=name,sids,ll,uid&output=json`
→ 200, ~0.6 KB.

- `sid` accepts the ICAO id (`KNYC`, `KMDW`) and the FAA id (`NYC`, `MDW`); both returned the same station.
- Response: `{"meta": {"name": "NY CITY CENTRAL PARK", "uid": 18345, "ll": [-73.96925, 40.77898], "sids": ["94728 1",
  "305801 2", "NYC 3", "72506 4", "KNYC 5", "USW00094728 6", …]}, "data": [["2026-12-01", "49"], …,
  ["2026-12-17", "M"]]}`. The `sids` entries are `"<id> <type>"` (type 5 = ICAO).
- Values are **strings**: an integer °F, or `"M"` (missing). Today stays `"M"` until the day is over. An unknown
  station returns HTTP 200 with `{"error": "no data available"}` (checked; the validator flags it).
- KMDW: `CHICAGO MIDWAY AP`, uid 29698.

## Findings

- Dec 1–16 `maxt` equals the IEM CLI `high` on all 16 days for both stations (the spike compares every day; the
  offline test compares Dec 10–16 against the T03 CLI fixtures).
- No issue timestamp or product id, so ACIS can't apply SPEC §5.7's "final CLI" rule. It stays what SPEC says: a
  labeled fallback (`source = acis`) tried only after IEM has had 6 h past the expected time, with an alert.

## Fixtures

`stndata_{KNYC,KMDW}_2026-12.json` — Dec 1–17 response unchanged, plus `_fixture`.

## Long ranges (T20 benchmark, verified 2026-12-18)

- One `StnData` call covers 30 years: `sid=KLAX&sdate=1996-01-01&edate=2026-12-17&elems=maxt` → 200, ~240 KB,
  one row per day. Same for KNYC, KMDW, KMIA. KMIA: `MIAMI INTERNATIONAL AP` (uid 4451); KLAX: `LOS ANGELES INTL AP`
  (uid 1978). Here, `meta=name,sids` was enough.
- Missing values in the Nov 24 – Dec 23 windows, 1996–2025: KNYC 0, KMIA 0, KLAX 0, **KMDW 30** (`"M"`), so KMDW's
  climatology samples hold 435 instead of 450 values.
- KLAX had its Dec 17 value by the evening of Dec 18 (~21:10 ET), so ACIS fills
  within a day; the benchmark only needs dates ≤ Dec 16.
