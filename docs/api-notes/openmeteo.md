# Open-Meteo (NBM anchor, model run times, ECMWF + GEFS ensembles)

Verified with live GETs on **2026-12-17 14:20–14:40 UTC** (T01, `scripts/spike_weather.py`) for `KNYC` and `KMDW`.
Fixtures: `tests/fixtures/openmeteo/`. No key (free, non-commercial tier).

**Attribution (CC BY 4.0):** "Weather data by Open-Meteo.com" with a link to `https://open-meteo.com/`, plus the
underlying models (NOAA NBM, NOAA GEFS, ECMWF IFS ensemble). Already on `/about` and in the footer (I14).

## Limits and call weight

Every response carries `X-RateLimit-Cost`, `X-RateLimit-Limit: 600.0`, `X-RateLimit-Remaining`, `X-RateLimit-Reset`
(Unix s) and `X-RateLimit-Window: 60`: 600 weighted calls per minute (SPEC §7 also cites ~10,000 per day for the free
tier; only the per-minute limit is visible in the headers). Observed weights:

| Call | `X-RateLimit-Cost` |
|---|---|
| forecast, 1 variable, 3 days (NBM or `gfs_seamless`) | 1.0 |
| ensemble `ecmwf_ifs025`, `temperature_2m`, 3 days | 5.1 (51 members ÷ 10) |
| ensemble `gfs025`, 3 days | 3.1 (31 ÷ 10) |
| ensemble both models in one call, 3 days (hourly or `temporal_resolution=native`) | 8.2 |
| ensemble `gfs025`, 16 days | 3.54 (= 3.1 × 16/14) |
| `static/meta.json` | no rate-limit headers |

So a call costs about (member columns ÷ 10) × max(1, days ÷ 14), with a minimum of 1. Budget for the game: 2 stations ×
(NBM hourly 24 + ensembles 4 cycles × 8.2) ≈ 115 weighted calls/day, about 1% of the daily allowance.

## NBM forecast (anchor `x̂`, SPEC §5.2)

`GET https://api.open-meteo.com/v1/forecast?latitude=40.78333&longitude=-73.96667&hourly=temperature_2m&models=ncep_nbm_conus&temperature_unit=fahrenheit&timezone=America/New_York&forecast_days=3`

- 200, ~2 KB. `hourly.time` = 72 local wall-clock stamps without offset (`"2026-12-17T00:00"` …), starting at
  **local midnight today**; `hourly.temperature_2m` = °F with one decimal; `hourly_units.temperature_2m = "°F"`;
  `utc_offset_seconds` (−18000 NYC, −21600 Chicago in December); `timezone`, `timezone_abbreviation` (`GMT-5`);
  `latitude`/`longitude` snap to the grid cell (40.7759, −73.9714 for Central Park).
- Hours already past today are still filled (Open-Meteo stitches earlier runs), so "max over the local target date"
  works for a "today" question too.
- **The forecast response has no run time** (no field, no header). The run label comes only from `meta.json`.
- Fallback `models=gfs_seamless` returns the same shape (fixtures `fallback_gfs_seamless_*.json`) but has **no
  meta.json** (`/data/gfs_seamless/static/meta.json` → 404), so a fallback snapshot always has `nbm_run_utc = NULL`.
- Dec 17 values (12Z run): KNYC max 43.1 °F today / 45.6 °F tomorrow at 15:00; KMDW 37.5 / 34.3 at 14:00.

## Model run times: `static/meta.json`

`GET https://api.open-meteo.com/data/<domain>/static/meta.json` (the same files are also served on
`ensemble-api.open-meteo.com`). No rate-limit headers. Fields (Unix seconds unless noted):

| Field | Meaning (Open-Meteo "Model Updates" page) |
|---|---|
| `last_run_initialisation_time` | the run's reference (cycle) time → our "run 12Z" / `ens_cycles` |
| `last_run_availability_time` | when the run became readable on the API servers |
| `last_run_modification_time` | when download/conversion finished (not necessarily live yet) |
| `temporal_resolution_seconds` | native time step of the model |
| `update_interval_seconds` | normal gap between runs |
| `data_end_time`, `chunk_time_length`, `crs_wkt` | not used (fixtures drop the long `crs_wkt`) |

| Model | Domain (meta path) | Step | Updates | Run seen at 14:38Z | Available after init |
|---|---|---|---|---|---|
| NBM CONUS | `ncep_nbm_conus` | 1 h | hourly | 12Z | +1:19 (13Z run not out at 14:38Z) |
| ECMWF IFS 0.25° ensemble | `ecmwf_ifs025_ensemble` | 3 h | 6 h | 00Z | +10:50 |
| NOAA GEFS 0.25° | `ncep_gefs025` | 3 h | 6 h | 06Z | +5:47 |

Other domains answered too (`ncep_gfs013`, `ncep_gfs025`, `ncep_hrrr_conus`, `ncep_gefs05`, deterministic `ecmwf_ifs025`).

