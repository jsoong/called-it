# Iowa Environmental Mesonet (IEM)

Verified by hand with live GETs on **2026-12-17** (T03) for `KNYC` and `KMDW`, Dec 14–16, 2026. Trimmed payloads are in
`tests/fixtures/iem/`; parsing lives in `app/data/iem.py`. T01 extends this file (it does not redo these checks).

Attribution: data are NOAA/NWS products (public domain) served by the Iowa Environmental Mesonet, Iowa State
University. No key. No documented rate limit; be polite (cache the CLI year file ~15 min per station, SPEC §5.7).
A plain `User-Agent` without contact details worked.

## CLI daily climate JSON — settlement (SPEC §5.7, DATA-3)

`GET https://mesonet.agron.iastate.edu/json/cli.py?station=KNYC&year=2026` → 200, ~440 KB (whole year, 350 rows on
Dec 17). Shape: `{"results": [row, ...], "generated_at": "..."}`.

Row fields we use:

| Field | Example | Notes |
|---|---|---|
| `station` | `"KNYC"` | 4-letter id (the request also used `KNYC`/`KMDW`) |
| `valid` | `"2026-12-14"` | the climate day, local **standard** time midnight→midnight |
| `high` | `65` | integer °F; IEM uses `"M"` for missing → treat as "wait", never a number |
| `high_time` | `"1141 PM"`, `"10:01 AM"` | free text from the bulletin (format differs by office) |
| `product` | `"202612150641-KOKX-CDUS41-CLINYC"` | first 12 chars = product issue time `YYYYMMDDHHMM` **UTC** |
| `link` | `"/api/1/nwstext/<product>"` | raw bulletin text (see below) |

Plus many more (`low`, `precip`, `snow`, records, normals, wind) we don't use.

- **Final vs preliminary:** each row carries the product IEM last parsed for that day. All Dec 12–16 rows for both
  stations are the overnight final CLIs issued 06:16–07:11 UTC the next day, i.e. after the local midnight that ends
  the day (05:00 UTC for New York, 06:00 UTC for Chicago in December). Rule (SPEC §5.7): settle only when
  `product_ts_utc ≥ next local midnight` — `app/data/iem.py:is_final_cli`.
- Rows can carry a much later product (the Jan 1 KNYC row points at a Jan 2 16:06 UTC product, a re-issue), so read
  the timestamp from `product`, never assume.
- Dec 14–16 values: KNYC 65 (11:41 PM), 65 (3:03 AM), 57 (12:11 AM); KMDW 38 (10:01 AM), 33 (3:50 PM),
  32 (2:32 PM). KNYC's warm nights put the official high outside daytime hours on all three days.

## Raw CLI bulletin text — cross-check

`GET https://mesonet.agron.iastate.edu/api/1/nwstext/<product>` → 200, `text/plain`, ~4 KB. First line is a sequence
number, then the WMO header (`CDUS41 KOKX 150641`), AWIPS id (`CLINYC`) and
`...THE CENTRAL PARK NY CLIMATE SUMMARY FOR DECEMBER 14 2026...`. The official high is the first `MAXIMUM` line under
`TEMPERATURE (F)` / `YESTERDAY` (`  MAXIMUM         65   1141 PM  67    1881 ...`). `app/data/iem.py:parse_cli_text`
reads the summary date and that value; the replay build refuses an item if they disagree with the JSON row. Fixtures
keep the bulletin from its header through the temperature block only.

## NBM MOS (`NBS`) JSON — Blind Replay anchor (SPEC §5.10, WEB-2)

`GET https://mesonet.agron.iastate.edu/api/1/mos.json?station=KNYC&station=KMDW&model=NBS&runtime=2026-12-14T06:00Z`
→ 200, ~44 KB for two stations. Without `runtime` it returns the latest run. Unknown run → **404** with
`{"detail": "Database query found no results ..."}`. `station` repeats (max 6); `model` ∈ `AVN|GFS|ETA|NAM|NBS|NBE|ECM|LAV|MEX` (from the service's OpenAPI at
`/api/1/openapi.json`). The legacy `/mos.py` path was not needed.

