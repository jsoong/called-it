# Progress

One entry per task, newest last (format: SPEC §11).

## T00 Bootstrap a deployable skeleton — 2026-12-17 08:50 ET
- Built: FastAPI `create_app()` with `/healthz` (DB `SELECT 1`, 503 on failure) and `/version` (`sha` from
  `RAILWAY_GIT_COMMIT_SHA` → Render → `SOURCE_VERSION` → `GIT_SHA` → `unknown`; `version`; `started_at` UTC);
  `Settings` with every §8.5 variable (secrets as `SecretStr`, blank values → defaults); `app/db.py` engine/session
  with Postgres URL normalization to psycopg 3; base template (nav, banner slot, Open-Meteo CC BY 4.0 + NOAA/NWS/IEM
  footer) and intentional placeholder pages for `/`, `/live`, `/leaderboard`, `/proof`, `/about`, plus a real
  `/changelog` rendering `data/changelog.yaml` (empty list, seed text); `site.css` with 18 px base font;
  `Procfile`, `railway.json` (1 replica, `/healthz`, restart on failure), `.python-version` 3.12; `pyproject.toml`
  (ruff, pytest), requirements; `scripts/check_invariants.py` with all §9 scans plus core-purity, no-LLM and
  `.env`-value checks; `.env.example` gains `JUDGE_KEYWORD` and notes on host-set variables; docs skeleton.
- Decisions: D-001 (`version` from changelog), D-002 (3.14 local interpreter, 3.12 deploy), D-003 (checker scope at
  freeze), D-004 (placeholder `/live` and `/leaderboard`).
- Verified: `pytest -q -m "not live"` 58 passed; `ruff check .` clean; `scripts/check_invariants.py` OK (git and
  `--no-git` modes); manual: ran `uvicorn app.main:app` on a free local port with a test SHA, `/healthz` 200,
  `/version` returned that SHA, `/`, `/about`, `/changelog`, `/proof`, `/static/site.css` 200, then stopped it.
- Not done / follow-ups: `UTCDateTime`, models, migrations, scheduler (T05); see BACKLOG.md for the 404 page,
  Tailwind self-hosting and the TestClient warning.

## T02 Core math: Normal reference, thresholds, parser, scoring — 2026-12-17 09:05 ET
- Built: `app/core/reference.py` — one entry point `p_ref(anchor_f, threshold_f, *, sigma_floor_f, continuity,
  members=None) -> Reference` (fields mirror `forecast_snapshots`); no members → Normal form
  `1 − Φ((T − c − x̂)/σ_floor)` via `math.erf`; members → `_p_ref_members`, a `NotImplementedError` stub for T02B to
  fill. Plus `EnsembleMembers` (family label `ECMWF+GEFS`/`ECMWF`/`GEFS`/`NONE`, count), σ priors and continuity
  per kind. `app/core/thresholds.py` — candidates, `[0.15, 0.85]` validity, band cycling by date + slot (D1 0, D2 1,
  H1 2+i), closest-to-target pick with ties → lower `T`, `None` when nothing is valid; takes a `p_of_threshold`
  callable so T02B's member form drops in. `app/core/parser.py` — §5.5 rules with `Parsed(value, reason)`.
  `app/core/scoring.py` — `brier`, `edge`, `score_forecast` (mirrors `scores`; model "no forecast" → `None`),
  `aggregate_leaderboard` (mean edge desc, ties → more settled, shared ranks, provisional < 10).
- Decisions: D-005 (parser details §5.5 leaves open: phrase + different number → ambiguous, dash vs minus,
  `degrees`, yes/no variants, `Decimal`), D-006 (leaderboard tie handling, fail-closed scoring inputs).
- Verified: `pytest -q -m "not live"` 268 passed (210 new in `tests/test_core_*.py`: Normal `P_ref` vs normal-table
  values incl. `c` and the H1 prior; thresholds for anchors 41.0/41.3/41.5/41.7 and H1 38.5 with hand tables, ties,
  no-valid-T, band cycling; the 30-case parser table + 4 extras + 0–100 property + 5,000-string fuzz; Brier/edge by
  hand; leaderboard order, ties, provisional); `ruff check .` clean; `scripts/check_invariants.py` OK (core purity,
  no-LLM).
- Not done / follow-ups: member math (steps 1–3, 5) is T02B behind `p_ref(..., members=...)`; T03 uses
  `p_ref(...)` + `pick_threshold(...)` with `sigma_floor_for(station, "daily_high")`. Parser leftovers in BACKLOG.md.

## T03 Blind Replay v1 data (Dec 14–16, hand-checked) — 2026-12-17 09:25 ET
- Built: verified IEM CLI JSON, raw CLI bulletins and IEM NBS MOS JSON by hand (live GETs) and recorded trimmed
  fixtures in `tests/fixtures/iem/` (CLI Dec 10–16 for KNYC/KMDW, 6 bulletins, NBS 00/06/12Z runs for Dec 14–16) with
  notes in `docs/api-notes/iem.md`. `app/data/iem.py` (pure: URLs, CLI rows + final-product rule, bulletin `MAXIMUM`,
  NBS rows, `txn` daytime max, point-in-time run) and `app/timeutil.py` (local-midnight helpers).
  `scripts/build_replay_v1.py` builds `data/replay/blind_replay_v1.json` + `docs/replay_v1_handcheck.md` from the
  fixtures with T02's `p_ref`/`pick_threshold`; `--fetch` refreshes fixtures; `--check` validates offline (schema,
  recomputed `p_ref`, `T`, band, NBS and CLI agreement, final CLI, bulletin cross-check, exact rebuild, hand-check
  doc mentions). Items: KNYC Dec 14 (NBM 64, T 66, 27%, high 65 → no), KMDW Dec 14 (40, T 40, 58%, 38 → no),
  KMDW Dec 15 (34, T 33, 73%, 33 → yes). Badge "Dec 14–16 settled NWS highs; NBM MOS"; no raw-sims line.
- Decisions: D-007 (NBS max is `txn`, `n_x` is null), D-008 (06Z run = latest cycle ≤ 07:00 UTC; IEM keeps only
  00/06/12/18Z; 12 h staleness guard), D-009 (outcome-blind selection rule, extra audit fields,
  `visible_before_answer`, opaque ids). No fallback to Open-Meteo needed: IEM NBS had every Dec 14–16 run.
- Verified: `pytest -q -m "not live"` 327 passed (59 new: `test_iem.py`, `test_replay_v1.py`); `ruff check .` clean;
  `scripts/check_invariants.py` OK; `scripts/build_replay_v1.py --check` OK. Each item's numbers re-derived by hand
  in the hand-check doc (raw NBS row, CLI row, bulletin line, z-table, band arithmetic, Brier).
- Not done / follow-ups: T04 must render only `visible_before_answer` fields before the answer (ids are opaque;
  `sources` URLs contain dates). T01 extends `docs/api-notes/iem.md` (confirm the `txn` window). BACKLOG: DST note on
  the climate-day boundary, no Dec 16 item.

## T04 Blind Replay UI + about/changelog — 2026-12-17 09:27 ET
- Built: `app/services/replay.py` (load + validate the v1 deck, fail closed; `ReplayPrompt` built only from
  `visible_before_answer`; `answer()` → reveal + next question or summary, scored with `core.scoring` on the stored
  `p_ref`; stateless history in a hidden field). Routes: `GET /` (Blind Replay landing: retell line, hook, REPLAY
  banner, "Dec 14–16 settled NWS highs; NBM MOS" label on every card, slider + number + 10/30/50/70/90 + Lock),
  `POST /replay/answer` (htmx partial; full page for plain posts), `GET /replay/answer` → `/`. Reveal: date, official
  high, yes/no, you vs baseline (chance + Brier), signed edge, NBM facts line, source links; summary: per-day table,
  mean Brier for you and the baseline, mean edge, beat count, Play again. `app/channels/formatting.py` (whole %,
  Brier 3 dp, signed edge, °F, dates) as Jinja filters; `app/static/replay.js` keeps the controls in sync; replay CSS
  (large type, ≥ 44 px targets, mobile breakpoint). `/about` rewritten per SPEC §6.1 (real/precomputed/not-yet-live,
  how the replay was built, stations, math incl. the continuity correction and why H1 has none, attribution, AI
  tools). `data/changelog.yaml`: v1 entry (source: own test), so `/version` now reports `v1`.
- Decisions: D-010 (stateless client-held history with restart on mismatch, whole-percent web input, reveal + next
  question in one response, no-JS full-page fallback, paused notice instead of boot failure for a bad deck).
- Verified: `pytest -q -m "not live"` 443 passed (116 new: `test_replay_service.py`, `test_replay_web.py`,
  `test_formatting.py`, about/changelog cases in `test_pages.py`); `ruff check .` clean;
  `scripts/check_invariants.py` OK; `scripts/build_replay_v1.py --check` OK. The blind test scans the landing page and
  each next-question card for every remaining item's date (5 formats), baseline (%, 2–3 dp, Brier), observed high,
  CLI product id, source URLs and reveal markup; a deliberately injected date leak made it fail (then reverted).
  Walkthrough via TestClient: landing → 3 answers → summary in 4 requests; reload returns the identical landing.
- Not done / follow-ups: not viewed in a real browser (headless run): Jason should check the page on a phone and
  the projector after deploy. Share block after the summary is WEB-8 (T18). BACKLOG: locale for date names, htmx
  self-hosting.

## T01 Spike: verify weather APIs, record fixtures — 2026-12-17 09:45 ET
- Built: `scripts/spike_weather.py` (re-runnable, read-only GETs; `--no-write`, `--only`) checks every SPEC §7
  weather source for KNYC/KMDW and records trimmed fixtures in `tests/fixtures/{openmeteo,iem,nws,awc,acis}/`:
  (a) NBM forecast + `ncep_nbm_conus/static/meta.json` run time (+ meta stability around the fetch) and the
  `gfs_seamless` fallback; (b) ECMWF `ecmwf_ifs025` (51) and GEFS `gfs025` (31) ensembles, one call each and combined,
  hourly and native 3-hourly, weighted cost from `X-RateLimit-Cost`, and each family's cycle via
  `ecmwf_ifs025_ensemble` / `ncep_gefs025` meta.json; (c) IEM CLI Dec 14–16 finals plus real afternoon preliminary
  bulletins and AFOS product lists; (d) NBS 06Z runs; (e) NWS observations; (f) AWC METAR JSON, cross-checked report
  by report against NWS; (g) ACIS `maxt` vs CLI; (h) NWS station metadata → new `app/stations.py` registry
  (KNYC, KMDW, KMIA, KLAX). Notes: `docs/api-notes/{openmeteo,nws,awc,acis}.md` (new), `iem.md` (extended);
  `docs/SPIKE_REPORT.md` (25/25 PASS, surprises, budget, hand-offs). Corrected the `txn` window wording in
  `scripts/build_replay_v1.py`'s hand-check text and regenerated `docs/replay_v1_handcheck.md` (JSON unchanged).