**When meta.json and the forecast disagree ("lag").** Open-Meteo says its servers are eventually consistent and asks
clients to wait **10 minutes after `last_run_availability_time`** before expecting every server to serve the new run.
So for up to ~10 minutes meta.json can name a run that a forecast request does not return yet; and if meta.json stops
updating, the forecast keeps moving while the label freezes. Nothing in the forecast response tells you which run you
got. Our rule (D-011): read meta.json before and after the forecast fetch; label the snapshot with the run only if
both reads agree and the fetch happened ≥ 10 min after availability; otherwise store `nbm_run_utc = NULL` and show
`latest (fetched HH:MMZ)`. Never pause because of meta.json (SPEC §5.2). In this spike both reads agreed (12Z, 1:19
after availability).

## Ensemble API (DATA-2)

`GET https://ensemble-api.open-meteo.com/v1/ensemble?latitude=…&longitude=…&hourly=temperature_2m&models=<model>&temperature_unit=fahrenheit&timezone=<tz>&forecast_days=3`

| Family | `models=` | Members | Columns, one model per call | Columns, several models per call |
|---|---|---|---|---|
| ECMWF IFS 0.25° ensemble | `ecmwf_ifs025` | **51** | `temperature_2m` (control), `temperature_2m_member01` … `_member50` | `temperature_2m_ecmwf_ifs025_ensemble`, `temperature_2m_member01_ecmwf_ifs025_ensemble` … |
| NOAA GEFS 0.25° | `gfs025` | **31** | `temperature_2m`, `temperature_2m_member01` … `_member30` | `temperature_2m_ncep_gefs025`, `…_member30_ncep_gefs025` |

- 51 + 31 = **82** columns, as SPEC expects. Each column is a plain list aligned with `hourly.time`; no nulls in the
  first 72 h on Dec 17.
- The suffix in combined calls is the **meta.json domain** (`ecmwf_ifs025_ensemble`, `ncep_gefs025`), not the
  `models=` value. That is also how we know which meta.json belongs to which family.
- **Time step:** both families are 3-hourly natively (`temporal_resolution_seconds = 10800`). By default the API
  **interpolates to hourly**, and the curve can peak between native steps: GEFS member05 at KNYC was 44.0 / 44.7 /
  44.5 °F at 18Z / 20Z / 21Z. `temporal_resolution=native` returns the 3-hourly steps (00, 03, … UTC) at the same cost;
  the values at native steps are identical in both forms. Over the 82 members, the hourly daily max (local day) beat
  the native-step max by 0.07 °F on average on Dec 17 (max 0.4) and 0.32 °F on Dec 18 (max 0.5). We use the hourly
  form and one call per family (D-013).
- `past_days` exists but is not used (SPEC §5.2: replays run from stored data).
- Member weighting: none in the response; every member is a plain column (SPEC weights each 1/M).
- Resolution: member values come in **0.1 °F steps** with `temperature_unit=fahrenheit` (all 17,712 member values in
  the six ensemble fixtures, checked in T02B). The reference math relies on this for its tie and `σ_a = 0` tolerances
  (D-016).

## Production use (T06)

- `app/data/openmeteo.py` parses these payloads; `app/data/inputs.py` fetches NBM per settled run and each family per
  cycle (plus every 3 h), one family per call (D-013, D-019). Re-verified live on **2026-12-17 15:43 UTC** by
  `tests/test_weather_live.py` (both stations usable, `ECMWF+GEFS`).
- Local days: with `timezone=<station tz>` the 72 hourly stamps cover three whole local days. A `timezone=GMT`
  payload (the combined fixtures) runs 00Z → 23Z, i.e. it ends at 6 PM New York time on its last day, so that day
  is **not** covered; `Ensemble.spans(day)` refuses such partial days instead of taking a partial maximum.
- Stamps carry no offset; `utc_offset_seconds` is the zone's offset (−18000 for New York in December). We convert
  each stamp to a UTC instant (`local − offset`) once and compute local days with `zoneinfo`.

## Fixtures (`tests/fixtures/openmeteo/`, refresh with `python scripts/spike_weather.py --only openmeteo,ensemble`)

Each JSON is the unchanged response plus a `_fixture` block (URL, fetch time, `x_ratelimit_cost`, and for NBM the
meta.json run that was current).

- `nbm_{KNYC,KMDW}.json`, `fallback_gfs_seamless_{KNYC,KMDW}.json` — 72 hourly °F values, local time.
- `meta_ncep_nbm_conus.json`, `meta_ecmwf_ifs025_ensemble.json`, `meta_ncep_gefs025.json` — `crs_wkt` dropped.
- `ensemble_ecmwf_ifs025_{KNYC,KMDW}.json`, `ensemble_gfs025_{KNYC,KMDW}.json` — one family per call, hourly, local.
- `ensemble_combined_KNYC.json` (hourly, GMT) and `ensemble_combined_native_KNYC.json` (3-hourly, GMT) — both
  families in one call; same run, so they agree at the native steps.
