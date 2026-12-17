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
  overnight minimum (on every Dec 14–16 run the 00Z value is the warm one and the 12Z value the cold one). This is
  the MOS convention of a daytime (~7 AM–7 PM local standard time) max reported at 00Z; the NBM text-card definition
  page (vlab.noaa.gov) returned 403 to our fetch, so the window is from convention + the data, not the card. SPEC
  and REQUIREMENTS say `n_x`; see D-007.
- **Runs kept:** IEM's docs say NBS/NBE are saved hourly, then only 1/7/13/19Z after 7 days. Reality on Dec 17: for
  Dec 13–16 only the **00, 06, 12 and 18Z** NBS runs exist (01/07/13/19Z and the in-between hours return 404). The
  00/06/12/18Z runs should remain fetchable; if they are pruned later, the fixtures are the record.
- **Point in time** (SPEC §5.10): latest run with cycle time ≤ 13:00 UTC − 6 h = 07:00 UTC on the target date → the
  **06Z** run for every Dec 14–16 item (D-008). Its text reaches users ~1 h after the cycle time.
- Dec 14–16 06Z daytime max (`txn`): KNYC 64, 64, 46; KMDW 40, 34, 33.

## Fixtures (`tests/fixtures/iem/`, refresh with `python scripts/build_replay_v1.py --fetch`)

- `cli_KNYC_2026.json`, `cli_KMDW_2026.json` — CLI JSON, `results` trimmed to Dec 10–16, plus a `_fixture` block
  (URL, fetch time, what was trimmed).
- `cli_text_<product>.txt` — the 6 Dec 14–16 bulletins, header through the temperature block.
- `nbs_2026-12-{14,15,16}T{00,06,12}Z.json` — both stations per file; fields
  `model, station, runtime, ftime, runtime_utc, ftime_utc, tmp, dpt, n_x, txn, xnd`; rows up to 12Z the day after
  the target date. The 12Z runs are there on purpose: they are later than the cutoff and must never be used.