- Decisions: D-011 (NBM run label only when meta.json is stable and settled, else "latest (fetched …)"), D-012 (NWS
  raw text has no `METAR` prefix: routine = `SLP` group), D-013 (one ensemble call per family, hourly series),
  D-014 (H1 reads AWC and NWS, AWC text first: NWS blanked raw text it had shown minutes earlier), D-015 (NBS `txn`
  max window 12Z→06Z, correcting T03's 7 AM–7 PM note).
- Verified: live spike run 14:38 UTC, 25 checks passed; `pytest -q -m "not live"` 485 passed (42 new in
  `tests/test_fixtures.py`: every fixture parses with the fields later code uses and carries provenance, registry =
  NWS metadata, NWS routine rule = AWC `metarType` on 39 shared reports, ACIS = CLI highs Dec 10–16, preliminary CLI
  rejected by `is_final_cli`, hourly ≥ native member maxima, validator negative cases); `ruff check .` clean;
  `scripts/check_invariants.py` OK; `scripts/build_replay_v1.py --check` OK.
- Not done / follow-ups: production adapters are T06 (use D-011..D-014 and the notes); the transient "null
  `temperature` with a T-group" NWS case was seen live but not caught in a fixture (T06 should build it synthetically).
  BACKLOG: re-run the spike Friday morning; eyeball the NBM text card for D-015.

## T02B Ensemble reference: per-model demeaning, floor, raw sims — 2026-12-17 10:10 ET
- Built: the member math of SPEC §5.3 (steps 1–3, 5) behind T02's single entry point
  `p_ref(anchor_f, threshold_f, *, sigma_floor_f, continuity, members)` in `app/core/reference.py`: each family's
  members minus that family's own mean, pooled with weight 1/M; `σ_a` = population SD (ddof 0); recentered
  `x̃ = x̂ + max(σ_a, σ_floor)/σ_a · a`; `P_ref` = share of `x̃ ≥ T − c`; untouched `k_raw`/`m_raw`/`P_raw`;
  `inter_model_gap = mean(ECMWF) − mean(GEFS)`; one family alone (GEFS M = 31, ECMWF M = 51) runs the same way;
  `σ_a < 1e-9` → Normal form with the raw count kept. Each step is a small public function (`demeaned_anomalies`,
  `pooled_sigma`, `floor_scale`, `recentered_members`, `count_reaching`, `inter_model_gap`). `EnsembleMembers` now
  stores float tuples and rejects non-finite (`ValueError`) or missing (`TypeError`) members. README "The math"
  explains the ensemble baseline and the raw-sims line; `docs/api-notes/openmeteo.md` notes members come in 0.1 °F
  steps.
- Decisions: D-016 (`σ_a = 0` fallback still records raw count, `σ_a` and gap; 1e-9 °F tie tolerance so float noise
  can't drop a member that sits exactly on `T − c`; usability stays in T06, core takes any member count;
  gap sign and `None` for one family; unclipped 0/1 at far thresholds).
- Verified: `pytest -q -m "not live"` 578 passed (93 new in `tests/test_core_reference_members.py`: bimodal
  ECMWF ≈ 40 / GEFS ≈ 46 with x̂ = 44 → 55/82 and 27/82 around 50% vs a flat 31/82 with one pooled mean; spread
  floor stretches (never shrinks) with hand counts and `σ_a = √(80/82)`; flat families and lone members → Normal
  form + raw count; continuity on members incl. ties; two real float-noise ties (41.499999999999886 for 41.5);
  GEFS-only and ECMWF-only by hand; "61 of 82 sims (74%)"; large normal samples (8,200 quantiles, 32,000 seeded
  draws) match T02's Normal form within 1e-3 / 0.015, real-sized 51 + 31 within 1.5 members; 200 random ensembles
  for bounds, whole-member steps, monotonicity, mean x̂ and SD `max(σ_a, σ_floor)`; shifting one family never moves
  `P_ref`; order invariance; `pick_threshold` on member probabilities; KNYC/KMDW Dec 18 from the T01 fixtures
  (`σ_a` 0.57/0.97 under the 2.5 floor, ECMWF ~2 °F colder than GEFS, KNYC "≥ 46 °F": 14 of 82 sims vs a 51%
  baseline)); `ruff check .` clean; `scripts/check_invariants.py` OK; `scripts/build_replay_v1.py --check` OK
  (Normal path unchanged). Mutation check: 12 deliberate bugs (ddof 1, one pooled mean, no tie tolerance, floor
  factor without `/σ_a`, no floor, floor that also shrinks, raw count on recentered members, `c` ignored, strict
  `>`, gap sign, `σ_a == 0` only, no raw count in the fallback) each failed the suite; the file was restored byte
  for byte.
- Not done / follow-ups: per-member daily max / H1 value extraction is T06 (`daily_max_members`, `members_at`); T07
  stores `Reference` fields in `forecast_snapshots` and renders "k of M sims (GEFS only)". BACKLOG: alert on flat
  members.

## T05 Database, migrations, scheduler with leader lease — 2026-12-17 10:30 ET
- Built: `app/db.py` — `UTCDateTime` (`DateTime(timezone=True)`, UTC in, `tzinfo=timezone.utc` out on SQLite and
  Postgres, naive → `ValueError`), `session_scope`, ordered idempotent `MIGRATIONS` recorded in `schema_version`
  (+ `add_column_if_missing`/`create_index_if_missing`), `schema_drift`/`check_schema` (`SchemaDriftError`, a
  `RuntimeError`), `init_db()` (Postgres advisory lock → `create_all` → migrations → drift check), lease SQL per SPEC
  §8.2 (`try_acquire_lease`, `release_lease`, `lease_holder`); in-memory SQLite shares one connection.
  `app/models.py` — all 14 SPEC §4 tables with §4 indexes and unique keys. `app/jobs/scheduler.py` — `LeaderLease`
  (TTL 90 s, 10 s margin), `JobRegistry`/`JobSpec`, `run_job` (`job_runs` row, failure streaks, redacted errors,
  never raises), `AsyncIOScheduler` wiring, `SchedulerService`; `app/jobs/tasks.py` — `REGISTRY` with
  `lease_heartbeat` (30 s). Lifespan runs `init_db()` (refuses to boot on drift or no DB) and starts the scheduler when
  `SCHEDULER_ENABLED` (new setting, default on; tests off). `GET /status` (JSON: scheduler state, per-job last run /
  last success / streak, no error text); `app/admin.py` bearer guard + `GET /admin/jobs?limit=&job=`;
  `app/data/raw_store.py` (store/lookup raw payloads, refuses credential params); `app/core/privacy.py` +
  `app/services/players.py` (E.164 + `sha256(PHONE_HASH_SALT + E.164)`, refuses an empty salt); `app/deps.py`.
- Decisions: D-017 (schema names/constraints SPEC §4 leaves open: `nbm_argmax_utc`, `raw_payload_ids`, `method`,
  `model_snapshots.error`, unique snapshot versions, NOT NULL `forecasts.snapshot_id`), D-018 (no DB at boot → refuse
  to boot, `SCHEDULER_ENABLED`, leader margin, lease release on shutdown, heartbeat rows, error redaction, admin fails
  closed, raw-store credential guard). T00's `/healthz` 503 test now loses the DB after startup (D-018).
- Verified: `pytest -q -m "not live"` 673 passed (95 new: `test_db.py`, `test_lease.py`, `test_jobs.py`,
  `test_status_admin.py`, `test_raw_store_privacy.py`, plus refuse-to-boot and `.env.example` covers every setting);
  `ruff check .` clean; `scripts/check_invariants.py` OK. Card items: `UTCDateTime` → `timezone.utc` on SQLite;
  `init_db` twice (same version, `schema_version` rows written once, data kept) and a column-adding migration applied
  once; drift by dropped column, omitted column and at app boot (`RuntimeError` naming `table.column`); lease (one
  winner, renewals, expiry takeover, release, 8 concurrent first claims → exactly 1); job wrapper (failure recorded
  with streak 1, 2, reset on success; async jobs; broken bookkeeping; process survives); scheduler lifespan start →
  leader → shutdown releases the lease; `/healthz` 200/503; admin 401 (no/wrong/Basic/unset token) and 200.
  Mutation check: 5 deliberate bugs (lease takeover rule, drift check skipped, naive reads, streak never counts,
  admin open without a token) each failed the suite; files restored.
- Not done / follow-ups: no Postgres here, so the Postgres path is checked by DDL compile tests, a `live` opt-in test
  (`TEST_POSTGRES_URL`, throwaway schema) and the deploy's `/healthz` (BACKLOG). Only `lease_heartbeat` is registered;
  T06+ add their jobs to `app/jobs/tasks.py`. T16 turns `/status` into the page. BACKLOG: prune heartbeat `job_runs`.

## T06 Weather adapters + snapshots inputs — 2026-12-17 10:50 ET
- Built: `app/data/http.py` (shared `AsyncClient`, SPEC timeouts, `fetch` with 2 retries + backoff on 5xx/timeouts/
  dropped connections, never 4xx; injectable sleep); `raw_store.fetch_and_store` (every response stored, optional
  `max_age` cache); `app/data/freshness.py` (`FetchState` per source/station in `app_kv`, daily weighted Open-Meteo
  counter); `app/data/openmeteo.py` (`NbmForecast` with `daily_max`/`argmax_hour`/`value_at`/`covers`, `ModelMeta`,
  D-011 run-label rule incl. stalled meta.json, `Ensemble` with `daily_max_members`/`members_at` (linear
  interpolation)/`spans`, families with the 90 % member minimum, call weights); `app/data/metar.py` (`parse_tgroup`,
  exact °F, `Metar.is_routine` per D-012, AWC-first `merge_reports` per D-014, `latest_routine`, `closest_routine`);
  `nws.py`, `awc.py`, `acis.py` fetch + parse; `iem.py` gains `CliRow.is_final_for`, `NbsRun`, `fetch_cli_rows`
  (15-min cache) and `fetch_nbs_runs`; `app/data/inputs.py` `refresh_inputs` (per run/cycle, fallbacks, never raises
  per source) and `usable_inputs(session, station, target, now)` → `UsableInputs` (NBM + usable families + snapshot
  fields + reasons). `JobContext.http_client()` (one shared client, closed at shutdown); `formatting.nbm_run_label`.
- Decisions: D-019 (fetch cadence, successful fetch, `gfs_seamless` fallback, strict day coverage, point in time,
  inclusive limits), D-020 (`Metar.temp_c_tenths` + exact `temp_f` instead of `temp_f_tenths`, `Ensemble` shape,
  `usable_inputs` signature, `app_kv` keys, retry scope, shared client, NWS pagination, generic UA in live tests).
- Verified: `pytest -q -m "not live"` 847 passed (174 new: `test_inputs.py`, `test_openmeteo.py`, `test_metar.py`,
  `test_adapters.py`); `ruff check .` clean; `scripts/check_invariants.py` OK; `build_replay_v1.py --check` OK.
  Card items: CLI final rule (real 21:56Z/22:34Z preliminaries rejected, overnight finals and exactly-midnight
  accepted, 04:59Z rejected); T-group with dew point, temperature only, negatives incl. −0.0, missing/truncated/bad
  sign, SPECI never usable; freshness (ECMWF down 7 h → `GEFS` only with 31 members and a reason; both families and
  NBM stale → unusable; meta.json frozen → fetched on time, usable, `latest (fetched 17:00Z)`; meta.json down → still
  usable; limits inclusive at exactly 3 h / 6 h). Live: `pytest -m live tests/test_weather_live.py` 5 passed at
  15:43 UTC against Open-Meteo, IEM (CLI, NBS), NWS + AWC and ACIS. Mutation check: 15 deliberate bugs (age limits,
  cycle rule, 80 % members, run label without settle or after-read, partial-day max, argmax tie, strict `>` final
  rule, SLP rule, T-group sign, NWS over AWC, no 5xx retry, eager fallback, lookahead) each failed the suite; files
  restored byte for byte.
- Not done / follow-ups: T07 registers `refresh_forecasts` (call `refresh_inputs(ctx.http_client(), …)`, write
  snapshots from `UsableInputs`, label `gfs_seamless` honestly); T09 uses `fetch_cli_rows` + `is_final_for` and
  `acis.fetch_maxt`; T15 adds the `target + 90 min` void rule around `closest_routine`; T16 can list `all_states` and
  alert on fallback episodes. BACKLOG: raw payload growth, NWS pagination.

## T07 Live slate: questions, snapshots, lock + reveal — 2026-12-17 11:40 ET
- Built: `app/services/slate.py` — rolling D1 (KNYC) / D2 (KMDW) per SPEC §5.1: today before local noon unless
  today's NBM max is before noon (cold-front guard) → tomorrow; lock at local noon; close at the deadline and open the
  next; the guard also closes an open "today" question (freshest NBM max, even with stale ensembles) and moves its
  deadline to that moment; fail-closed opening (verified station, `usable_inputs(...).usable`, a valid `T` from
  `pick_threshold` on member or Normal `P_ref`, band by date + slot); versioned `forecast_snapshots` written only when
  the inputs change (`input_hash`, `created_at = now`), any usable family set recorded (`ens_families`, 82/51/31);
  `seed_shadow` (S0). New column `forecast_snapshots.nbm_model` (migration 2) so `gfs_seamless` is never called NBM.
  `app/services/play.py` — `open_round`, `prompt` (no hidden field; SMS records the prompt snapshot), `lock` (unique
  pair with a savepoint, `lock_ts ≤ lock_deadline` even after `roll_slate` closed it, settled/void/shadow refused,
  snapshot ≤ `lock_ts`, model snapshots ≤ `lock_ts`, crowd at lock), `visible_numbers` (the single blind gate),
  `reveal` (Baseline, raw `k of M` with "GEFS only"/"ECMWF only", AI picks with "no forecast", crowd n ≥ 3 and
  provisional < 10, facts with "(was X°F at prompt)" when the NBM moved ≥ 1 °F), `next_step` (next prompt, round
  complete + results ETA, or paused), `crowd_stats`. Jobs `refresh_forecasts` (20 min, first run 30 s after boot via
  new `JobSpec.start_after`; triggers the `refresh_models` hook, a no-op until T08) and `roll_slate` (5 min; fails
  while paused so alerts fire). `POST /admin/seed-shadow` + `GET /admin/shadow`; `create_app(clock=)`; station short
  labels. README (how the slate works, jobs/admin ops), ARCHITECTURE (module map, slate/lock flow, tests).
- Decisions: D-021 (guard input and early-close deadline, one question per code and day, snapshot hash, paused vs
  open-on-last-snapshot, `nbm_model`, job failure semantics, `start_after`), D-022 (lock check order, prompt snapshot
  validation, AI pick and crowd definitions, drift tolerance, gate for settled questions, next step), D-023 (S0
  inputs/threshold/fallback, admin JSON, app clock).
- Verified: `pytest -q -m "not live"` 940 passed (93 new in `test_slate.py`, `test_play.py`, `test_blind_routes.py`,
  `test_admin_shadow.py`; two T05 `/status` tests now derive the job list from the registry instead of pinning it);
  `ruff check .` clean; `scripts/check_invariants.py` OK. Card items: rollover at local noon for New York (17:00Z)
  and Chicago (18:00Z); cold-front guard at opening, on an open "today" question and never on tomorrow's; band
  cycling (Dec 18 D1 mid / D2 high, Dec 19 high / low) and closest-to-target `T`; fail closed (no NBM, stale NBM, no
  family, no valid `T`) and the labeled GEFS-only/ECMWF-only snapshot; unique lock (incl. a simulated race); a queued
  pre-deadline answer accepted after `roll_slate` closed the question, the deadline inclusive, post-deadline refused;
  lock-time alignment with NBM 41 → 44 °F between prompt and lock (reveal uses the lock-time snapshot and shows
  "(was 41°F at prompt)"); crowd only at n ≥ 3; the route-scanning blind test (every GET route walked from the app,
  with/without the player cookie and `HX-Request`, admin without a token, every format of every baseline, raw count,
  model pick, crowd and other player's `p`; a deliberately leaky route is caught). End to end on the T01 fixtures:
  `refresh_forecasts` opens D1/D2 for Dec 17 with 82 members, then prompt → lock → reveal. Mutation check: 20
  deliberate bugs, 19 failed the suite; the survivor (crowd excluding the locking player) is equivalent, since the
  player's own row can't exist yet when the crowd is computed; files restored byte for byte.
- Not done / follow-ups: T08 fills `tasks.trigger_refresh_models`; T09 adds `tester_p`/attach-testers, scoring and
  settlement (`expected_settlement_utc` is the ETA source); T10 renders `Prompt`/`Reveal`/`NextStep`/`LockResult` and
  the paused notice; T15 adds H1 to the roll and the observation to the snapshot hash. BACKLOG: a friendlier
  "why paused" view, an age note for old snapshots, crowd definitions on `/about`, SMS worker lag.

## T09 Settlement poller, scoring, leaderboard, S0 — 2026-12-17 17:05 ET
- Built: `app/services/settlement.py` — due daily highs (live and S0, from 01:00 local next day), final-CLI reading
  (row for the day, product ≥ the local midnight ending it, integer `high`; preliminary/missing → wait), ACIS `maxt`
  fallback from 01:15 local + 6 h (`source="acis"`, labeled), `settle_question` (unique settlement → a `scores` row per
  forecast against its lock-time snapshot and model picks → `settled` → texts queued), async `settle_daily` with one
  CLI fetch per station/year (14-min cache) and a `SettleReport`. `app/services/leaderboard.py` — player rows per
  cohort (outside/testers), Baseline / Raw sims / each model (edge vs the baseline at `model_ts`) / Crowd rows,
  `cohort_counts`, `player_rank`, channel-agnostic `Scorecard`. `app/services/notify.py` — `Notifier` protocol,
  honest `NullNotifier` (until T12), `settle-{q}-{p}` rows `held` in quiet hours else `pending`, `dispatch_due`,
  resend (`force`: testers, `-r{n}`). `app/services/shadow.py` — `autopilot-tester`, `admin_shadow` forecasts (shadow
  questions + testers only; scored at once when settled), `attach_testers`. `app/core/quiet_hours.py` and
  `core.scoring.daily_high_outcome`. Jobs `settle_daily` (15 min) and `flush_held_messages` (5 min). Admin:
  `tester_p` on seed-shadow, `POST /admin/shadow/attach-testers`, `POST /admin/settlements/{id}/resend[?force=1]`,
  text rows on `/admin/shadow`. Migration 3: `message_log.question_id`. `create_app(notifier=)`, `JobContext.notifier`.
  `play.valid_probability` made public. README (settlement, jobs, S0 ops, limits), ARCHITECTURE (modules, flow, tests).
- Decisions: D-024 (due set, 14-min cache, ACIS storage, alerting by failing the job for an hour after a fallback and
  while late, fail-closed scoring), D-025 (rows first then sends, `pending`/`skipped` statuses, `question_id` column,
  recipients, quiet-hours fallback, honest NullNotifier, resend rules, dispatch lock), D-026 (row/snapshot rules, crowd
  row vs reveal crowd, cohort ranks, scorecard, `autopilot-tester` without a web token).
- Verified: `pytest -q -m "not live"` 1025 passed (85 new: `test_settlement.py`, `test_notify.py`,
  `test_leaderboard.py`, `test_shadow_testers.py`, `test_settlement_e2e.py`); `ruff check .` clean;
  `scripts/check_invariants.py` OK. Card items: preliminary CLI ignored (real `202612162156` product), final settles
  (real `202612170618`, also exactly at 05:00Z/06:00Z midnight), missing `high` and missing row wait, outcome table,
  Brier/edge per forecast by hand (0.09 / 0.36 / +0.27, raw 30/82, Llama 0.2304, Qwen "no forecast" → None) against
  the lock-time snapshot, leaderboard ordering/tie-break/provisional (10 settled → not provisional), shadow excluded
  (S0 tester forecasts scored, in no row, crowd or count; fallback-snapshot S0 scored with `brier_raw` None;
  `attach-testers` after settlement writes the score at once), `admin_shadow` refused on live questions, quiet hours
  hold at 01:30 ET and `flush_held_messages` releases at 07:30 ET (not 07:29), ACIS fallback labeled and alerting (2
  failures in a row, then green), end to end (`refresh_forecasts` on the T01 fixtures → 5 locks → `settle_daily` →
  scores → leaderboard → held texts released once each). Mutation check: 14 deliberate bugs (score vs latest
  snapshot, inclusive quiet end, ACIS after 5 h, model edge vs deadline baseline, STOP ignored, shadow in player rows,
  shadow in reference rows, strict outcome, poll at midnight, never held, admin_shadow on live questions, crowd below
  3, no fallback alert, attach after settlement unscored) each failed the suite; files restored byte for byte.
- Not done / follow-ups: T12 implements the Linq `Notifier` (SETTLEMENT copy from `Scorecard`, key in the body);
  T10/T18 render `Scorecard`/`Leaderboard`; T15 adds `settle_h1` and void settlements; T16 alerts on the failing
  `settle_daily`. BACKLOG: evidence export route, admin void for a never-arriving high, `GET /admin/settlements`.
  The S0 seeded after this deploy settles the night of Dec 17→18 (~01:15 ET), visible at `GET /admin/shadow`.

## T10 Web live round, scorecards, play-by-text panel — 2026-12-17 12:30 ET
- Built: `GET /live` (LIVE banner; `play.next_step` for the cookie's player: the prompt card with city, station,
  threshold, morning NBM value + run and local lock time, round done + results ETA, or the OPS-4 paused notice),
  `POST /live/answer` (htmx partial or full page; `lock_ts` = request receipt time from the new `ReceivedAtMiddleware`;
  same `core.parser` as SMS; `play.lock` → `play.reveal` (You / Baseline / Raw k of M / each AI pick or "no forecast" /
  Crowd n ≥ 3 / facts with "(was X°F at prompt)") → next question; closed/already-locked/unavailable notes; bad input
  re-asks), `GET /me` (`services/history.py`: waiting calls with their reveal and ETA, settled `Scorecard`s with the
  official high, YES/NO, Brier for you/baseline/sims/each model, edge, rank + Provisional, void calls),
  `POST /me/nickname` (`core/nickname.py` rules; htmx or 303), the play-by-text panel on `/`, `/live`, `/me` and
  `GET /qr.svg` (segno, built once; hidden/404 without a valid `LINQ_PHONE_NUMBER`), cookie identity in
  `services/players.py` (`ci_player`, minted on first lock or nickname, HttpOnly/Lax/Secure in prod, 30 days rolling,
  `?ref=` → `source_tag`), `leaderboard.player_standing`, display helpers (`clock_label`, `when_label`,
  `target_day_label`, `game_number`, `phone_display`, `sms_uri`), nav "My calls", `/about` + home + README copy for
  the live round, `.env.example` note for `LINQ_PHONE_NUMBER`.
- Decisions: D-027 (player created only on first lock/nickname and never from a made-up token, receipt-time
  middleware, shared parser, refusal copy and always-200 for htmx, `?ref=`, `/me` contents, nickname rules, station-local
  times, "not running yet" AI line, `sms:…?&body=PLAY` instead of `&body=` for iOS + Android, game number shown on
  purpose).
- Verified: `pytest -q -m "not live"` 1106 passed (81 new: `test_web_live.py`, `test_web_live_blind.py`,
  `test_core_nickname.py`, formatting additions; `/me` added to the page checks); `ruff check .` clean;
  `scripts/check_invariants.py` OK. Card items: cookie identity (no player on GET, minted 128-bit token, attributes,
  Secure in prod, carried across visits, browsers apart, forged token not adopted); lock/reveal/next via plain posts
  and htmx through to "Round done" with the ETA; request-receipt `lock_ts` (1 s before the deadline locks; a probe
  route shows the stamp precedes handler time); lock-time snapshot + drift note on the web; post-deadline refusal with
  the next question; scorecard after `settle_daily` on the recorded Dec 16 KNYC final CLI (57 °F ≥ 56: You 0.090,
  baseline 0.329, sims 0.418, Llama 0.128, Qwen "no forecast", edge +0.239, rank 1 of 1 Provisional, all by hand);
  web and SMS answers score identically; blind tests still green, plus a rescan of every GET route after a web lock
  (the other question stays blind for the locker, both stay blind for everyone else); QR returns SVG; panel hidden
  without (or with an invalid) `LINQ_PHONE_NUMBER`. Rendered pages reviewed by hand. Mutation check: 11 deliberate bugs
  (handler-time `lock_ts`, cookie not HttpOnly, shadow on `/me`, panel without a number, adopting a forged token, no
  nickname filter, raw `?ref=`, no reveal on already-locked, `/me` ignoring settlements, player created on a typo, the
  origin filter on `/me`); 10 failed the suite, the survivor (dropping the `origin=player` filter) is equivalent because
  `admin_shadow` forecasts only exist on shadow questions, which the other filter drops; files restored byte for byte.
- Not done / follow-ups: T12 sets `LINQ_PHONE_NUMBER` when the bot answers (the panel appears as soon as it is set);
  T18 adds the share block and the leaderboard page (nicknames already validated); T15's H1 prompt/reveal wording is
  stubbed in the templates (`hourly_temp`). BACKLOG: per-city paused note, device transfer, web feedback form.


## T16 Ops: failure alerts + public /status — 2026-12-17 13:05 ET
- Built: `app/ops/alerts.py` (OPS-3): `failing_jobs` (latest finished run of a registered job failed, streak ≥ 2),
  a title + 7-line message (job, consecutive failures, cleaned error, failing since, last success, `/status` link,
  next reminder), Discord/Slack/ntfy formats like the autopilot's notifier, `deliver` (one POST, never raises,
  redacted errors), hourly limit per job in `app_kv`, `check_and_alert`; the `alerts_check` job (5 min, leader only;
  fails when a due alert couldn't be posted); `POST /admin/alerts/test` (200/409/502, names the deployed version).
  `/status` is now the public page (OPS-2, `status.html`): last success per data source and station (Open-Meteo NBM
  with run or fallback model, ECMWF/GEFS with cycle and members, IEM CLI, NWS, AWC, ACIS), per Nebius model, last
  Linq webhook; every job with purpose, interval, last success and OK / failed n in a row (never error text); Linq
  sandbox expiry vs Dec 23 23:59 UTC; contact count `X / 70` with 25 reserved (`players.contact_counts`); today's
  Open-Meteo calls/weight and Nebius calls/spend vs the limit; whether alerts are on, last alert and last test; the S0
  settlement check (state, source, tester forecasts scored n of m, no numbers). Same facts at `/status.json`; 503
  notice when the database is gone; footer link on every page; `ago` filter; `.env.example` notes.
- Decisions: D-028 (check in a job over `job_runs`, hourly limit from the last delivered alert, failed post retried
  and fails the job, no URL → log only, error cleaning, URL treated as a secret, `/status` HTML + `/status.json` (T05's
  four JSON checks now call `/status.json`, assertions unchanged), source rows without stale colors, contact-count
  rule for T12, UTC-day spend rule for T08, Linq expiry parsing, S0 progress without numbers).
- Verified: `pytest -q -m "not live"` 1155 passed (49 new: `test_alerts.py`, `test_status_page.py`); `ruff check .`
  clean; `scripts/check_invariants.py` OK. Card items: no alert after one failure, exactly one after the second in a
  row (exact 7 lines + title), recovery and a new streak of 1 stay quiet, a run in progress doesn't hide a streak,
  retired jobs never alert, hourly limit (held at +15/+30/+59 min, sent again at exactly +60 min with streak 4), per-job
  limits, two jobs → two alerts, HTTP 500 → `alerts_check` failed and retried 5 min later, network error text without
  the URL, no URL → nothing posted; `/admin/alerts/test` 401/409/200/502 and shown on `/status`. Status page contents
  checked as rendered text (times in ET with "N min ago"), JSON sections, no chat ids/hashes/phone shapes/secrets,
  the blind route scanner now also walks `/status` and `/status.json`. Rendered page read by hand. Mutation check: 17
  deliberate bugs (alert after 1 failure, 30-min limit, strict hour, hour started on a failed post, retired jobs
  alerting, phone scrub removed, capped counted as public, naive expiry as local, "no forecast" counted as a Nebius
  answer, spend not limited to the day, pending webhooks counted, error text on the page, streak start ignoring the
  last success, last alert not remembered, failing job shown OK, …); 16 failed the suite, the survivor (dropping the
  `ok is not False` guard) is equivalent because a successful run always has streak 0; files restored byte for byte.
- Not done / follow-ups: T08 should count Nebius spend like `status.nebius_usage` (UTC day); T12 should cap with
  `players.contact_counts(...).public` and mark webhook events `done` (the Linq row reads those). Jason: set
  `ALERT_WEBHOOK_URL` and `LINQ_SANDBOX_EXPIRES_AT` on Railway, then `POST /admin/alerts/test`. BACKLOG: database-down
  alert, stale-job alert, "recovered" post, per-source stale marks, degraded-source alerts.

## T20 Preliminary benchmark (G = 16, gated) — 2026-12-18 21:25 ET
- Built: `docs/benchmark_preregistration.md` (design, committed before any score); `app/core/benchmark.py` (pure:
  point-in-time contract `assert_point_in_time` → `PointInTimeError` unless 00Z run + 6 h ≤ 13:00 UTC, climatology
  dates < 2026-12-01, observations before the target; K = 20 bins of 2 °F around the climatology median `c`; ACIS
  climatology shares; statistical NWP baseline bias-corrected / raw b = 0 with continuity correction; RPS, Brier;
  Nebius prompt + strict 20-bin parser; date-clustered percentile bootstrap, 10,000 resamples, seeded);
  `scripts/build_benchmark.py` (`--fetch` read-only GETs → trimmed `data/benchmark/inputs_g16.json`; build →
  `data/benchmark/prelim_g16.json`; `--check`; `--models` Nebius runner, unused); `data/reconciliation_audit.md`
  (4 city-days hand-verified, one per station, from the raw bulletins, raw NBS JSON and ACIS);
  `app/services/benchmark.py` (the BENCH-5 gate: results parse + point in time on every row + ≥ 3 matching
  `Verdict: PASS` days, else "In progress" with no numbers); `GET /benchmark` (caveat card first, 2 × 2 grid with
  CIs and Missing cells, comparisons with "edge only if the CI excludes zero" verdicts, point-in-time line, models and
  release dates, audit list, design, verified arXiv links, label "Precomputed offline from stored NOAA data"); nav
  "Benchmark"; `/about` line; README section.
- Results (64 city-days, 64 of 64 rows pass point in time): RPS climatology 0.130 [0.114, 0.146], statistical
  baseline bias-corrected 0.025 [0.018, 0.034], raw 0.025 [0.018, 0.034]; NBM baseline − climatology RPS −0.105
  [−0.122, −0.088] (clear); bias-corrected − raw: RPS +0.000 [−0.002, +0.002] (no clear difference), Brier −0.008
  [−0.016, −0.002]. Nebius arms: Missing (not run).
- Decisions: D-029 (bins and binary event blind to the NBM, 00Z only, climatology window, baseline definition,
  outcome = final CLI with ACIS agreement, Nebius arms missing + runner, gate format, audit by this task, copy).
- Verified: `pytest -q -m "not live"` 1260 passed (105 new: `test_core_benchmark.py`, `test_benchmark_build.py`,
  `test_benchmark_web.py`, `/benchmark` in the page checks; the blind route scanner walks it too); `ruff check .`
  clean; `scripts/check_invariants.py` OK; `build_benchmark.py --check` OK. Point in time: boundary 07:00Z passes,
  07:01Z/12Z/next-day fail, tz-aware instants, naive refused; the build stops on a 12Z/06Z/older target run and on a
  late window run. RPS by hand (3-bin cases, uniform 2470/7600, K = 2 = Brier, perfect 0, worst 1). The four citations
  were opened on arXiv (title, authors, dates). The audit's KMIA Dec 12 baseline was recomputed independently
  (P = 0.0964, Brier 0.0093, RPS 0.0099, same as the JSON). Rendered page read by hand. Mutation check: 10 deliberate
  bugs (07:00 boundary, no 6 h lag, RPS / K, inclusive cutoff, no continuity correction, ddof 0, row-level bootstrap,
  gate at 2, gate ignoring point in time, build skipping the 00Z check) all fail the suite now; the last one survived
  at first (the 12Z test was also caught by the 6 h rule) and got its own test; files restored byte for byte.
- Data notes: IEM has no Nov 4 00Z NBS run (Dec 1–4 use 29 error pairs); ACIS lacks 30 KMDW climatology days (435
  values); every CLI high equals ACIS.
- Not done / follow-ups: Nebius arms (after T08: `--models`, see BACKLOG); σ-prior evidence and per-station extras in
  BACKLOG. Jason: nothing required; the tab is live once merged. If you'd rather audit the days yourself, edit
  `data/reconciliation_audit.md`; the gate re-reads it at startup.

## T11 Spike: verify Linq V3 API, record fixtures — 2026-12-19 11:15 ET
- Built: `docs/api-notes/linq.md` (base URL + bearer; send = `POST /v3/chats/{chatId}/messages` → 202, parts and
  link-alone rules; `message.idempotency_key` placement, 255-char limit, repeated-key behaviour; typing start/stop;
  tapbacks `love/like/dislike/laugh/emphasize/question`; effect `{screen, confetti}`; contact card share and setup;
  subscriptions: `?version=2026-02-03` confirmed, `signing_secret` only in the 201, one subscription per target URL,
  events to subscribe; Standard Webhooks signing and the 5-min window; every `message.received` field T12 reads;
  chat health + Linq's own STOP block; errors and what T12 does; rate and sandbox limits; the live account; the
  brief's proof checks). `scripts/spike_linq.py` (GET-only re-runnable checks, `--offline`; pure validators, signer,
  redaction). 20 fixtures in `tests/fixtures/linq/` from the docs, phone numbers as placeholders;
  `tests/linq_fakes.py` (load with fictional numbers, sign bodies). `.env.example` says which number goes in
  `LINQ_PHONE_NUMBER`.
- Decisions: D-030 (STOP confirmation needs `override_optout: true`; tapback only on iMessage/RCS since SMS turns it
  into a text; dedupe on body `event_id`; ±5-min signature window; `is_group: null` → chat lookup or retry, never a
  guess; refuse other payload versions; one send endpoint, 2xx accepted; keep our key charset; never touch other
  subscriptions; never store `display_name`).
- Verified: live read-only run 2026-12-19 ~16:00 UTC, 13 checks, 12 PASS: 401/2004 without bearer and 200 with it,
  74 event types incl. ours, 1 line (iMessage, ACTIVE, HEALTHY), 1 Linq-owned `chat.created` subscription, list has no
  secret, 2 direct chats (RCS, SMS; HEALTHY), contact card inactive; FAIL = `LINQ_PHONE_NUMBER` is a chat
  participant's phone, not the line. Nothing sent, nothing created. `pytest -q -m "not live"` 1303 passed (43 new in
  `tests/test_linq_fixtures.py`: fixture hygiene and validation, placeholder filling, webhook fields incl. group/SMS/
  old-version and broken payloads, the published Standard Webhooks test vector (looked up, then reproduced), key
  rule, send-body/tapback/effect/error/subscription validators, redaction, the spike can only GET, `live_checks` run
  offline against `respx` with no non-GET call and no number in any detail); `ruff check .` clean;
  `scripts/check_invariants.py` OK; branch diff scanned for phone shapes, the key and the env number (none).
  Mutation check: 6 deliberate bugs (colon in keys, undecoded secret, link sharing a message, a POST on the client,
  top-level key accepted, line check ignoring the env number) all failed the suite; file restored byte for byte.
- Not done / follow-ups: **Jason: set `LINQ_PHONE_NUMBER` (in `.env` and on Railway) to the Linq line from the
  dashboard; today it is the phone that texted the line, and the web panel/QR show it.** BACKLOG: the brief's proof
  routes (`/api/health`, `/api/turns`, `/api/brain`, START button, counters), a fail-closed check of the text number,
  the contact card PATCH for T17, line reputation on `/status`.

## T12 Linq bot: webhook, keywords, lock/reveal by text — 2026-12-19 16:57 ET
- Built: `app/channels/linq/` — `client.py` (`LinqClient`: sends to `POST /v3/chats/{id}/messages` with the key in the
  body, byte-identical retries on 5xx/timeouts, 429 after `Retry-After` ≤ 60 s, 409/2009 once; typing, `like` tapback,
  chat lookup, phone numbers, subscriptions; 29 sends per chat per minute; `opted_out`/`chat_blocked`), `webhooks.py`
  (`POST /webhooks/linq`: Standard Webhooks signature over the raw body with the env or `app_kv` secret, ±5 min, any
  `v1,` entry; dedupe on body `event_id` and (type, message id); sanitized payload (salted handle hashes, no display
  names, scrubbed text) stored `pending` with `received_at` = request arrival; 200 at once, processing in
  `BackgroundTasks`; `ensure_webhook`; `check_line`), `bot.py` (`LinqBot`: per-chat lock, atomic claim, `sweep`;
  keyword router (PLAY/START [tag | judge keyword], STOP family once + silence, HELP, RULES, SCORE, WEB as a link
  message, FEEDBACK), onboarding CONSENT+Q in one link-free message, `PUBLIC_PLAYER_CAP` → CAPPED, judge keyword →
  tester + bypass, group guard once per chat, `is_group: null` lookup, health gate (`CRITICAL`/`BLOCKED`), answer flow
  `play.lock(lock_ts=received_at)` → typing → tapback (iMessage/RCS) → REVEAL → NEXT, ASK_NUMBER once per question,
  CLOSED/first-answer-stands notes, safe re-runs; `LinqNotifier` for settlement texts), `messages.py` (SPEC §6.2 copy,
  ≤ 6 lines, plain text, ≤ 3 per inbound, no link first, key charset, override only on STOP). `process_webhooks` job
  (60 s). `POST /admin/linq/ensure-webhook` (create/reuse, secret to `app_kv` and never returned, `missing_secret`
  warning, other subscriptions untouched, plus the line check that hides the text panel when `LINQ_PHONE_NUMBER` isn't
  the line, kept across restarts). `/proof` craft list with live counts (`services/proof.py`). Migration 4
  (`webhook_events.message_id`, `attempts`, unique (type, message id)). `notify.eligible` skips unhealthy chats.
  `create_app(linq_client=)`; the Linq notifier replaces `NullNotifier` whenever `LINQ_API_KEY` is set.
- Decisions: D-031 (background processing + claim/sweep, re-run safety, which question a number answers, keyword
  details incl. Linq's whole-message opt-out words, onboarding extras, cap re-checks, health gate, group claim in
  `app_kv`, typing/tapback rows, sanitizing without a salt, the line check, banned words via `core/wording.py`).
- Verified: `pytest -q -m "not live"` 1392 passed (89 new: `test_linq_bot.py`, `test_linq_webhook.py`,
  `test_linq_client.py`, `test_linq_migration.py`); `ruff check .` clean; `scripts/check_invariants.py` OK. Card items:
  valid/bad/stale/future/tampered/missing/duplicate signatures; STOP once (with `override_optout`) then silence until
  START; PLAY with a tag; judge keyword from `JUDGE_KEYWORD` bypasses the cap and sets `is_tester` (never stored as a
  tag); #71 capped without a link, WEB as its own link message; group → exactly one reply; first outbound link-free;
  every message ≤ 6 lines and ≤ 3 per inbound; typing + tapback before the reveal (no tapback on SMS); ambiguous/
  yes-no → one ASK_NUMBER; a queued pre-deadline answer swept after a newer snapshot locks at `received_at` and its
  reveal shows the stored lock-time numbers; settlement text sent once per player per question, held at 02:00 ET and
  07:29 ET, sent at 07:30 ET; client retries (5xx, timeout, 429) reuse the hyphenated key in the body; a crashed
  worker's re-run reuses `in-{id}-{n}`. Mutation check: 14 deliberate bugs (lock_ts = processing time, tapback on SMS,
  50-min signature window, no STOP override, group answered every time, link first, STOP confirmed twice, stopped
  player answered, ASK_NUMBER every time, judge capped, key changed by the client, no 5xx retry, re-run not
  recognized, unhealthy chats texted) all failed the suite; files restored byte for byte.
