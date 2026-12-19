# Preliminary benchmark (G = 16) — pre-registration

Task T20 (BENCH-1…BENCH-6). Written and committed **before any score was computed**. Before writing it we only checked
that the inputs exist: three IEM NBS 00Z runs (Nov 1, Dec 1, Dec 16) and one ACIS series (KLAX). Every choice below
is fixed in code (`app/core/benchmark.py`, `scripts/build_benchmark.py`). Changing one after the results exist would
mean a new, labeled version of the benchmark, not an edit to this one.

## Question

How do open-weight language models served by Nebius compare with simple, controlled NOAA baselines when they
forecast the official daily high temperature, with and without the morning NBM forecast? This is **preliminary**:
16 dates are far too few to rank anything firmly.

## Sample

- **Dates:** G = 16 local climate days, Dec 1–16, 2026.
- **Stations:** `KNYC` (Central Park), `KMDW` (Chicago Midway), `KMIA` (Miami Intl), `KLAX` (Los Angeles Intl).
  64 city-days.
- **Outcome:** the official NWS daily high (°F) from the final CLI report (IEM CLI JSON; product time ≥ the local
  midnight that ends the day, SPEC §5.7), cross-checked against NOAA ACIS `maxt`. A city-day without a final CLI
  high is dropped from every arm (listed in the JSON). If CLI and ACIS disagree, the build stops for a human.

## Point-in-time contract (BENCH-3)

- **Evaluation time:** 13:00 UTC on the target date (8 AM EST, 7 AM CST, 5 AM PST).
- **Forecast run:** the IEM NBS (NBM MOS) **00Z run on the target date**. Code checks
  `run_init_utc + 6 h ≤ eval_ts_utc` for every row and stops the build on any violation. The 12Z run of the same
  day (12Z + 6 h = 18Z > 13Z) can never be used.
- **NBM daytime max:** `txn` on the 00Z row of the next UTC day (D-007: max valid 12Z → 06Z).
- Climatology uses only dates **before 2026-12-01**. The error window uses only dates before the target date.

## Bins and the binary question (fixed before outcomes, blind to the NBM forecast)

- **Center `c`:** the median of the station's climatology sample for that date (below), rounded half up to a whole
  °F.
- **K = 20 ordered bins of 2 °F:** `≤ c−19`, then `[c−18, c−17]`, `[c−16, c−15]`, …, `[c+16, c+17]`, then
  `≥ c+18` (whole-degree highs).
- **Binary event:** high ≥ `c` ("at or above the usual high for the date"), the lower edge of bin 11.
  Same question for every arm.

## Arms (2 × 2, BENCH-2)

| | Nebius open models | NOAA baselines |
|---|---|---|
| **No-Info** (city, station, date, bins) | each model gives 20 bin probabilities | **ACIS station climatology** |
| **Info-Parity** (+ the NBS 00Z daily-high forecast) | each model gives 20 bin probabilities | **statistical NWP baseline** |

- **ACIS station climatology:** ACIS `maxt` for the 30 Decembers 1996–2025, all days within ±7 calendar days of
  the target month-day (≈ 450 values; missing values skipped). Bin probabilities = sample frequencies;
  P(high ≥ c) = share of the sample ≥ c. Station observations only, never gridded reanalysis.
- **Statistical NWP baseline:** anchor `x̂` = NBS 00Z daytime max. Errors `e_d = obs_d − x̂_d` for the 30 days
  `d = D−30 … D−1` (ACIS integer highs, NBS 00Z run of each day `d`); at least 20 pairs or the row is missing.
  - **Bias-corrected (primary):** Normal(μ = `x̂ + mean(e)`, σ = `sd(e)`, ddof = 1).
  - **Raw (b = 0):** Normal(μ = `x̂`, σ = `sqrt(mean(e²))`), the spread you would estimate if you assumed no bias.
  - σ is at least 1.0 °F (guard against a degenerate window).
  - Half-degree continuity correction: bin `[a, b]` gets `Φ((b + 0.5 − μ)/σ) − Φ((a − 0.5 − μ)/σ)`, tails open.
- **Nebius models (both rows):** temperature 0, JSON only: `{"probabilities": [20 numbers]}` in bin order. Strict
  parse: 20 finite numbers in [0, 1] whose sum is within 0.02 of 1 (then renormalized), one retry on bad output,
  else "no forecast" for that city-day (never filled in). The No-Info prompt names the city, station, date and the
  20 bins; the Info-Parity prompt adds `NBM forecast of the daily high: X°F (NBM run <date>T00Z)`. Each model's
  public release date is printed; a model released on or after 2026-12-01 is flagged (it could have seen the
  answers). Bins are elicited jointly, so the bin sum-to-1 coherence error is **not reported** (BENCH-4 asks for it
  only under independent per-bin elicitation); the raw sum is kept in the row data.

## Metrics (BENCH-4)

- **RPS** per city-day over the K = 20 ordered bins: `1/(K−1) · Σ_{k=1}^{K−1} (F_k − O_k)²` (cumulative forecast vs
  cumulative outcome). Lower is better.
- **Brier** per city-day for high ≥ `c`: `(p − y)²`. Lower is better.
- Arm score = mean over its city-days.
- **95% CIs:** date-clustered percentile bootstrap, **10,000** resamples of the 16 dates with replacement (all
  stations of a drawn date come along), seed `20261216`, Mersenne Twister (`random.Random(seed).random()`).
- **Pre-registered comparisons** (paired on the city-days both arms have; difference = A − B, negative = A better):
  1. Statistical baseline (bias-corrected) − climatology: what the NBM forecast is worth.
  2. Statistical baseline (bias-corrected) − statistical baseline (raw).
  3. Each Nebius model, No-Info − climatology.
  4. Each Nebius model, Info-Parity − statistical baseline (bias-corrected).
- An **edge is claimed only when the 95% CI of the difference excludes zero** (BENCH-6). Otherwise: "no clear
  difference".

## Caveats shown on the page

- **G = 16 is small.** Percentile bootstrap intervals over only 16 date clusters under-cover: the true coverage of
  a nominal 95% interval is likely lower. Treat every interval as optimistic.
- **Winter autocorrelation.** Weather regimes last several days, so consecutive dates are not independent and the
  effective number of dates (`n_eff`) is below 16.
- The four stations share each date's weather pattern only loosely, but they share the date cluster in the
  bootstrap on purpose.
- One season, one month, four stations: no claim beyond Dec 1–16, 2026.

## Publication gate (BENCH-5)

The `/benchmark` tab shows results only when `data/reconciliation_audit.md` holds **≥ 3 city-days hand-verified**
(run init + 6 h ≤ evaluation time; observed high = the official NWS CLI bulletin) that match the JSON, and every
row passed the point-in-time check. Otherwise it says **"In progress"** and shows no numbers.

## Related work (links verified on 2026-12-18)

- KalshiBench, arXiv:2512.16030 — LLM calibration on prediction-market questions resolved after training cutoffs.
- Prophet Arena, arXiv:2510.17638 — a live benchmark of LLM forecasting.
- TimeSeek, arXiv:2604.04220 — how agentic forecasters' accuracy changes over a question's life.
- Crosier, arXiv:2609.23969 — next-day high temperatures in seven US cities; a market-implied forecast beat the NBM
  in six of seven, about 10% lower RMSE after the first hour of trading.