Shape: pandas "table" JSON — `{"schema": {"fields": [...]}, "data": [row, ...]}`, one row per station × 3-hourly
forecast time (23 per station per run).

| Field | Example | Notes |
|---|---|---|
| `model`, `station` | `"NBS"`, `"KNYC"` | |
| `runtime_utc`, `ftime_utc` | `"2026-12-14T06:00:00.000"` | UTC, no offset suffix (also `runtime`/`ftime` as `"2026-12-14 06:00"`) |
| `tmp`, `dpt` | `61`, `23` | 3-hourly temperature / dew point, °F |
| **`txn`** | `64.0` | max/min temperature (°F), only on the 00Z and 12Z rows |
| `xnd` | `1.0` | NBM spread (°F) of that max/min |
| `n_x` | `null` | **always null for NBS** (it's the field name for GFS/NAM MOS) |

- **Daytime max = `txn` on the row whose `ftime_utc` is 00Z the day after the target date.** The 12Z `txn` is the
  overnight minimum (on every Dec 14–16 run the 00Z value is the warm one and the 12Z value the cold one). SPEC and
  REQUIREMENTS say `n_x`; see D-007.
- **`txn` window (T01):** the NBM text-bulletin card (v4.2) and the NBM weather-elements table define `TXN` as an
  18-hour max/min, with **MaxT valid 12Z → 06Z the next day**, reported on the 00Z row. That is 7 AM–1 AM EST for
  KNYC and 6 AM–midnight CST for KMDW, not the 7 AM–7 PM LST of older MOS products, which T03 had assumed. Source:
  a web search returned the card text; vlab.noaa.gov still answers 403 to direct fetches, so we couldn't open the
  page itself. Nothing changes in the replay (the anchor is still `txn` at 00Z); the hand-check doc wording is fixed.
  The official CLI high is midnight → midnight LST, so the NBS max can miss a high set just after midnight (KNYC
  Dec 15: 65 °F at 3:03 AM).
- **Runs kept:** IEM's docs say NBS/NBE are saved hourly, then only 1/7/13/19Z after 7 days. Reality on Dec 17: for
  Dec 13–16 only the **00, 06, 12 and 18Z** NBS runs exist (01/07/13/19Z and the in-between hours return 404). The
  00/06/12/18Z runs should remain fetchable; if they are pruned later, the fixtures are the record.
- **Point in time** (SPEC §5.10): latest run with cycle time ≤ 13:00 UTC − 6 h = 07:00 UTC on the target date → the
  **06Z** run for every Dec 14–16 item (D-008). Its text reaches users ~1 h after the cycle time.
- Dec 14–16 06Z daytime max (`txn`): KNYC 64, 64, 46; KMDW 40, 34, 33.

## Afternoon preliminary vs overnight final CLI (T01)

Re-verified on 2026-12-17 by `scripts/spike_weather.py` (CLI JSON Dec 14–16 rows: same highs and final products as
above). New: the list of every CLI product a PIL issued on a day.

`GET https://mesonet.agron.iastate.edu/api/1/nws/afos/list.json?pil=CLINYC&date=2026-12-16` → 200, pandas "table"
JSON, `data` rows with `entered` (`"2026-12-16T21:56:00Z"`), `pil`, `product_id`, `cccc`, `count`, `link`,
`text_link` (`/api/1/nwstext/<product_id>`).

| PIL | Products on Dec 16 (UTC) | What they are |
|---|---|---|
| CLINYC | 07:11 (`202612160711-…`), 21:56 (`202612162156-…`) | final for Dec 15; **preliminary for Dec 16** (4:56 PM EST) |
| CLIMDW | 06:35, 22:34 | final for Dec 15; preliminary for Dec 16 (4:34 PM CST) |

The Dec 16 finals came the next night (KNYC 06:18Z, KMDW 06:39Z Dec 17). The preliminary text says
`...THE CENTRAL PARK NY CLIMATE SUMMARY FOR DECEMBER 16 2026...` / `VALID TODAY AS OF 0400 PM LOCAL TIME.` and lists
the temperature under `TODAY`; the final says `YESTERDAY` and has no "valid as of" line. `parse_cli_text` reads both
(the first `MAXIMUM` after `TEMPERATURE (F)`), so text alone can't tell them apart without that line. The JSON
`product` timestamp rule (SPEC §5.7: `product_ts_utc ≥ next local midnight`) rejects both preliminaries (21:56Z <
05:00Z Dec 17; 22:34Z < 06:00Z Dec 17). Here the preliminary maxima (57, 32) equal the finals, but nothing
guarantees that: a high after 4 PM would change it.

At 14:30Z on Dec 17 the CLI JSON had **no** Dec 17 row yet: a row appears with the afternoon preliminary, then is
replaced by the final the next night. So "row exists" never means "settled"; only the timestamp rule does.

## Fixtures (`tests/fixtures/iem/`, refresh with `python scripts/build_replay_v1.py --fetch`)

- `cli_KNYC_2026.json`, `cli_KMDW_2026.json` — CLI JSON, `results` trimmed to Dec 10–16, plus a `_fixture` block
  (URL, fetch time, what was trimmed).
- `cli_text_<product>.txt` — the 6 Dec 14–16 bulletins, header through the temperature block.
- `nbs_2026-12-{14,15,16}T{00,06,12}Z.json` — both stations per file; fields
  `model, station, runtime, ftime, runtime_utc, ftime_utc, tmp, dpt, n_x, txn, xnd`; rows up to 12Z the day after
  the target date. The 12Z runs are there on purpose: they are later than the cutoff and must never be used.
- T01 (refresh with `python scripts/spike_weather.py --only iem`; names avoid the replay build's `cli_K*`/`cli_text_*`
  globs): `cli_prelim_202612162156-KOKX-CDUS41-CLINYC.txt`, `cli_prelim_202612162234-KLOT-CDUS43-CLIMDW.txt`
  (preliminary bulletins, same trim) and `afos_list_{CLINYC,CLIMDW}_2026-12-16.json` (product lists).

## Benchmark use (T20, verified 2026-12-18 ~21:10 ET)

- **NBS 00Z runs back to Nov 1:** `mos.json?station=KNYC&station=KMDW&station=KMIA&station=KLAX&model=NBS&runtime=<D>T00:00Z`
  answered 200 (~86 KB, 92 rows = 23 per station) for every day Nov 1 – Dec 16, 2026, **except Nov 4 00Z**
  (no rows for any station). The 00Z run of day D carries the daytime max for D as `txn` on the `ftime_utc` = D+1
  00Z row (as in D-007), plus D+1 and D+2. So the 00:00/06:00 UTC runs are still kept six weeks back; whether IEM
  prunes them later is unknown, and `data/benchmark/inputs_g16.json` is the record.
- **CLI JSON for KMIA and KLAX** works like KNYC/KMDW (`json/cli.py?station=KMIA&year=2026`). Final products seen:
  `…-KMFL-CDUS42-CLIMIA` (Miami, issued ~4:25 AM EST, 09:25 UTC) and `…-KLOX-CDUS46-CLILAX` (Los Angeles, ~12:24 AM
  PST, 08:24 UTC). Both come after the local midnight, so the SPEC §5.7 final rule holds for them too. All 64
  Dec 1–16 rows were final and equal to ACIS `maxt`.
- Raw bulletins (`/api/1/nwstext/<product>`) for CLIMIA/CLILAX have the same layout (`TEMPERATURE (F)` →
  `YESTERDAY` → `MAXIMUM`); the LAX bulletin can put a second record year on its own line under `MAXIMUM`.