- Not done / follow-ups: nothing real was sent (fake client only); the first real round trip happens after deploy.
  **Jason / autopilot after deploy:** `POST /admin/linq/ensure-webhook` (bearer `ADMIN_TOKEN`) with `PUBLIC_BASE_URL`,
  `LINQ_API_KEY`, `PHONE_HASH_SALT` and a private `JUDGE_KEYWORD` set on Railway; if it reports `line_check:
  "mismatch"`, set `LINQ_PHONE_NUMBER` to the Linq line (T11 finding). T17: contact card + confetti on the same
  client/notifier. T18: feed + `/api/*` brief routes (BACKLOG). BACKLOG: burst note, delivery latency, payload
  pruning after the sandbox, in-memory limits for one replica, admin webhook view.

## T14 v2: fixes from own testing + changelog — 2026-12-19 13:05 ET
- Inputs: **peer notes were missing** (`feedback/peer-notes.md` didn't exist; H09 not ready) and no R1 review (T13) is
  in this tree, so the card's fallback applies: the two most valuable fixes from my own testing, cited
  `source: "own test"`. Jason will add peer notes later (BACKLOG has the hand-off; PROG-3 still needs 2 peer-note fixes).
- Own test: a scripted walk on the test fakes (text: PLAY → 65 → "maybe 40?" → 40% → SCORE/HELP/RULES → 70 → "hi" →
  WEB; web: `/live` before and after a lock; then the same with Chicago paused), reading every message and page.
- Built: (1) text bot — after the active question is locked, the text is parsed first; `bot.tries_an_answer` (a
  number, several numbers, or out of range) still gets "Your first answer stands" + next, while chatter ("thanks!",
  "hi", yes/no) gets just the next step (one message, no typing/tapback). Before: "hi" got "Your first answer stands:
  you 40%." (2) `play.NextStep.waiting_cities` (daily-slate cities with no open question when the player's round is
  done) → SMS `WAITING_LINE` appended to the round-done line ("Chicago's question isn't open yet: we open a question
  only once fresh forecast data is in. Text PLAY later.") and the same note on the `/live` round-done card ("Check back
  later."), via `formatting.waiting_label`. Before: calling New York with Chicago paused ended on "You've called every
  open question" with no word about Chicago. (3) The **v2** changelog entry: live round on the web (T10), play by text
  (T12), and both fixes with before/after evidence; all `source: "own test"`.
- Decisions: D-033 (chatter vs answer attempts; waiting cities derived from open questions, covering paused and
  between-noon-and-roll; copy appended to SPEC §6.2's round-done line, which keeps its wording). D-032 is left to the
  T08 branch that hasn't merged.
- Verified: `pytest -q -m "not live"` 1430 passed (38 new in `test_v2_fixes.py`; baseline 1392); `ruff check .` clean;
  `scripts/check_invariants.py` OK. Mutation check: 5 deliberate bugs (no chatter branch, ambiguous counted as chatter,
  `waiting_cities` always empty, web note hidden, SMS line dropped) each failed 1–7 of the new tests; files restored
  byte for byte. Changelog renders v2 above v1 with the tag link and no banned words.
- Not done / follow-ups (BACKLOG): peer-note fixes when the notes arrive; `run 11Z` → local run time (copy change, waits
  for feedback); the waiting-city note under the open question too. Nothing was sent anywhere (fake Linq client).

## T15 H1 fixed-hour question (METAR T-group settlement) — 2026-12-19 13:26 ET
- Built: H1 in the slate (`slate.py`): `next_h1_target` (09:00/15:00/21:00 ET, lock −2 h, first deadline after now,
  so from 19:00 ET it is tomorrow 9 AM), `open_h1_question` (NBM at the target hour, each usable family's members at
  that hour, `σ_floor` 1.5, `c` = 0, band slot 2 + index, fail closed), `_roll_h1` (one open H1, opened on the roll
  that closes the previous one), H1 snapshots with the latest routine observation (`obs_time_utc`, `obs_temp_f`,
  `raw_payload_ids["obs"]`) and the observation in their `input_hash` (daily hashes unchanged), H1 kept on its last
  snapshot without a usable observation. `app/data/observations.py`: AWC + NWS read together (D-014), the latest
  routine T-group report stored in `app_kv` by `refresh_forecasts`, usable ≤ 3 h. Settlement (`settlement.py`):
  `hourly_temp_outcome` (`1[temp_f ≥ T]`, no correction), `h1_reading` (closest routine T-group report in
  `[target − 30, target + 5]`, ties → earlier), `void_question`, `settle_h1` (from target + 10 min; waits before
  target + 90 min; voids at/after it only when a feed answered; texts through the notifier) and the `settle_h1` job
  (5 min; fails while both feeds are down or 15 min after a void). Copy: text QUESTION (H1) `NYC (Central Park) at 3
  PM EST today: 41°F or more?` + `NBM: 40°F for that hour (run 12Z) · Latest obs: 38.5°F at 1:51 PM EST` + lock time,
  H1 settlement line, web H1 card/scorecard/`/me` void line, `/status` METAR rows; H1 is first in every round (was
  already in `ROUND_ORDER`). `/about` + README: why H1 has no continuity correction, how H1 opens, settles and voids,
  METAR sources; api-notes (NWS, AWC) usage; `.env.example` note on `NWS_USER_AGENT`.
- Decisions: D-034 (observation store and 3 h freshness, H1 needs an observation, hash covers time + T-group, parity
  by one snapshot, strict next-deadline rule, settle from target + 10 min, void only when a feed answered and the
  15-min alert window, stored reading fields, copy, test fakes, no migration).
- Verified: `pytest -q -m "not live"` 1472 passed (42 new in `tests/test_h1.py`; four slate assertions that listed
  every code now name H1; baseline 1430); `ruff check .` clean; `scripts/check_invariants.py` OK. Card items: target/
  lock times across the day boundary (06:59:59/07:00 ET, 9 PM = 02:00Z next UTC day, 18:59:59/19:00 ET → tomorrow,
  New Year's Eve) and DST; routine vs a closer SPECI (AWC prefix and NWS without SLP); T-group with and without dew
  point, negative (−0.6 °C = 30.92 °F), a routine report without a T-group; closest report, ties → earlier, window
  edges −30/−31/+5/+6; waiting at +10/+30/+89:59 vs void at exactly +90 (no scores, status void, not due again);
  both feeds down at +120 never voids; parity (prompt facts == the snapshot facts T08's `facts_for` reads; a new
  observation → v2 for the model hook); end to end on the recorded T01 METARs (`refresh_forecasts` at 06:30 ET opens
  the 9 AM H1 with the 05:51 report, three locks, `settle_h1` at 09:10 ET settles on AWC's 08:51 report — NWS had
  blanked that text — 35.96 °F, scores against the lock-time snapshot, one text with `Settled: NYC 9 AM EST Thu Dec 17
  = 35.96°F (NWS METAR) -> …`); a blind scan of every GET route with an open H1; `/me` renders a settled H1 scorecard
  and a void H1. Mutation check: 19 deliberate bugs (void at +89, SPECI accepted, `c` = 0.5, lock −1 h, obs not in the
  hash, void with feeds down, settle at the target, ties to the later report, outcome with −0.5, `≥` deadline, 4 h
  obs age, H1 not first, daily settlement copy, obs not required, `σ_floor` 2.5, window +6, no void alert, older obs
  replacing newer, snapshot without obs) all failed `tests/test_h1.py`; files restored byte for byte.
- Not done / follow-ups (BACKLOG): extend the parity test to T08's real model prompt once T08 merges (its
  `facts_for` already reads the snapshot's observation, so no code change is needed there); a 5-min observation
  refresh; a void text; an outage cap/admin void for H1; the stored observation on `/status`. Nothing live was called
  (respx fakes only).

## T18 Leaderboard, /proof feed, share block — 2026-12-19 18:56 ET
- Inputs: **T08 (Nebius) had not merged** (its branch is blocked), so the card's fallback applies: `/proof` lists the
  configured models as "coming" and `/leaderboard` names models without a scored pick as "coming", with no call
  counts, response times, release dates or prices (MOD-6 waits for T08's catalog). No numbers were invented.
- Built: `/leaderboard` (WEB-6, `leaderboard.board_page`): players and Baseline / Raw 82 sims / each model / Crowd
  ranked together in one aggregation (mean edge, ties → more settled, shared ranks), mean Brier column, Provisional
  badges, forecaster badges, counters (outside players and settled calls, testers excluded, settled questions, people
  who played on the web / by text), `?cohort=testers`, empty and "no outside player yet" states, a "how the board
  works" card (incl. why its crowd differs from the reveal's). `/proof` anonymized text feed (WEB-7,
  `proof.text_feed`): last 10 round trips with time, iMessage/SMS/RCS (from the stored payload), what happened,
  question code, typing ✓, tapback ✓ / "not on SMS", reply time (= reveal latency for a lock), question state; no
  phone numbers, chat ids, names, text or probabilities (also after settlement); shadow questions and unanswered
  texts left out; unique-sender counts with testers apart. `/api/turns` (same feed as JSON) and `/api/health` (alias
  of `/healthz`) from the Linq brief. Share block (WEB-8, `channels/share.py`, `partials/share_block.html`,
  `static/share.js`) after the replay summary and on live "Round done": read-only text box, Copy (clipboard API +
  `execCommand` fallback), Share on phones; replay text gives the result, live text no numbers at all; link from
  `PUBLIC_BASE_URL` (`/live?ref=share`). `/about` links the leaderboard and proof; stale "Live round (opens in v2)"
  button fixed.
- Decisions: D-035 (one combined board vs the player-only SMS rank, joined counts as one total per cohort, what a
  round trip is, no probabilities in the feed even after settlement, `/api/*` routes, share placement and copy, MOD-6
  fallback, merge notes for T08: identical `latency_label`, Nebius card in its own partial).
- Verified: `pytest -m "not live"` 1506 passed (34 new: `test_leaderboard_page.py` 8, `test_proof_feed.py` 13,
  `test_share_block.py` 11, `test_board_proof_blind.py` 2; baseline 1472); `ruff check .` clean;
  `scripts/check_invariants.py` OK. Card items: blind scan of `/proof`, `/api/turns`, `/leaderboard` (both cohorts,
  page + htmx, no cookie / viewer / locker / tester) with open questions, model picks, a crowd, web and text locks and
  feed rows about the open questions present → no hidden number in any format, no locked answer, nothing phone-shaped,
  while the settled question's rows do show; an injected open baseline is caught. Counters checked against
  independent SQL. Feed through the real bot with the fake Linq client (nothing sent). Rendered pages read by hand
  (badge wording changed after reading). Mutation check: 6 deliberate bugs (no "sent" filter, tapback on non-locks,
  shadow rows kept, separate player/forecaster rankings, testers counted outside, share block mid-round) all failed
  the new tests; files restored byte for byte.
- Not done / follow-ups (BACKLOG): release date + cost per call once T08 merges; the Linq brief's `POST /api/brain`
  browser tester, START button and web page-visit counter; feed worker-lag/delivery columns; own-row highlight.
  Jason: nothing required for this card.

## T19 v3: rotate Friday rounds into Blind Replay — 2026-12-19 19:35 ET
- Inputs: **Friday's (Dec 18) live questions were not reachable from this worktree**. No deployed endpoint exports
  per-question snapshots, the local `DATABASE_URL` is SQLite, and the endpoint added here isn't live until the
  autopilot deploys it. So the card's fallback applies: the replay keeps its v1 items, and the export path is written
  and tested. No v2 file is committed and nothing was invented. **T17 (contact card + confetti) didn't ship**, so the
  v3 changelog leaves craft out. **T08 (Nebius) hasn't merged**, so an export today lists every configured model as
  "no forecast".
- Built: `app/services/replay_export.py`: `export_replay(session, day, models, now)` turns a date's settled D1/D2 live
  questions into the v2 document. Numbers come from the blind gate `play.visible_numbers(q, None)`: the snapshot at
  the lock (baseline, raw sims `k of M` + family label, NBM value/run, GFS fallback named), each configured model's
  last pick ≤ the lock with its time (`null` = "no forecast"), the CLI or ACIS settlement and public links. It uses
  opaque `v2-n` ids and a date-free badge, includes no player data, and lists left-out questions under `skipped`.
  `GET /admin/export/replay?date=` (bearer, read-only → `{ready, problem, document}`). `scripts/build_replay_v2.py`
  (GET from `PUBLIC_BASE_URL` by default, `--database-url` SELECTs only, `--from-json`, `--check`; writes only a
  passing document; exit 0/1/2; never prints the token). `services/replay.py`: v2 item fields (`raw_sims`,
  `models`, `lock_deadline`, `settlement_source`, `anchor_name`, `tz`, per-item `badge`) checked on load (p = k / M,
  picks at or before the lock, known family, settlement links). The hidden-field list now covers the v2 fields.
  `combine_decks` puts v2 items first and fills up to 3 with v1. `reveal_for` adds the raw-sims line and model lines
  with Brier scores. `main.load_replay_deck(v1, v2)`: a missing v2 file is fine and a broken one is skipped. Templates
  show per-item badges, the anchor name, the raw-sims and AI rows ("no forecast", and "Open-weight AI: no forecast"
  when no model is listed) and generic source links. The **v3** changelog entry covers H1, `/status` + alerts,
  leaderboard, proof feed, share box, benchmark and the replay export, all `own test` with evidence, and says
  Friday's rounds aren't in the replay yet. `/about` and README describe the replay of live rounds, the export and
  its limits.
- Decisions: D-036 (fallback, as issued = at the lock via the gate, what's exported, deck order and cap, blind ids
  and badge, load checks, T04 tests pin v1 via `replay_v2_path=None`, v3 changelog contents).
- Verified: `pytest -m "not live"` 1544 passed (38 new in `tests/test_replay_v2.py`; baseline 1506; two existing
  assertions updated for new labels/order: `ReplayPrompt` gains the non-hidden `badge` + `anchor_name`, and the T14
  test finds v2 by version now that v3 is newest); `ruff check .` clean; `scripts/check_invariants.py` OK;
  `build_replay_v2.py --check` (no file → fallback) and `build_replay_v1.py --check` OK. Card items: the replay works
  with v1 only, a missing or broken v2, v2 only, and both; v2 reveals show baseline, `35 of 82` / `10 of 31, GEFS
  only`, each model's pick with its time and Brier, and "no forecast" for a failed or missing pick. Pre-answer cards
  are scanned for every v2 item's date, baseline, sims and picks. Admin export: 401s, read-only, an open question's
  baseline never in it. Script: mocked GET (bearer, GET only, token never printed), 401/404/502 write nothing, DB mode,
  nothing settled → exit 2, tampered file and dated badge refused by `--check`. Rendered pages read by hand.
  Mutation check: 13 deliberate bugs failed the suite (v1 before v2, no pick-time check, raw p unchecked, v2 fields
  not hidden, no cap at 3, dated ids, dated badge, configured models dropped, unsettled exported, broken v2 pausing
  the replay, "no forecast" shown as 0%, raw-sims row hidden, empty export written). One survived and is equivalent:
  dropping the shadow filter, because shadow questions are always `S0` and the gate refuses them anyway. Files
  restored byte for byte.
- Not done / follow-ups: **Jason (or the next run), after this deploys:** `python scripts/build_replay_v2.py` (needs
  `ADMIN_TOKEN` + `PUBLIC_BASE_URL` in `.env`; exit 2 = nothing settled), then commit
  `data/replay/blind_replay_v2.json` and deploy. Friday's rounds then play first. BACKLOG: crowd line in the v2 reveal,
  H1 replay wording, optional DB-backed rotation.

## T22 Hardening: invariants, privacy, acceptance script — 2026-12-19 20:00 ET
- Inputs: **`PUBLIC_BASE_URL` is empty in this worktree** and no deployed URL is recorded anywhere in the repo, so the
  card's "else document" applies: `scripts/acceptance.py` was not run against a live site; it runs against the real
  app in-process in `tests/test_acceptance_script.py`. **H03 (`docs/briefs/help-answers.md`) wasn't there**, so no
  `/help` format was applied (USR-6); the evidence export is still unbuilt (BACKLOG, for T23).
- Built: `scripts/check_invariants.py` gains checks only (T00's untouched): banned words in `app/**/*.py` string
  literals; phone shapes in every other file; `secret-log`/`pii-log` (print/log calls passing secrets or
  phone/handle/chat-id values); `pii-column` (models); `env-file` (no tracked/un-ignored `.env*` or database files);
  `pages` (the app rendered in-process on a temp SQLite file with a canary text player; every public GET route must
  load and carry no banned word, phone, secret, `.env` value or canary id/hash; REPLAY/LIVE banners; `/about` + README
  attribution), `--no-pages` to skip. `scripts/acceptance.py --base-url` (read-only: pages 200 in ≤ 3 s, `/version`,
  `/healthz`, banners, blind `/live` + public JSON, phones except the advertised `sms:` line, copy, attribution,
  unsigned/badly signed webhook → 401, changelog v1–v3; exit 0/1/2). `scripts/smoke_concurrency.py` (25 concurrent
  `GET /`, `POST /replay/answer`, signed webhooks + redeliveries, in-process with a fake Linq client).
  `scripts/replay_all.py` (rebuild every reading from its raw payload, the outcome, the lock-time bindings and every
  score; read-only). Finished scans in `tests/test_hardening_scans.py`: every visitor POST route (enumerated) is
  blind-scanned; texts before a lock carry no hidden number; every GET route incl. admin (bearer) shows no texter's
  number (5 formats), chat id or hash after real bot rounds. README: v3 status, architecture diagram, station map,
  privacy, the 7-question Q&A cheat sheet (no internal strategy, no live judge keyword), the new check commands.
- Decisions: D-037 (checker additions and why each is shaped so T00's tests still hold, `pages` in the gate and fail
  closed, the advertised-line allowance and structural blind check for acceptance, in-process smoke run, rebuild
  scope without a `p_ref` refit, fallbacks).
- Verified: `pytest -m "not live"` 1584 passed (40 new: checker 10, acceptance 11, smoke 4, replay_all 11,
  hardening scans 4; no existing test changed; baseline 1544); `ruff check .` clean; `scripts/check_invariants.py` OK (~5 s with
  pages). `smoke_concurrency.py` at n = 25: 105 requests, 0 errors, webhook p95 1.8–2.1 s, 75 texts recorded by the
  fake client, all checks pass. `replay_all.py` on an empty DB exits 2; on a settled fixture DB it rebuilds 3/3 scores.
  Mutation checks: LIVE banner renamed → `pages` finding; CC BY 4.0 + link removed from about/footer → 2 attribution
  findings; a `log.info(chat_id)` in the bot → `pii-log`; each tampering (edited score, model Brier, reading vs raw,
  missing raw id, stale snapshot or model binding, score on a void question, missing score) fails `replay_all`; refused
  webhooks fail the smoke run; files restored byte for byte.
- Not done / follow-ups (BACKLOG): **Jason / autopilot after deploy:** `python scripts/acceptance.py --base-url
  <live url>` (no secrets; exit 0 expected; 2 = unreachable). Evidence export (USR-4/6) for T23; `p_ref` refit in
  `replay_all`; suite time ~2 min 7 s (just over SPEC §10's 2 min).

## T21 v4: answers in words and ratios, measured from the text log — 2026-12-19 20:31 ET
- Inputs: **outside-user feedback was missing** (`feedback/user-feedback.md` didn't exist; H12 not ready), and the
  card's fallback source, **real usage from the DB, wasn't reachable** either (local `DATABASE_URL` is SQLite with no
  file, `PUBLIC_BASE_URL` empty, no deployed URL recorded). So no outside text was read, the fix comes from own
  testing, and the v4 line cites `source: "own test"` (not "usage data", which would claim data I never saw). The
  measure is built and runs on the live log after deploy. PROG-3's outside-user change stays open for Jason's notes.
- Built: (1) **parser rule 6** (`app/core/parser.py`): where §5.5 ends in `ambiguous` or `no_number`, one ratio
  (`7 out of 10`, `1 in 3`, `3/4`, `65/100` → `ratio`) or one number in words (`seventy`, `sixty-five percent`,
  `a hundred`, `zero chance` → `words`) now locks; guards: N ≤ M, M 2–100, `/` only over 2/3/4/5/10/100 (so `12/19`
  stays ambiguous), no other number, single-digit words only marked or alone ("no one knows" stays unread), two
  number words → ambiguous, word temperatures skipped. `extended=False` = the v3 parser. Before: "seventy",
  "7 out of 10", "3/4" each got ASK_NUMBER and nothing locked; after: they lock at 70%, 70%, 75% on the first text.
  (2) **Usage metric** (PROG-4): `app/services/usage.py` (answer texts = inbound `answer` rows for a question not yet
  locked, words from the sanitized payload; v3 vs v4 unread counts/rates on the same texts, newly read, reasons left;
  with `change_at`, answer texts and ASK_NUMBER replies before vs after; outside players and testers apart;
  aggregates only), `GET /admin/export/usage[?change_at=]` (bearer, read-only, 422 without a zone),
  `scripts/usage_metrics.py` (GET from `PUBLIC_BASE_URL`, `--database-url` SELECTs only, `--from-json`, `--json`;
  exit 0/1/2; never prints the token or a text). (3) The **v4** changelog entry (opens v4; T23 completes and tags).
- Decisions: D-038 (fallback and why "own test", which fix and why, rule 6 only after v3 fails, the guards, metric
  definitions, `/version` reports v4 from this deploy because it reads the newest changelog entry).
- Verified: `pytest -m "not live"` 1651 passed (67 new in `tests/test_v4_fixes.py`; baseline 1584; T19's changelog
  test now finds v3 by version instead of position, content checks unchanged); `ruff check .` clean;
  `scripts/check_invariants.py` OK. Metric on a real bot round with the fake Linq client: outside answer texts
  "yes", "seventy", "1 in 3" → v3 3/3 unread (100%) → v4 1/3 (33.3%, the bare yes); asks 1/1 before the change time,
  0/2 after; tester cohort apart; no text, id or phone shape in the output. Randomized check: every text v3 reads
  keeps its value. Mutation check: 8 deliberate bugs (`/` over 19, digit words in prose, N > M, words when v3 read
  a number, no word-temperature skip, texts after a lock counted, testers in the outside cohort, `>` at the change
  time) each failed the new tests; files restored byte for byte.
- Not done / follow-ups (BACKLOG): **Jason / autopilot after deploy:** `python scripts/usage_metrics.py --change-at
  <deploy time>Z` and quote the outside rates in the v4 evidence (T23 or by hand); paste `feedback/user-feedback.md`
  for a `UF-n` fix (PROG-3). Web answers use a number field (texts only are measured). Ranges, "likely" and other
  `/` denominators stay unread by design. Nothing was sent anywhere (fake Linq client).

## T23 Release v4: README, proof, submission draft — 2026-12-19 15:55 ET
- Inputs: **`PUBLIC_BASE_URL` empty and no reachable database** (local SQLite, no file), so no live number could be
  read: the evidence in `docs/SUBMISSION.md` is placeholders plus the one command that fills them. No
  `docs/briefs/help-answers.md` (H03), so no `/help` format (USR-6). T08 (Nebius runtime) and T17 (contact card,
  confetti) never merged, so the draft and `/about` say so instead of claiming them.
- Built: (1) **`GET /admin/export/evidence`** (SPEC §6.3, USR-1…4; never built before): `app/services/evidence.py`
  (answers = `origin=player` forecasts on non-shadow questions; outside totals with the excluded testers beside each:
  players web/text, answers, settled answers, players with a settled answer, active on 2+ days; daily new/active on
  Eastern dates; outside invite tags; text contacts incl. STOP and capped; feedback counts with ≤ 3 consented outside
  quotes, scrubbed again; de-identified player records) + `scripts/evidence_summary.py` (Markdown lines for the
  submission; GET with the bearer, `--database-url` read-only, `--from-json`; exit 0/1/2). (2) **START button**
  beside "Text PLAY now" in the play-by-text panel (Linq brief; QR keeps PLAY). (3) **`/about`** up to date for v4
  (text play live and how answers are read, Nebius wired but not running, "What we store"); `/proof` banner says v4
  is out. (4) **v4 changelog** completed (T21's line kept verbatim + START button, About, evidence export; v3/v4
  times corrected to Eastern). (5) `scripts/acceptance.py` expects v1–v4. (6) **`docs/SUBMISSION.md`**: title,
  retell, hook (+ a hook without AI picks if Nebius isn't live), links, judge path (web + `PLAY <JUDGE_KEYWORD>`),
  Linq proof as built (incl. what isn't), Nebius proof (honest: wired, not running; what to paste if it goes live),
  AI tools, from-scratch statement + libraries, evidence placeholders + commands, 60 s video script, 7-question Q&A,
  a before-you-paste checklist. (7) README final pass (status v4, START, evidence section + script, known limits).
- Decisions: D-039 (build the export here and its definitions, de-identified records for USR-1, START button yes /
  `/api/brain` + visit counter no and why, honest copy, changelog time fix, no private keyword in the repo).
- Verified: `pytest -m "not live"` 1678 passed (27 new: `test_evidence_export.py` 17, `test_release_v4.py` 10;
  baseline 1651; no existing test changed); `ruff check .` clean; `scripts/check_invariants.py` OK. In-process: `/`
  shows both `sms:` buttons, `/changelog` headings v4 → v1, `/version` = v4, `/about` and `/proof` 200. The draft
  was checked for the configured judge keyword without printing it (0 matches as a word). Mutation check: 7 bugs
  (shadow counted, unconsented quotes, testers in outside totals, no scrub, tester tags listed, 2+ days off by one,
  START button removed) each failed the new tests; files restored byte for byte.
- Not done / follow-ups (BACKLOG): **Jason after deploy:** `python scripts/evidence_summary.py`,
  `python scripts/usage_metrics.py --change-at <v4 deploy>Z`, `python scripts/acceptance.py --base-url <live url>`,
  then fill SUBMISSION's placeholders in the portal text only. Linq brief `POST /api/brain` + page-visit counter not
  built; Nebius proof items open until T08 runs (then update `/about`, README, SUBMISSION).

## T08 Nebius open models: input-hash snapshots — 2026-12-19 17:32 ET
- Built: picked two open-weight families from `GET /v1/models` (live): **Qwen3 30B** `Qwen/Qwen3-30B-A3B-Instruct-2507`
  (Alibaba, 2025-07-30, $0.10/$0.30 per 1M) and **gpt-oss 120B** `openai/gpt-oss-120b` (OpenAI, 2025-08-05,
  $0.15/$0.60), both Apache-2.0 with JSON mode; `config.DEFAULT_NEBIUS_MODELS` used when a key is set and
  `NEBIUS_MODELS` isn't. `app/core/model_prompt.py` (pure: catalog with release dates/prices/request settings, facts,
  SPEC prompt (daily + H1), input hash, request body, strict `{"probability": x}` parser, cost estimate);
  `app/data/nebius.py` (`chat_completion` with 5xx/timeout retries and no 4xx retries, `read_completion` ignoring
  reasoning text, `list_models`); `app/services/models_llm.py` (gate on the latest row's hash, one retry on a malformed
  reply then "no forecast", HTTP failures logged and asked again next run, spend cap on the UTC day shared with
  `/status`, one row per call with request body, raw response, latency, tokens, cost, prompt/input hashes, ≤ 4 calls
  at once, one refresh per event loop). Jobs: `refresh_models` (20 min, first run at 60 s; fails on HTTP errors or the
  cap) and the real `trigger_refresh_models` after new snapshots (never fails the weather job). Migration 5:
  `model_snapshots.request_body`. Reveals show each pick's response time (web "answered in 420 ms", text "35% in
  420 ms"); `/proof` Nebius section and `/proof.json` (IDs, family, release date, license, price, calls, answers,
  no-forecasts, median response, avg cost, one real call with the answer masked until its question settles).
- Decisions: D-032 (models and default, request settings, prompt facts incl. unknown run and GFS anchor, hash = SPEC
  fields + anchor + prompt version, final vs retryable failures, row fields, spend cap, jobs and lock, response times,
  `/proof` masking).
- Brief (`docs/briefs/nebius.md`): model ID + Token Factory code in the repo, key only in env; model name and actual
  response time beside the result in reveals, `/proof` and the server response `/proof.json`. "Token Factory recorded
  the tokens" needs credits (below).
- Verified: `pytest -q -m "not live"` 1450 passed (58 new in `tests/test_models_llm.py`; `test_linq_migration.py` now
  compares with the newest migration instead of pinning 4); `ruff check .` clean; `scripts/check_invariants.py` OK.
  Card items: respx tests for valid → stored, malformed → retry → no forecast (and never re-asked for the same facts),
  unchanged hash → no call (also a new snapshot whose model-visible facts didn't change), new facts → call, 402 →
  logged and retried next run, spend cap, trigger right after `refresh_forecasts`, lock binds picks with
  `model_ts ≤ lock_ts`, zero Nebius calls during web lock/reveal, `/proof` masks open answers. Live: `GET /v1/models`
  test **passed** (both picks listed); the completion test **failed with HTTP 402 `credit_balance_exhausted`** for both
  models (the account has no credits; the code logged it as designed). Mutation check: 10 deliberate bugs (gate
  ignoring the hash, no retry, invalid not final, sample unmasked, cap ignored, HTTP error treated as final, parser
  taking strings, hash without the run, no latency in the text line, trigger raising) all failed the suite; files
  restored byte for byte.
- Retry + merge (2026-12-20 11:01 ET): merged `main` (T14–T23). Conflicts kept both intents: `/proof` = T18's craft
  list + text feed + `/api/turns` and T08's Nebius section, now in T18's `partials/proof_models.html` slot, plus
  `/proof.json`; T18's identical `latency_label` merged as one. Also wired what T18/T23 left for T08's merge: the
  leaderboard's model rows show release date and cost per call (`leaderboard.model_facts`; "no settled pick yet"
  instead of "coming"), `/about`, README and `docs/SUBMISSION.md` say the models run (Nebius proof section filled in,
  `[N]` calls/`[ms]` left for Jason), and T15's parity test builds the real model prompt and checks the model hash
  moves with the observation. Tests that pinned the old copy (`test_release_v4.py` "not running yet",
  `test_leaderboard_page.py` "coming", `test_linq_migration.py` "latest = 4") assert the new facts.
- Verified live (retry): the account has credits now. `pytest -m live tests/test_nebius_live.py` **2 passed**
  (Qwen3 30B 0.45 in 743 ms, 133/10 tokens; gpt-oss 120B 0.37 in 748 ms, 183/69 tokens). One more call per model
  recorded the completion fixtures (replacing the constructed ones): JSON mode and `reasoning_effort` accepted;
  gpt-oss's thinking is in `message.reasoning`. After the merge: `pytest -q -m "not live"` 1738 passed;
  `ruff check .` clean; `scripts/check_invariants.py` OK (incl. T22's new scans).
- Not done / follow-ups: **Jason:** set `NEBIUS_API_KEY` on Railway if it isn't (`NEBIUS_MODELS` optional, defaults
  to the pair), then check Token Factory's usage page shows the Dec 20 calls and screenshot it for SUBMISSION's
  "Nebius proof" (and fill `[N]`/`[ms]` from `/proof.json`). T20 can run its Nebius arms with these IDs. BACKLOG:
  rate-limit headers, structured outputs, cached-input pricing, price check.

## Platform v2 Peer-review fixes (PN-1…PN-3), reveal bars, post-T08 checks, doc sync — 2026-12-20 08:05 ET
- Built (Jason's brief, run in the main checkout; templates, CSS and client-side JS only: nothing in `app/services`,
  `app/core`, `app/data`, the schema or the Linq webhook changed): **PN-1** the typed box sits beside the five presets
  on the replay and the live round, under "Type any whole number from 0 to 100, or tap a preset" (`aria-describedby`),
  slider after them. **PN-2** `app/static/units.js` °F | °C display switch (`partials/unit_toggle.html`; opt-in
  `[data-temps]` containers, one decimal or more when two readings would collide, `localStorage`, hidden without JS and
  where a page has no temperatures) and `partials/macros.html` (`edge_status`, `edge_caption`) on replay reveals and
  summary, scorecards, `/me` and the leaderboard (label in its own cell under a two-column "Mean edge" header).
  **PN-3** `partials/opener.html`, first line of `/` and `/live`; streaks skipped. Probability bars: `--p` on each
  reveal/scorecard row + `.prob-table` CSS, legend on settled cards. CSS: pills, badges and the precomputed label
  ≥ 16 px (`max(16px, 0.9rem)`), tighter cards, headings and tables (incl. `/leaderboard`). Changelog: "Platform v2"
  entry first (PN-1, PN-2 ×2, PN-3, own test), so `/version` and the footer now say Platform v2. Docs synced past
  T08: `/about` ("Live now (Platform v2)", the live Linq line and its Dec 26 sandbox expiry, °F/°C, edge words, the
  stale "once their calls run (not yet)" AI sentence replaced), `/proof` banner, README (status, try it, scoring and
  units, Linq line and expiry, benchmark's Nebius arms, known limits), `docs/SUBMISSION.md` (Platform v2 section, live
  line, Dec 26, changelog v1–v4 + Platform v2; `PLAY <JUDGE_KEYWORD>` placeholder untouched), ARCHITECTURE, BACKLOG.
- Decisions: D-040 (PN-1 was findability; °C display-only, client-side, collision-safe; edge sign from the unrounded
  value with the replay's tolerance; leaderboard label cell; bars via `--p` so cells stay byte-identical; the switch
  only where temperatures exist; `tag_url` = the `platform-v2` tag URL Jason gave; SMS and share copy unchanged).
- Checks Jason asked for: (1) `app/data/openmeteo.py` sends `temperature_unit=fahrenheit` on both ensemble families
  and the NBM/GFS calls and refuses a non-°F member column, so New York's "0 of 82 sims" is a real raw-ensemble cold
  bias, not a unit bug (recorded Dec 17 run: members 1.0–2.1 °F below NBM in a 4–7 °F spread; e.g. Dec 17, NBM
  43.1 °F, members 40.6–44.9 °F, so T = 46 gives 0 of 82). No edit to the adapter; a regression test pins the unit.
  (2) `/proof` and `/proof.json` mask every AI answer until its question settles; new test: an open question's newer
  pick next to a settled one never shows.
- Verified: `pytest -q -m "not live"` 1763 passed (25 new in `tests/test_platform_v2.py`; older assertions that pinned
  the replaced copy or v4-as-newest now pin the new label and order in `test_replay_web`, `test_web_live`,
  `test_release_v4`, `test_replay_v2`, `test_v4_fixes`); `ruff check .` clean; `scripts/check_invariants.py` OK
  (291 files). `units.js` run in Node 24 against a stub DOM: stored °C converts on load, 35.96 °F / 36 °F escalate to
  2 decimals (2.2 vs 2.22 °C), textarea untouched, °F restores the served text exactly, htmx-swapped cards convert.
  `/`, `/live`, `/me`, `/leaderboard`, `/about`, `/changelog` rendered in-process and read through. One ad-hoc render
  script booted the app with its scheduler on (pytest turns it off): a job began a read-only Open-Meteo `meta.json`
  request that was cancelled at shutdown; no key was loaded and nothing else left the machine.
- Not done / follow-ups: nothing committed, tagged or pushed (Jason's instruction). BACKLOG: edge labels in SMS
  results/SCORE texts and the replay share text, °C by text, streaks, "Platform
  v2" in `scripts/acceptance.py` after deploy, a look on a real phone and projector.

## Platform v3 Second round of peer notes (@klready, @zhijian, @donaldjoker2025), /benchmark badges — 2026-12-20 13:45 ET
- Built (Jason's brief, run in the main checkout; templates, CSS and client-side JS only: nothing in `app/services`,
  `app/core`, `app/data`, the schema or the Linq webhook changed). **Chance box:** `.chance-input` is 8.5 rem,
  border-box, `min-width: 9ch` (the 6 rem box clipped "0–100" to "0–10" once padding and spinner arrows were taken
  out); a "Your pick" readout shares a row with the slider on `/` and `/live` and follows the slider, presets and
  typed box (`replay.js` `setReadout`; "—" until the player chooses, so nothing number-shaped is added pre-lock).
  **Lock button:** "Locking…" while the htmx request is in flight (CSS on htmx's `.htmx-request` class, button
  already disabled by `hx-disabled-elt`), `hx-request` timeout of 20 s so `htmx:timeout` can fire, an inline
  `role="alert"` line on `htmx:responseError` / `htmx:sendError` / `htmx:timeout`, and an "Open full site in new tab"
  link shown on error or whenever the page runs inside a frame. **`/benchmark`:** the unrun Nebius cells and their
  two comparison rows say "Offline backfill pending" (`.state-pending`, neutral) with links to `/live` and `/proof`;
  baseline arms keep the red badge for a real gap. Changelog: "Platform v3" entry first; `/about`, the `/proof`
  banner and README say Platform v3.
- Decisions: D-041 (the Nebius benchmark arms were not run: `build_benchmark.py --models` has no spend-limit check,
  makes 256 calls in sequence and saves nothing until the last one; the fallback styling Jason specified was used).
- Verified: `pytest -q -m "not live"`, `ruff check .` and `scripts/check_invariants.py` (results in Jason's session
  summary); 12 new tests in `tests/test_platform_v3.py`; assertions that pinned Platform v2 as newest now pin the new
  order (`test_platform_v2`, `test_release_v4`, `test_replay_v2`). `replay.js` run in Node 24 against a stub DOM:
  readout follows slider, preset and box and clears with the box; each of the three htmx error events shows the error
  and the link on the lock form only; a retry hides the error; a framed page shows the link on load and after a swap.
  htmx 2.0.4 source read to confirm `.htmx-request` lands on the form and `hx-request` sets `xhr.timeout`.
- Not done / follow-ups: nothing committed, tagged or pushed (Jason's instruction). Not seen in a real browser or a
  real embed. BACKLOG: spend cap and checkpointing for `build_benchmark.py --models`, then run the Nebius arms.

## Design pass Editorial CSS redesign and Google Fonts on every page — 2026-12-20 09:24 ET
- Built (Jason's brief, run in the main checkout; `app/static/site.css` and 18 templates only: no Python, no JS, no
  `data/changelog.yaml`). **System:** warm canvas, white cards with hairline borders and soft shadows, one palette
  (ink, slate, cobalt, emerald, rose, amber), Plus Jakarta Sans + JetBrains Mono from Google Fonts, tabular numbers.
  **Top bar and strips:** dark sticky bar with a brand mark and a pill for the current page; REPLAY, LIVE (pulsing
  dot) and "Built this week" as low tinted strips. **Play pages:** opener as a slim indigo lead bar, H1 and the
  °F | °C switch on one row, the question card in two columns on wide screens with a "Forecast brief" callout and a
  restyled picker (one number-plus-% field, pill presets, custom slider, "Your pick" badge, full-width Lock button
  with a spinner while locking). **Reveals:** verdict badge (green / slate), rounded bars with a distinct color and
  weight per row, tinted edge callout. **Other pages:** dark play-by-text card with the QR in a white tile;
  `/leaderboard` counts as three stat tiles and the board in a card; `/proof` craft as a two-column card grid with
  count pills; `/benchmark` caveat as an ivory card with an amber edge and both tables in cards; `/about` and
  `/changelog` in one reading column, the changelog as a timeline with version pills; `/status` tables in cards.
- Decisions: D-042 (what changed and why, including the departures from the brief: 16 px labels, darker emerald for
  text, sticky bar on wide screens only, the added "Forecast brief" / "Always on" / "Where:" text, the tagline
  under the H1, and the new third-party request to Google's font hosts).
- Verified: `pytest -q -m "not live"` exit 0 with no failure (this configuration prints no pass count), `ruff check .`
  "All checks passed!", `scripts/check_invariants.py` OK (292 files). No test, gate or pinned string changed. Every
  page was rendered in-process with the test fakes and screenshotted in headless Chrome at 1280 px wide and inside a
  390 px frame; a copy of `/` with a pick selected, the lock in flight and the error line showing was checked too.
- Not done / follow-ups: nothing committed, tagged or pushed (Jason's instruction). Not seen on a real phone; hover
  states and °C mode were not screenshotted. On phones the intro copy still puts the question card well down the
  first screen. No changelog entry (the brief excluded `data/changelog.yaml`). Possible later: host the two fonts
  under `/static` so no page view reaches Google. Time note: this entry uses the machine's Eastern clock; the
  Platform v3 entry above reads 13:45 ET but was committed at 08:52 EST, so its time looks like UTC.

## Replay stats Stateless Blind Replay demo counter, separate /leaderboard counts, Replay → Live CTA (84a0083) — 2026-12-20 13:34 ET
- Built (Jason's brief, run in the main checkout; no model, migration, settlement, slate, LLM, Linq or job code
  touched). New `app/services/replay_stats.py`: `read_stats`, `record_answer`, `record_answer_safely` on
  `app_kv["replay_stats"]` (`answers`, `completions`, `last_played_at`). `POST /replay/answer` counts each valid
  answer and a completion on the last item, failing open. `/leaderboard` shows live outside forecasters, excluded
  testers and reviewers, and Blind Replay demos as three separate counters; `/admin/export/evidence` and the
  `/status` page carry the counter. The replay summary card's primary button now goes to `/live`, with a
  text-PLAY line when a game number is configured.
- Decisions: D-043 (what counts, fail open, why `/status.json` is unchanged, why the changelog lines sit under
  Platform v3).
- Verified: new `tests/test_replay_stats.py` (15 cases: counting, bad posts count nothing, 0 `players` rows and no
  cookie after a full replay, reload identical, counter failure doesn't break the replay, malformed record,
  leaderboard / evidence / status output, CTA with and without a number). `pytest -q -m "not live"` exit 0 with no
  failure, `ruff check .` "All checks passed!", `scripts/check_invariants.py` OK (294 files). No existing test
  changed.
- Not done / follow-ups: not pushed or deployed in this step. Not checked in a browser in dark and light mode
  (existing classes only). `last_played_at` on `/status` is raw UTC. The docs for this change (this entry, D-043,
  ARCHITECTURE, changelog) landed in a separate docs-only commit. The dark-mode pass (c00b6ec, 59e3e2e) has no
  PROGRESS entry of its own; its changelog line was added with this one.
