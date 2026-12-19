# Benchmark reconciliation audit (BENCH-5)

The publication gate for `/benchmark` (`app/services/benchmark.py`) reads this file. Results appear only when **at
least 3 city-days** below say `Verdict: PASS` and their official CLI high equals the high in
`data/benchmark/prelim_g16.json`. Otherwise the tab says "In progress".

- **Audited:** 2026-12-18 ~21:20 ET by the T20 coding agent (Claude Code, Opus 5.5), from the raw public sources,
  not through the build's parsing code.
- **Selection rule (fixed before reading any audit evidence):** one city-day per station, spread evenly over the
  window: KNYC Dec 4, KMDW Dec 8, KMIA Dec 12, KLAX Dec 16.
- **What each check covers:**
  1. **Run time:** the raw IEM NBS JSON for the 00Z run of the target date (`runtime_utc`) and its daytime max
     (`txn` on the next-day 00Z row). The run started at 00:00 UTC, so 00:00 + 6 h = 06:00 UTC ≤ the 13:00 UTC
     evaluation time.
  2. **Observed high:** the raw final CLI bulletin text from IEM `/api/1/nwstext/<product>` (header, the
     "CLIMATE SUMMARY FOR" date, the `MAXIMUM` line under `YESTERDAY`), issued after the local midnight that ends
     the day; plus NOAA ACIS `StnData` `maxt` for the same date.
  3. **Row in the JSON:** the same values in `prelim_g16.json` (center, bin, outcome).

### KNYC 2026-12-04
- Verdict: PASS
- Official CLI high: 59 °F
- CLI bulletin: `202612050627-KOKX-CDUS41-CLINYC`, issued 1:27 AM EST Sat Dec 5 (06:27 UTC, after the 05:00 UTC
  midnight). "THE CENTRAL PARK NY CLIMATE SUMMARY FOR DECEMBER 4 2026", `MAXIMUM 59 354 PM` (normal 48).
- ACIS `maxt` 2026-12-04: 59. Agrees.
- NBS: `runtime_utc` 2026-12-04T00:00, row `ftime_utc` 2026-12-05T00:00, `txn` 57.0. 00:00 + 6 h ≤ 13:00 UTC.
- JSON row: center 47, observed 59 → bin 16 (59–60 °F is bin 16 of 0–19), high ≥ 47 → 1; NBS 57.0; 29 error
  pairs (IEM has no Nov 4 00Z run). Matches.

### KMDW 2026-12-08
- Verdict: PASS
- Official CLI high: 45 °F
- CLI bulletin: `202612090632-KLOT-CDUS43-CLIMDW`, issued 12:32 AM CST Wed Dec 9 (06:32 UTC, after the 06:00 UTC
  midnight). "THE CHICAGO-MIDWAY CLIMATE SUMMARY FOR DECEMBER 8 2026", `MAXIMUM 45 3:05 PM` (normal 40).
- ACIS `maxt` 2026-12-08: 45. Agrees.
- NBS: `runtime_utc` 2026-12-08T00:00, row `ftime_utc` 2026-12-09T00:00, `txn` 45.0. 00:00 + 6 h ≤ 13:00 UTC.
- JSON row: center 38, observed 45 → bin 13 (44–45 °F), high ≥ 38 → 1; NBS 45.0. Matches.

### KMIA 2026-12-12
- Verdict: PASS
- Official CLI high: 79 °F
- CLI bulletin: `202612130925-KMFL-CDUS42-CLIMIA`, issued 4:25 AM EST Sun Dec 13 (09:25 UTC, after the 05:00 UTC
  midnight). "THE MIAMI CLIMATE SUMMARY FOR DECEMBER 12 2026", `MAXIMUM 79 1:46 PM` (normal 79).
- ACIS `maxt` 2026-12-12: 79. Agrees.
- NBS: `runtime_utc` 2026-12-12T00:00, row `ftime_utc` 2026-12-13T00:00, `txn` 78.0. 00:00 + 6 h ≤ 13:00 UTC.
- JSON row: center 80, observed 79 → bin 9 (78–79 °F), high ≥ 80 → 0; NBS 78.0. Matches.
- Recomputed by hand (independent of `app/core/benchmark.py`): bias-corrected μ = 78.0 − 0.2333 = 77.7667,
  σ = 1.3309; P(high ≥ 80) = 1 − Φ((79.5 − 77.7667) / 1.3309) = 1 − Φ(1.302) = 0.0964; Brier = 0.0964² = 0.0093;
  RPS over the 20 bins = 0.0099. The JSON has 0.0964, 0.0093 and 0.0099.

### KLAX 2026-12-16
- Verdict: PASS
- Official CLI high: 76 °F
- CLI bulletin: `202612170824-KLOX-CDUS46-CLILAX`, issued 12:24 AM PST Thu Dec 17 (08:24 UTC, after the 08:00 UTC
  midnight). "THE LOS ANGELES INTL AIRPORT CA CLIMATE SUMMARY FOR DECEMBER 16 2026", `MAXIMUM 76 1:08 PM`
  (normal 66).
- ACIS `maxt` 2026-12-16: 76. Agrees.
- NBS: `runtime_utc` 2026-12-16T00:00, row `ftime_utc` 2026-12-17T00:00, `txn` 76.0. 00:00 + 6 h ≤ 13:00 UTC.
- JSON row: center 65, observed 76 → bin 15 (75–76 °F), high ≥ 65 → 1; NBS 76.0. Matches.

## Side notes

- The bulletins' 1991–2020 normals (48, 40, 79, 66 °F) are within 2 °F of our climatology centers (47, 38, 80,
  65 °F), the medians of 1996–2025 ± 7 days. A sanity check, not part of the gate.
- The build itself also stops if any of the 64 CLI highs disagrees with ACIS; none did.
