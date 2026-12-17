# Spike report: weather APIs (T01)

Run: `python scripts/spike_weather.py` on **2026-12-17 14:38 UTC** (25 checks, 25 PASS), after hand probes from
14:20 UTC. Stations `KNYC`, `KMDW` (station metadata also for `KMIA`, `KLAX`). Re-run any time; `--no-write` checks
without touching fixtures, `--only nws,awc` picks sources. `tests/test_fixtures.py` re-runs the same validators
offline on the committed fixtures. Field-level notes: `docs/api-notes/{openmeteo,iem,nws,awc,acis}.md`.

## Results

| # | Item | Result | Key facts |
|---|---|---|---|
| a | NBM forecast (`models=ncep_nbm_conus`) | **PASS** | 72 hourly °F values from local midnight, both stations; cost 1.0 |
| a | NBM run time (`/data/ncep_nbm_conus/static/meta.json`) | **PASS** | `last_run_initialisation_time` 12Z, available +1:19, hourly updates; the forecast itself has no run field. Lag rule: D-011 |
| a | NBM fallback `gfs_seamless` | **PASS** | same shape; no meta.json (404) → label `latest (fetched HH:MMZ)` |
| b | ECMWF IFS 0.25° ensemble (`models=ecmwf_ifs025`) | **PASS** | 51 members: `temperature_2m` + `_member01…50`; cost 5.1 |
| b | GEFS 0.25° (`models=gfs025`) | **PASS** | 31 members: `temperature_2m` + `_member01…30`; cost 3.1 |
| b | Both in one call | **PASS** | 82 columns suffixed `_ecmwf_ifs025_ensemble` / `_ncep_gefs025`; cost 8.2 |
| b | Time step | **PASS** | native 3 h, API interpolates to hourly by default; `temporal_resolution=native` gives 3 h (D-013) |
| b | Cycle time per family | **PASS** | `ecmwf_ifs025_ensemble` meta: 00Z, available +10:50; `ncep_gefs025`: 06Z, +5:47 |
| c | IEM CLI JSON 2026, Dec 14–16 | **PASS** | KNYC 65/65/57, KMDW 38/33/32, all final products (as T03) |
| c | CLI preliminary vs final | **PASS** | afternoon preliminaries recorded (CLINYC 21:56Z, CLIMDW 22:34Z Dec 16); timestamp rule rejects them |
| d | IEM NBS MOS 06Z runs Dec 14–16 | **PASS** | `txn` at 00Z: KNYC 64/64/46, KMDW 40/34/33; `n_x` still null (D-007); window 12Z→06Z (D-015) |
| e | NWS observations | **PASS** (with a caveat) | routine T-group METARs present; `User-Agent` required (403 without); raw text lacks the `METAR` prefix (D-012) and is sometimes missing or blanked later (D-014) |
| f | AWC METAR JSON | **PASS** | `metarType`, `rawOb` with prefix, `obsTime` (Unix s); every routine report present; agrees with NWS on all 39 shared reports |
| g | ACIS `StnData` maxt Dec 2026 | **PASS** | `sid=KNYC`/`KMDW` work; strings, `"M"` missing; equals CLI on Dec 1–16 |
| h | Station coordinates | **PASS** | KNYC 40.78333, −73.96667; KMDW 41.78417, −87.75528; KMIA 25.79056, −80.31639; KLAX 33.93806, −118.38889 → `app/stations.py` |

No FAIL, so no fallback had to kick in. The one caveat (e) has a decision anyway (D-014), because NWS gaps would cause
needless H1 waits and voids.

## Decisions

- **D-011** NBM run label from meta.json only when it is safe to trust (read before and after the fetch, 10 min after
  availability), else `latest (fetched HH:MMZ)`; fetch on time if meta.json stalls. Never pause because of it.
- **D-012** Routine METAR = `METAR` prefix (AWC) or an `SLP` group (NWS text has no prefix).
- **D-013** One ensemble call per family, Open-Meteo's hourly series; daily max over local hours, H1 at the hour.
- **D-014** H1 reads AWC and NWS each poll, keyed by observation time, AWC text first; SPEC's window, closest-report
  and `target + 90 min` void rules unchanged.
- **D-015** NBS `txn` max window is 12Z → 06Z (correction of T03's 7 AM–7 PM note; no data change).

## Surprises

1. **NWS raw text is unstable.** A report's `rawMessage` went from full text to `""` within 10 minutes (KNYC 13:51Z,
   KMDW 13:33Z/13:53Z), and `temperature.value` was briefly `null` while the T-group said 2.2 °C. KMDW's NWS feed is
   mostly 5-minute rows without text (108 of 123).
2. **No run time in Open-Meteo forecast responses.** Only meta.json has it; the forecast can be a run behind or
   ahead of meta.json for ~10 min around an update (eventual consistency).
3. **ECMWF ensemble arrives late on Open-Meteo:** the 00Z cycle was readable at 10:50Z; at 14:38Z it was still the
   newest (cycle age 14.6 h). The 24 h cycle-age limit (SPEC §5.2) leaves room, but GEFS-only fallback episodes
   will happen if a cycle is skipped.
4. **NBM on Open-Meteo trails its cycle by ~1.3 h+** (12Z readable at 13:19Z; 13Z not yet at 14:38Z). The display
   says "run 12Z" while it is 9:38 AM ET; that is honest, just older than people may expect.
5. **AWC `reportTime` is rounded to the hour** (13:51Z obs → `14:00`); match on `obsTime`.
6. **Ensemble column names change with the number of models** in the request (suffix = meta domain, not `models=`).
7. **NBS `txn` max window is 12Z → 06Z**, not 7 AM–7 PM (D-015).

## Budget

Open-Meteo: ~115 weighted calls/day for two stations (NBM hourly + 4 ensemble cycles), against 600/min (header) and
~10k/day. AWC: 100 requests/min. NWS: responses cached 2–5 min, so poll no faster than every 5 min (SPEC already does).
IEM: CLI year file ~440 KB per station; cache 15 min as SPEC says.

## For later cards

- **T06:** use the field names in the api-notes; NBM meta guard (D-011); per-family ensemble calls and freshness from
  each family's meta.json (`ens_cycles`); AWC adapter on the main H1 path (D-014); `Metar.is_routine` per D-012;
  ACIS values are strings with `"M"`; `scripts/spike_weather.py` validators show the expected shapes, and the
  fixtures listed in `tests/fixtures/README.md` are ready for offline tests (incl. a real preliminary CLI).
- **T09/T15:** CLI timestamp rule already proven on a real preliminary; H1 source order per D-014.
- **T07:** station registry in `app/stations.py` (`STATIONS`, `GAME_STATIONS`, `get_station`).
