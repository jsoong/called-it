# Decisions

Deviations from SPEC/REQUIREMENTS and choices with consequences. Format: `## D-### <title> (T0x)` with Context /
Decision / Consequence.

## D-001 `/version` reads the release from the changelog (T00)
**Context:** SPEC §2 says `version` is "last tag or `dev`". Railway builds don't ship `.git`, so tags can't be read at
runtime, and adding a build-time variable would need a manual Railway setting per release.
**Decision:** `version` = newest entry in `data/changelog.yaml` (by date), else `"dev"`. Milestone cards add their
changelog entry in the same merge that the autopilot tags, so the two match.
**Consequence:** between milestones `/version` shows the last released version (correct). If a milestone merges without
its changelog entry, `/version` lags; the `sha` field (what the autopilot checks) is unaffected.

## D-002 Local interpreter is Python 3.14; deploy stays on 3.12 (T00)
**Context:** SPEC §2 targets Python 3.12 (local 3.12 or 3.13). The shared autopilot interpreter is 3.14, which pulls
newer library majors (Starlette 1.x, SQLAlchemy 2.1).
**Decision:** keep `.python-version` = `3.12` for Railway and ruff `target-version = "py312"`. Write code that runs on
both: use `TemplateResponse(request, name, context)` (the only form Starlette 1.x accepts) and avoid 3.13+ syntax.
**Consequence:** requirements use lower bounds only; Railway resolves the newest versions that support 3.12. If a
library drops 3.12, pin it.

## D-003 Invariant checker scope at freeze (T00)
**Context:** `scripts/check_invariants.py` is frozen after T00 (T22 may only add checks), so its scope must be right
now. SPEC §9 lists three scans.
**Decision:** all three scans as specified (same patterns, skip list and boundaries), plus:
- banned words also in `app/static/**`, all of `app/channels/**` (web and SMS copy lives there), all of `data/**`
  (replay and benchmark text is shown to players) and `docs/SUBMISSION.md`; case-insensitive;
- phone scan also covers `app/static/**`;
- extra boundary-anchored secret shapes: GitHub tokens, AWS key ids, Slack tokens, Discord/Slack webhook URLs;
- `env-secret`: literal values (≥ 8 chars, not equal to the `.env.example` value) of secret-named `.env` keys
  (`KEY|TOKEN|SECRET|SALT|PASSWORD|WEBHOOK_URL|NOTIFY_URL`, and `DATABASE_URL` with credentials) must not appear in
  any scanned file, including `.env.example`; findings name the key, never the value;
- `core-purity` (SPEC §3, AST-based): `app/core/**` must not import I/O, DB, network or non-core app modules
  (`app.db`, `app.models`, `app.config`, `app.data`, `app.services`, `app.channels`, `app.jobs`, `app.ops`, …),
  read the clock (`datetime.now/utcnow/today`, `date.today`, `time.time`) or call `open()`;
- `no-llm` (I3): `app/core/parser.py`, `app/core/scoring.py`, `app/services/settlement.py`, `app/services/play.py`
  must not import `openai`, `anthropic`, `litellm`, `langchain` or `app.services.models_llm`.
Files come from `git ls-files --cached --others --exclude-standard` (filesystem walk as fallback); `autopilot/`,
`.claude/` and `.autopilot/` are never scanned. Output never contains a secret value or a phone number.
**Consequence:** later tasks must keep model display names out of `models_llm` imports in `play.py` (use
`Settings.nebius_model_list` or a small shared module), keep user copy free of the banned words in all of
`app/channels/**`, and keep `app/core` free of clock reads (pass `now`).

## D-004 Placeholder `/live` and `/leaderboard` pages (T00)
**Context:** the T00 card lists placeholders for `/`, `/about`, `/changelog`, `/proof`, but SPEC §6.1 puts `/live` and
`/leaderboard` in the nav on every page, and NFR-11 rules out empty states.
**Decision:** both routes render a short "what you'll see here" page until T10/T18 replace them.
**Consequence:** no dead nav links from v1 on; T10 and T18 replace the route functions in `app/channels/web.py`.

## D-005 Parser details SPEC §5.5 leaves open (T02)
**Context:** answers lock permanently (no edits), so a wrong read can't be undone. §5.5 fixes the 30-case table and
the main rules but not a few common shapes: a special phrase next to another number, dashes between numbers,
temperatures written with a space or in words, and yes/no variants.
**Decision:** `app/core/parser.py` keeps every §5.5 rule and adds:
- a special phrase still wins first, but if the rest of the message names a *different* probability
  (`"not a coin flip, 70"`) the result is `ambiguous`; `"coin flip so 50%"` stays 0.50;
- a minus sign counts only at the start of a token (`(?<![\w.])-`), so `"65-70%"` is 65 and 70% (unique % → 0.70)
  rather than 65 and −70; `"-5"` and `"it's -10"` are still rejected as `out_of_range`;
- temperature exclusion also covers `°` after a space (`"41 °F"`), `º`, and `deg`/`degrees` (`"45 degrees? 70"` →
  0.70); `[FC]\b` stays "immediately after the number" as specified;
- `yeah`/`yep`/`yup`/`nope`/`nah` (and trailing `.!?`) count as bare yes/no; empty or blank text has reason `empty`;
- ASCII digits only; `％` counts as `%`; values are converted with `Decimal` so `"99.9"` stores exactly 0.999.
Reasons are `phrase`/`percent`/`fraction` on success and `empty`/`yes_no`/`no_number`/`ambiguous`/`out_of_range`.
**Consequence:** more replies get one polite re-ask instead of a wrong permanent lock. Channels pick their re-ask
copy from `Parsed.reason`.

## D-006 Leaderboard ties and fail-closed scoring inputs (T02)
**Context:** SPEC §5.8 ranks by mean edge, ties → more settled forecasts, but doesn't say what happens when both
match, and float sums (`(0.1 + 0.2) / 2`) can split a real tie.
**Decision:** `aggregate_leaderboard` compares means rounded to 9 decimals; rows equal on mean edge *and* settled
count share a rank (1, 2, 2, 4) and are listed by lower mean Brier, then participant id. Threshold picks use the same
9-decimal tie rule. `brier()` rejects probabilities outside [0, 1] or non-finite and outcomes other than 0/1
(`ValueError`); a model with no forecast gets `None`, never a score.
**Consequence:** leaderboard order is deterministic; a bad stored value stops scoring loudly instead of producing a
number (T09 must catch and alert, not skip silently).

## D-007 NBS daytime max comes from IEM's `txn` field, not `n_x` (T03)
**Context:** SPEC §5.10/§7 and WEB-2 say the Blind Replay anchor is the NBS "daytime max `n_x`". In IEM's MOS JSON
for `model=NBS`, `n_x` is null on every row; the max/min is in `txn` (00Z row = daytime max, 12Z row = overnight
min), with its NBM spread in `xnd`. Verified on all nine Dec 14–16 00/06/12Z runs for KNYC and KMDW.
**Decision:** `x̂` = `txn` on the row whose `ftime_utc` is 00Z the day after the target date
(`app/data/iem.py:nbs_daytime_max`). Same quantity the requirement means (NBM MOS daytime max), different field name.
**Consequence:** `docs/api-notes/iem.md` records the field. The window (~7 AM–7 PM local standard time) is the MOS
convention plus the data; the NBM text card page returned 403, so T01 should confirm it if it can reach the card.

## D-008 Point-in-time NBS run = latest cycle ≤ 07:00 UTC, which is the 06Z run (T03)
**Context:** SPEC §5.10: "the latest NBS run issued ≥ 6 h before 13:00 UTC on the target date". IEM only has the
00/06/12/18Z NBS runs for Dec 13–16 (its docs say hourly, then 1/7/13/19Z after 7 days; reality differs).
**Decision:** "issued" = the run's cycle time (`runtime_utc`), the only time IEM provides. Pick the latest run with
cycle ≤ 07:00 UTC on the target date → 06Z for all six city-days; fail closed if that run is more than 12 h older
than the cutoff (a stale run is not what a player saw that morning). Later runs (12Z) are kept in the fixtures to
prove they are never used.
**Consequence:** the 06Z text goes out about an hour after its cycle time, still before 7 AM local and the daytime
max window. Labels read "run 06Z" (SPEC §5.2 style).

## D-009 Blind Replay v1 item selection and JSON shape (T03)
**Context:** the card says "keep 3 items valid in [0.15, 0.85], cover low/mid/high bands, include both cities" but
not which 3 when more qualify; picking by outcome would bias the replay. SPEC §5.10 lists the item fields.
**Decision:** outcome-blind rule: list the 6 city-days by date, then KNYC (D1, slot 0) before KMDW (D2, slot 1);
keep the first 3-item combination (itertools order) that covers low, mid and high and both stations → KNYC Dec 14
(low), KMDW Dec 14 (mid), KMDW Dec 15 (high). Three distinct dates are impossible with both cities and all bands
(each date's two slots get two different bands), so dates may repeat. Items keep every §5.10 field plus audit fields
(`station_name`, `continuity`, `band`, `observed_high_time`, `nbm_run_utc`, `nbs_xnd_f`, `cli_product_utc`);
`sources` is an object `{nbm_mos, cli_json, cli_text}`; ids are opaque (`v1-1`…) so they reveal no date. The
document lists `visible_before_answer` (the only fields a page may show before the answer). The build also requires
the raw CLI bulletin's `MAXIMUM` to equal the JSON `high`.
**Consequence:** T04 renders pre-answer HTML from `visible_before_answer` only. `--check` fails if the JSON is not
exactly what the fixtures build, so hand-picked or edited items can't slip in.

## D-010 Blind Replay web flow: stateless history, whole-percent input, fail-closed deck (T04)
**Context:** SPEC §5.10 wants a stateless replay ("fresh state on reload; served from the static JSON") with a reveal
after each answer and a summary after 3, and §6.1 has `POST /replay/answer` return "reveal + next item / summary".
The summary needs the earlier answers, the card says nothing about bad input, and htmx comes from a CDN that a
projector network might block.
**Decision:**
- The page carries the player's own answers so far in a hidden field (`v1-1:30,v1-2:60`: opaque ids and whole
  percents, nothing secret). The server re-scores everything from the deck on each answer. A history that isn't the
  deck's first items in order, or an item id out of step, restarts at question 1 with a short note.
- The web input is a whole percent 0–100 (slider, number box, 10/30/50/70/90 quick picks that only set the value,
  then Lock). It is not run through the SMS parser: the form can only send a number. Empty or invalid input re-shows
  the same question with a hint and locks nothing; responses stay 200 so htmx swaps them in.
- One response holds the reveal and, below it, the next question (or the summary), so a stranger needs 4 page
  loads from landing to summary and no extra "Next" click.
- Plain form posts (no `HX-Request` header) get the full page, so the replay works without JavaScript;
  `GET /replay/answer` redirects to `/`.
- `create_app` loads the deck once; if it is missing or fails validation (including a `visible_before_answer` that
  names a hidden field), `/` shows "Blind Replay is paused" with no numbers and the rest of the site keeps serving,
  instead of refusing to boot.
- Pre-answer cards render a `ReplayPrompt`, a dataclass that has no date, baseline, observed-high or outcome field,
  built only from the document's `visible_before_answer` list.
**Consequence:** a reload always restarts (the history lives only in the page). The history is client-held, but it
only affects that browser's own summary; nothing is stored server-side in v1. T19's v2 deck reuses the same flow and
adds its raw-sims and AI lines to the reveal.

## D-011 NBM run label comes from `meta.json`, only when it is safe to trust (T01)
**Context:** SPEC §5.2 expects the NBM run time from Open-Meteo's `static/meta.json` and asked T01 what happens when it
lags the forecast. Verified: `https://api.open-meteo.com/data/ncep_nbm_conus/static/meta.json` has
`last_run_initialisation_time` (12Z on Dec 17) and `last_run_availability_time` (13:19Z, +1:19), updates hourly. The
forecast response itself carries no run time. Open-Meteo's servers are eventually consistent: it asks clients to wait
10 min after `last_run_availability_time`. The `gfs_seamless` fallback has no meta.json (404).
**Decision:** T06 reads meta.json before and after each NBM fetch and stores `nbm_run_utc = last_run_initialisation_time`
only if (a) both reads agree and (b) the fetch started ≥ 10 min after `last_run_availability_time`. Otherwise, and
always for `gfs_seamless`, it stores `nbm_run_utc = NULL` and shows `latest (fetched HH:MMZ)`. `refresh_forecasts`
fetches when meta.json shows a new, settled run; if meta.json fails or hasn't advanced for 3 h, it fetches on time
instead (at most hourly), so the 3 h NBM freshness rule never depends on meta.json.
**Consequence:** a label is never one run ahead of the data, at the price of an occasional "latest (fetched …)"
label for ≤ 20 min after a new run. No pause is ever caused by meta.json (SPEC §5.2, §8.4).

## D-012 Routine vs special METAR on NWS: the `SLP` group, not a `METAR` prefix (T01)
**Context:** SPEC §5.7 says routine reports are those whose raw text "starts with `METAR`, not `SPECI`". NWS
`properties.rawMessage` starts with the station id (`KNYC 171251Z AUTO …`) for both kinds, so that test can't work
there. AWC's text does start with `METAR`/`SPECI`, and AWC adds an explicit `metarType`.
**Decision:** a report is routine when its text starts with `METAR`, or (no prefix, i.e. NWS) when it carries the
sea-level-pressure remark `SLPddd` or `SLPNO`, which US routine METARs always include and specials don't. Text that
starts with `SPECI` or has no `SLP` group is a special; empty text is no report. Verified: all 39 reports present in
both feeds got the same type as AWC's `metarType` (`tests/test_fixtures.py`). Corrections (`METAR KMDW 171353Z COR …`)
stay routine.
**Consequence:** T06's `Metar.is_routine` implements this rule (`scripts/spike_weather.py:report_kind` is the
reference); the SPEC behavior (routine reports only) is unchanged.

## D-013 Ensembles: one call per family, Open-Meteo's hourly series (T01)
**Context:** SPEC §5.2 says members are "often 3-hourly": take the daily max over available steps and interpolate
linearly for H1. Verified: `models=ecmwf_ifs025` (51 members) and `models=gfs025` (31) are 3-hourly natively but the
API returns hourly values by default (its own smooth interpolation, which can peak between native steps);
`temporal_resolution=native` gives the 3-hourly steps at the same cost. A two-model call suffixes every column with the
domain (`_ecmwf_ifs025_ensemble`, `_ncep_gefs025`), a one-model call doesn't. The H1 targets (14Z, 20Z, 02Z) never
fall on a native step.
**Decision:** fetch each family in its own call (`hourly=temperature_2m`, °F, station time zone, `forecast_days=3`,
default hourly series): cost 5.1 + 3.1, same as one combined call; cache per family per cycle (from that family's
meta.json); one late or broken family can't take the other down. Daily member max = max over the 24 local hours of the
target date; H1 member value = the value at the target hour (T06's linear `members_at` is exact there).
**Consequence:** member daily maxima are 0–0.5 °F higher than with native steps only (mean +0.07 °F on Dec 17,
+0.32 °F on Dec 18 at KNYC). `P_ref` barely moves (members are demeaned and recentered on NBM, SPEC §5.3); the raw
"k of 82 sims" count is a little closer to a true daily max. Fixtures keep both forms.

## D-014 H1 observations: read AWC and NWS, prefer AWC (T01)
**Context:** SPEC §5.7 settles H1 from NWS observations and tries AWC only when NWS has nothing. In 26 h of data NWS
left `rawMessage` empty for several routine reports (KNYC 11:51Z, many KMDW hours) and **blanked text it had shown
10 minutes earlier** (KNYC 13:51Z, KMDW 13:33Z and 13:53Z; the latter re-sent as a `COR`). NWS can briefly report
`temperature.value = null` while the raw T-group exists. AWC had every routine report with stable text, an explicit
`metarType` and ~3 min latency.
**Decision:** for the H1 observation (prompt line and settlement), each poll reads both AWC
(`/api/data/metar?ids=KNYC&format=json&hours=3`) and NWS (`/stations/KNYC/observations?start&end`). Reports are keyed
by station + observation time (AWC `obsTime`, NWS `timestamp`). For each report the AWC text wins when present
(latest correction); NWS fills gaps. Then SPEC's rules apply unchanged: routine (D-012) with a T-group, window
`[target − 30 min, target + 5 min]`, closest to target, wait until `target + 90 min` before voiding. Temperatures always
come from the T-group, never from NWS `temperature.value`. Settlement `source` = `awc_metar` or `nws_metar`.
**Consequence:** fewer waits and voids from NWS text gaps. Both feeds are official ASOS METARs, so I7 (official
readings only) holds. T06 needs an AWC adapter on the main path, not only as a fallback.

## D-015 NBS `txn` max covers 12Z → 06Z (correction to the D-007 note) (T01)
**Context:** D-007 and T03's notes said the NBS daytime max covers "~7 AM–7 PM LST" (older MOS convention) and asked
T01 to confirm. The NBM text-bulletin card (v4.2) and NBM weather-elements table, as quoted by a web search (vlab.noaa.gov
still answers 403 to direct fetches), define `TXN` as an 18-hour max/min with MaxT valid 12Z → 06Z the next day,
reported at 00Z.
**Decision:** keep `x̂ = txn` on the 00Z row (D-007 unchanged); correct the window in `docs/api-notes/iem.md` and in
the hand-check doc text generated by `scripts/build_replay_v1.py` (the JSON is byte-for-byte the same).
**Consequence:** none for the v1 deck. The docs no longer promise a 7 AM–7 PM window; the official climate-day high
still runs midnight → midnight LST, so the NBS max can miss a high set in the small hours (KNYC Dec 15, 3:03 AM).

## D-016 Ensemble reference details SPEC §5.3 leaves open (T02B)
**Context:** SPEC §5.3 fixes the member math (per-model demeaning, pooled `σ_a` with ddof = 0, recentering with
`max(σ_a, σ_floor) / σ_a`, member count, raw count, gap) but not four details: what a snapshot records when members
exist but `σ_a < 1e-9` sends `P_ref` to the Normal form; how float noise is handled for a member exactly on `T − c`;
where the "≥ 90% of members" usability rule lives; and what the gap is with one family.
**Decision:** in `app/core/reference.py`:
- `σ_a < 1e-9` (every member of each family identical): `P_ref` = the Normal form (`method="normal"`), but `k_raw`,
  `m_raw`, `P_raw` (the untouched members are still real simulations), `σ_a` as computed, the gap, `ens_families`
  and `members_used` are all recorded. A snapshot with members and `method="normal"` therefore means flat members.
- Ties: a member counts when `x ≥ T − c − 1e-9` (`TIE_TOLERANCE_F`), for recentered and raw members alike. Family
  means carry ~1e-14 °F of float noise and the floor factor multiplies it (×31 in a test case), so a member that is
  mathematically on `T − c` can compute just below it (41.499999999999886 for 41.5) and would drop out of a "≥".
  Members come in 0.1 °F steps, so no real non-tie gets within 1e-9 °F. The 1e-9 `σ_a` cutoff sits on the same
  scale: any real spread is ≥ ~0.01 °F, the noise of an all-equal family ~1e-14 °F.
- Core does the math on whatever members it gets (any count per family) and rejects bad values when
  `EnsembleMembers` is built: non-finite → `ValueError`, missing (`None`) → `TypeError`. Which families are usable
  (fetch ≤ 6 h, ≥ 90% of members, cycle ≤ 24 h, SPEC §5.2) is decided by T06's `usable_inputs`; a family that passes
  with 46 of 51 members gives `M = 77`, and the raw line says "of 77 sims".
- `inter_model_gap_f = mean(ECMWF) − mean(GEFS)` (positive = ECMWF warmer); `None` unless both families are present.
- Member `P_ref` is an unclipped `k / M`, so far thresholds give exactly 0.0 or 1.0; the [0.15, 0.85] rule (§5.4)
  keeps those out of questions.
**Consequence:** T07 stores the `Reference` fields as returned; the reveal's raw line always comes from counted,
stored members. Flat members are probably bad data: T07 should log and alert on `members_used > 0` with
`method="normal"` (BACKLOG). The tie rule and the `σ_a` cutoff assume members in ~0.1 °F steps, which Open-Meteo
returns (`docs/api-notes/openmeteo.md`).

## D-017 Schema details SPEC §4 leaves open (T05)
**Context:** SPEC §4 lists tables and key columns ("names are suggestions; keep the meaning") but leaves a few names,
types and constraints open, and T05 has to fix them before any live data exists.
**Decision:** in `app/models.py`:
- `forecast_snapshots.nbm_argmax_local` is stored as `nbm_argmax_utc`, the UTC instant of the NBM daily max (all
  storage is UTC); display converts with the station zone. `raw payload ids` is one JSON column `raw_payload_ids`
  (source → `raw_payloads.id`). An extra `method` column (`members`/`normal`) mirrors `core.reference.Reference`, so a
  stored snapshot says which formula produced `p_ref` (D-016).
- Extra columns: `model_snapshots.error` (why `p` is "no forecast": invalid JSON, timeout, spend cap) and
  `app_kv.updated_at`. `schema_version` (`version`, `name`, `applied_at`) lives in `app/db.py` with its own metadata,
  not in the ORM, so migration bookkeeping works for any metadata (tests use small ones).
- Constraints: `forecast_snapshots(question_id, version)` is unique (SPEC says index); `forecasts.snapshot_id` is NOT
  NULL (a lock without its snapshot can't be revealed or scored, I6/I12); foreign keys are declared (Postgres
  enforces them, SQLite doesn't by default). `players.phone_hash` is indexed, not unique (T12 decides).
- `UTCDateTime` raises `ValueError` on naive datetimes instead of guessing a zone; SQLite stores the UTC wall time.
  JSON columns store Python `None` as SQL NULL.
**Consequence:** T06/T07/T08 write these names. Any later column change needs an idempotent step in
`app/db.py` `MIGRATIONS` (`add_column_if_missing`, `create_index_if_missing`); the startup drift check refuses to boot
otherwise.

## D-018 Startup, lease and job details (T05)
**Context:** SPEC §2/§8 fix `init_db()` + drift check at startup, the lease SQL, TTL 90 s and heartbeat 30 s, but not
what happens when the database is down at boot, how tests keep the scheduler off, how close to expiry a leader may
still start jobs, or what job errors may reveal.
**Decision:**
- The lifespan calls `init_db()` before serving, so an unreachable database also refuses to boot (Railway keeps the
  old container). T00's "`/healthz` 503 when the DB is unreachable" test now loses the database after startup; a new
  test covers the refusal. On Postgres, `init_db()` holds an advisory lock so overlapping deploys can't race
  `create_all()`.
- `SCHEDULER_ENABLED` (default on). `tests/conftest.py` sets it to `false` for every test (autouse) so no test starts
  background jobs unless it passes `scheduler_enabled=True` itself.
- A process claims the lease directly at startup, then every 30 s (`lease_heartbeat`, not leader-only). It starts
  leader-only jobs only while its lease has ≥ 10 s left (`LEADER_MARGIN`), so a holder whose renewals fail stops
  before a successor can take over. Lease times come from the app clock (Railway hosts are NTP-synced; tests inject
  it). Shutdown releases the lease so the next deploy takes over at its next heartbeat instead of after 90 s.
- Every run, the heartbeat included, gets a `job_runs` row (`ok` NULL while running); `consecutive_failures` counts
  back to the last success of that job. Error text is `Type: message` with every secret setting value replaced by
  `***`, cut to 500 characters; logs get the same text plus traceback frames, never the raw exception. Public
  `/status` shows outcomes and times only; error text is admin-only (`GET /admin/jobs`).
- Admin auth fails closed: with `ADMIN_TOKEN` unset every `/admin/*` call is 401. Constant-time compare.
- `raw_store` refuses requests whose URL or params carry credential-looking names (`key`, `token`, `secret`, …): keys
  travel in headers and must never land in `raw_payloads`. The phone hash refuses an empty `PHONE_HASH_SALT` and
  normalizes to E.164 first (10-digit numbers get `+1`).
- In-memory SQLite (`sqlite://`) gets a single shared connection so every thread sees the same database.
**Consequence:** the heartbeat writes ~2 `job_runs` rows a minute per process (~23k rows by Dec 25): small, but
pruning is in BACKLOG. Jobs in later cards register in `app/jobs/tasks.py` and must be idempotent (a lease handover
can repeat a run).

## D-019 When weather data is fetched, what counts as a successful fetch, and coverage rules (T06)
**Context:** SPEC §5.2 fixes the usability rules (NBM fetched ≤ 3 h ago and covering the target; each ensemble
family fetched ≤ 6 h ago, ≥ 90 % of members, cycle ≤ 24 h old when known) and asks for caching "per run/cycle", and
D-011 fixes the NBM run label. It leaves open when to fetch so those rules only trip on real outages, what a
"successful fetch" is, when the `gfs_seamless` fallback replaces NBM, and how partial days are handled.
**Decision:** in `app/data/inputs.py` (`refresh_inputs`, `usable_inputs`):
- **NBM** is fetched when meta.json shows a new, settled run (≥ 10 min after availability) that our stored data
  isn't labeled with. When meta.json fails, isn't settled, or is *stalled* (its run is ≥ 3 h old; NBM runs hourly and
  appears ~1.3 h after init), it is fetched on time, at most hourly, and stored unlabeled. A labeled run also needs
  meta.json read before and after the fetch to agree (D-011).
- **Ensemble families** are fetched for a new settled cycle, whenever their data is ≥ 3 h old (so the 6 h rule only
  trips when the source is really failing), and hourly while their meta.json fails. The cycle is recorded only if
  meta.json was settled when the fetch started; otherwise it is stored as unknown (`None`), never guessed.
- **Successful fetch** = 2xx and the payload parses; for NBM it must also cover local today and tomorrow, for a
  family it must have ≥ 90 % of the member columns (46 of 51, 28 of 31). Anything else is stored in `raw_payloads`
  (DATA-5) but does **not** replace the last good data, which stays usable until its own age limit.
- **Fallback:** `gfs_seamless` is fetched only when NBM fails and our NBM data is ≥ 2 h old or missing; it is never
  labeled with a run, `NbmInput.model`/`is_fallback` say so (T07 must not call it "NBM" in copy), and NBM is retried
  on every refresh.
- **Coverage is strict:** a daily NBM value needs every local hour of the target day; a member's daily max needs a
  value at every grid step of the day and a grid that spans the whole local day (a GMT-stamped payload ends at 6 PM
  New York time on its last day); a member with any gap is missing, and the family's ≥ 90 % count is over complete
  members. H1 uses the exact hour (NBM) and linear interpolation between bracketing steps ≤ 6 h apart (members).
  The NBM `argmax_hour` takes the earliest hour on ties (the cold-front guard then errs toward "tomorrow").
- **Point in time:** data fetched after the check time `now` is never used; the freshness limits are inclusive
  (exactly 3 h / 6 h / 24 h is still usable).
- meta.json problems are *warnings* in the refresh report, never errors and never a reason to pause (SPEC §8.4).
**Consequence:** ~180 weighted Open-Meteo calls per day for two stations (NBM hourly, families every ≤ 3 h), under
2 % of the free allowance. A one-off broken payload can't erase good data; a family that is really down drops out
after 6 h and the snapshot is labeled with the remaining family. T07 decides what to do with `UsableInputs.usable`
and must show `gfs_seamless` honestly (BACKLOG).

## D-020 Adapter shapes and plumbing (T06)
**Context:** the T06 card sketches the typed results (`NbmForecast`, `Ensemble`, `CliRow`, `NbsRun`, `Metar` with
`temp_f_tenths`, ACIS `maxt`) and asks for freshness tracking, a weighted call counter and `usable_inputs(station,
target)`; SPEC §2/§7 fix httpx with timeouts and "2 retries with backoff on 5xx/timeouts".
**Decision:**
- `Metar` stores the T-group as `temp_c_tenths` (exact integer) and exposes `temp_f` computed exactly to the
  hundredth (`(t × 18 + 3200) / 100`) instead of a `temp_f_tenths` field: °F from tenths of °C has hundredths
  (2.2 °C = 35.96 °F), and rounding to tenths (36.0) would flip `temp_f ≥ 36`. `Metar` also keeps `source`
  (`awc_metar`/`nws_metar`) and AWC's `received_at`, used to keep the latest correction (`COR`).
- `Ensemble.members` maps a family label (`ECMWF`/`GEFS`) to its member series (control first) and `cycle_utc` maps
  each family to its cycle, so one type serves one-family calls (D-013) and multi-model payloads.
- `usable_inputs(session, station, target, now)` takes the session and the clock explicitly (no clock reads in
  logic); `target` is a local `date` (daily) or an aware `datetime` (H1). It returns `UsableInputs` with the
  `forecast_snapshots` fields T07 needs (`ens_families`, `ens_cycles`, `ens_fetched_at` = oldest used fetch,
  `members_used`, `raw_payload_ids`, `ensemble_members()`) plus `reasons` for logs.
- Freshness records live in `app_kv` as `weather_state:<source>:<station>` (`FetchState`: fetched_at, raw payload id,
  model, run/cycle, member columns) for every adapter; the counter is `openmeteo_calls:<UTC date>` with calls and
  weight per kind, weight from `X-RateLimit-Cost` (else Open-Meteo's formula; meta.json counts as a call with
  weight 0, it carries no cost header).
- `fetch()` retries (1 s, 3 s) on 5xx, timeouts **and dropped connections** (`NetworkError`,
  `RemoteProtocolError`), never on 4xx (incl. 429); a 5xx after the retries comes back as a result so it is stored.
  `fetch_and_store` stores every response (any status) before parsing; a network failure stores nothing.
- One shared `httpx.AsyncClient` per process: `JobContext.http_client()` creates it on first use inside the event
  loop that runs async jobs; the lifespan closes it at shutdown.
- NWS observation windows are hours long, so the first page is enough (`pagination.next` is ignored).
- Live smoke tests send a generic User-Agent (NWS accepts any non-empty one), so no contact details leave a test run.
**Consequence:** T09 settles from `CliRow.is_final_for` and `fetch_cli_rows` (15-min cache); T15 settles H1 from
`merge_reports` + `closest_routine` on `temp_f` (with the `target + 90 min` void rule it still has to add); T07 writes
snapshots from `UsableInputs`.

## D-021 Live slate details SPEC §5.1–§5.4 leaves open (T07)
**Context:** SPEC §5.1 fixes the rolling D1/D2 rule (today before local noon unless the NBM max for today is before
noon, lock at local noon, close the "today" question at once if the guard trips), §5.2 the freshness rules and §5.4
the threshold pick. It leaves open what the guard reads, what "close immediately" does to the lock rule (which only
looks at `lock_ts ≤ lock_deadline`), when a new snapshot version is due, how the gfs_seamless fallback is recorded,
what "paused" means while a question is already open, and how jobs report a pause.
**Decision:** in `app/services/slate.py` and `app/jobs/tasks.py`:
- **Guard.** At opening it reads today's usable NBM maximum (`argmax_hour`, earliest hour on ties, D-019). For an open
  question whose target is local today (before noon) every slate pass re-checks it against the freshest NBM maximum:
  the usable NBM now, else the latest snapshot's `nbm_argmax_utc`. It is NBM-only, so it also trips while the
  ensembles are stale and no new snapshot can be written. Questions targeting tomorrow are not checked until their
  day starts. Before noon with no usable NBM maximum for today nothing opens (the guard can't be checked).
- **Early close moves the deadline.** When the guard closes a question it also sets `lock_deadline = now`: the lock
  rule ignores the `closed` status (queued SMS answers, §5.6), so keeping noon would let anyone lock with the morning
  observations in hand. Answers that reached the app before that moment still lock.
- **One question per code and day**, in any status: a day closed early is never reopened; if the rule points at a
  day that already ran, the question targets tomorrow instead. A question closes when `now ≥ lock_deadline` (so the
  next one can open at exactly noon); a lock at exactly the deadline is still accepted.
- **Snapshot versions** are written only when the inputs change. `input_hash` = sha256 of question id, `T`, kind,
  station, target, NBM model/run/value/argmax and each usable family's cycle and member values (0.01 °F); fetch times
  are not in it, so re-fetching identical data adds no version. `created_at` = the job's `now` (point in time).
- **Paused** means a code has no open question. An open question keeps its last snapshot while inputs are unusable and
  stays playable: its numbers are real stored data labeled with their run (§5.2 "Questions already open keep their
  last snapshot").
- **`forecast_snapshots.nbm_model`** (new column, migration 2): `ncep_nbm_conus`, `gfs_seamless` (named "GFS" in
  copy, never "NBM", D-019) or `threshold` (S0 fallback, D-023). NULL on older rows means NBM.
- **Jobs.** `refresh_forecasts` (20 min; first run 30 s after start via the new `JobSpec.start_after`, so a fresh
  deploy doesn't wait 20 min): `refresh_inputs` → new snapshots for open questions + a roll, in one transaction →
  the `refresh_models` hook with every question that got a snapshot (including v1 of new questions; a no-op until
  T08). It fails *after* all that when a weather source failed. `roll_slate` (5 min, database only) fails while any
  code is paused, naming the reasons, so `/admin/jobs` explains a pause and T16 alerts after two runs (§5.4 "log +
  alert"). A process-wide lock (`slate_transaction`) serializes slate writes (both jobs and the S0 admin call), so a
  code can't open twice; only the lease holder runs jobs.
- Station short names for the facts line (`Central Park`, `Midway`, `Miami Intl`, `LAX`) live in `app/stations.py`.
  A snapshot with members but no spread (`method="normal"`, `members_used > 0`) logs a warning (alert: T16).
**Consequence:** `roll_slate` shows as failing on `/status` whenever the live round is paused, which is the point.
T10's paused notice uses `next_step(...).paused` (no open question at all). T15 adds H1 to the roll and puts the
observation into the snapshot and its hash (`question_target` and `expected_settlement_utc` already handle H1).

## D-022 Lock, reveal and blind-gate details SPEC §5.6 leaves open (T07)
**Context:** §5.6 fixes `lock_ts`, the deadline rule, snapshot binding at `lock_ts`, the reveal lines and the single
blind gate, but not the order of the refusal checks, what happens to a bad `prompt_snapshot_id`, which model snapshot
counts when the latest one is "no forecast", whose forecasts make "the crowd" at lock, or what a settled question
shows to someone who never locked it.
**Decision:** in `app/services/play.py`:
- `lock()` checks, in order: `p` must be a probability in [0, 1] (`ValueError`; channels parse first); an existing
  forecast → `already_locked` with the stored `p` (first answer stands); shadow question → `unavailable`;
  settled/void → `closed`; `lock_ts > lock_deadline` → `closed`; no snapshot with `created_at ≤ lock_ts` →
  `unavailable`. A concurrent duplicate hits the unique pair inside a savepoint and reports the winner.
- `prompt_snapshot_id` is kept only when it belongs to the question and existed at `lock_ts`; otherwise it is stored
  as NULL (logged) and the lock still succeeds (no drift note then). `prompt()` stores `active_question_id` and
  `prompt_snapshot_id` on SMS players; web pages carry the id in the form.
- **AI picks:** at lock, the ids of each model's latest snapshot with `model_ts ≤ lock_ts` go into
  `forecasts.model_snapshot_ids`; reveals read those rows only, so a model snapshot written later never changes a
  reveal. When that latest snapshot has `p = NULL` the model shows "no forecast" (no fallback to an older pick made on
  other inputs); a configured model without a snapshot shows "no forecast"; stored picks of models no longer
  configured are listed after the configured ones; a stored `p` outside [0, 1] counts as no forecast.
- **Crowd at lock** = mean `p` of *other* non-tester player forecasts locked at or before `lock_ts` (the crowd you were
  up against), stored in `crowd_p_at_lock`/`crowd_n_at_lock`; the line shows only at n ≥ 3 and is provisional below
  10. A settled question seen by someone who didn't lock it shows the crowd as of its lock deadline.
- **Drift note:** shown when |lock-time NBM − prompt-time NBM| ≥ 1 °F, with a 1e-9 tolerance
  (`32.3 − 31.3 = 0.9999999999999964`).
- **The gate (`visible_numbers`)**: the player holds a forecast → numbers aligned to their lock; the question is
  settled (non-shadow) → numbers as of `lock_deadline` (latest snapshot ≤ deadline, model snapshots ≤ deadline, crowd
  then); anything else (open, closed, void) → `None`. Shadow questions open only for a forecast holder. `reveal()`
  takes its numbers from the gate too.
- Dataclasses carry raw values (floats, UTC datetimes); channels format them (`formatting.percent`,
  `nbm_run_label`). `Prompt` has no field for a hidden number.
- `next_step`: the first open question the player hasn't locked (H1, D1, D2, then deadline); no open question at all →
  paused; otherwise round complete with `results_eta_utc` = the earliest expected result (01:15 local the day after a
  daily target, §5.7) among the player's unsettled locks.
**Consequence:** T09's leaderboard "Crowd" row (all forecasts on a settled question) and the reveal's crowd (others
at lock time) are different numbers by design. T10/T12 render `LockResult.status` (`locked`, `already_locked`,
`closed` with the next question, `unavailable`).

## D-023 S0 seeding, admin and clock plumbing (T07)
**Context:** SPEC §5.1/§6.3 define `POST /admin/seed-shadow` (idempotent, always with a snapshot) and
`GET /admin/shadow`; T07 builds them without `tester_p` (T09). Open: which inputs count as "available", the S0
band/deadline, and how tests freeze time for routes.
**Decision:**
- Seeding reads stored inputs only (no network call inside an admin request). Threshold = the NBM daily max for the
  date rounded half up when stored NBM data is usable (fetched ≤ 3 h ago, covers the day), else 40 °F. The snapshot
  uses every usable family's members; NBM without a usable family → the Normal form on the NBM value; no NBM → the
  Normal form anchored at `T` (`nbm_model="threshold"`, `ens_families="NONE"`, `members_used=0`). S0 has
  `band="shadow"`, `opens_at` = seed time, `lock_deadline` = local noon on the date, status `closed`. Idempotent per
  (station, date); a re-seed also repairs a missing snapshot. Unknown station → 400; bad date → 422. `tester_p` is
  ignored until T09 adds it.
- `GET /admin/shadow` lists each S0 with its latest snapshot (including the baseline: admin is not a player surface),
  settlement and forecasts with scores (empty until T09), newest date first; player ids only.
- `create_app(clock=...)` sets `app.state.clock`, used by admin routes and the scheduler's `JobContext`, so tests
  freeze time without patching `datetime`.
**Consequence:** the autopilot's post-deploy `seed-shadow?…&tester_p=0.6` call works now and gains the tester
forecast when T09 ships. Seeding a date whose NBM data is stale gives the labeled fallback, never invented NBM data.

## D-024 Settlement details SPEC §5.7 leaves open (T09)
**Context:** SPEC §5.7/DATA-3/DATA-6 fix the final-CLI rule, "missing high → wait", `y = 1[high ≥ T]`, polling every
15 min from 01:00 local, and "ACIS as a labeled fallback 6 h after the expected time, and alert (OPS-3)". They leave
open which questions are due, how the 15-min CLI cache meets a 15-min poll, what an ACIS settlement stores, and how
"alert" reaches OPS-3, whose only trigger is "a job fails twice in a row" (T16).
**Decision:** in `app/services/settlement.py` and the `settle_daily` job:
- **Due** = daily-high questions (live and S0) with status `open` or `closed`, no settlement row, and
  `now ≥ 01:00 local` on the day after the target. An `open` question past its deadline (a missed roll) settles too;
  `void`/`settled` never do. No question due → no request at all.
- **One CLI fetch per station and year per run**, read with a **14-min** cache age: with a 15-min cache every other run
  would hit the previous copy at the boundary and halve the polling rate. Still one request per station per 15 min.
- **Reading:** the row for the station and target date, `is_final_for(date, tz)` (product ≥ the local midnight that
  ends the day, exactly midnight included), an integer `high`. Anything else waits and says why.
- **ACIS** is tried only at/after 01:15 local + 6 h (12:15Z New York, 13:15Z Chicago in December) and only when IEM has
  no final value; a final CLI always wins. The settlement stores `source="acis"`, the ACIS raw payload id, and
  `product_id`/`product_ts_utc` = NULL (ACIS has neither). Scorecards label it "NOAA ACIS fallback".
- **Alerting through the job:** `settle_daily` fails (after doing all its work) when a source failed, when a question is
  past its fallback time and still unsettled (ACIS missing too), or **for one hour after an ACIS settlement**. With
  15-min runs that is 4 failures in a row, so T16's "2 consecutive failures" rule alerts once per episode, and the job
  turns green by itself afterwards. Waiting before the fallback time is normal and never fails the job.
- **Scoring** writes one `scores` row per forecast (players and, on shadow questions, testers) from the snapshot bound
  at lock (`forecast.snapshot_id`) and the model snapshots bound at lock (`forecasts.model_snapshot_ids`); a model
  whose bound snapshot had `p = NULL` gets `None` in `brier_models`. A missing snapshot or an invalid stored number →
  that forecast stays unscored (logged), the rest still score (fail closed). `brier_models` is `{}` when no model was
  bound. Unique settlement/score rows inside savepoints make every step idempotent across runs and processes.
- Settlement writes run in `slate.slate_transaction` (the slate's process lock), so a roll and a settlement can't
  interleave on one question.
**Consequence:** `/status` shows `settle_daily` red while the official source is late or for an hour after a fallback,
which is the signal Jason needs. T15 adds `settle_h1` with the void path (`settlements.outcome = NULL`); the scoring
helpers already skip void settlements.

## D-025 Settlement texts: queue, quiet hours, statuses and the pre-T12 notifier (T09)
**Context:** SPEC §5.7/§6.2/§8.1 want settlement texts once per player per question with `settle-{question}-{player}`,
held in quiet hours (`message_log.status=held`) and released at 07:30 ET by `flush_held_messages`, through a notifier
interface that is a no-op until T12. Open: how a held text is rebuilt later, which statuses exist, who is a recipient,
and what "no-op" records.
**Decision:** in `app/services/notify.py` and `app/core/quiet_hours.py`:
- **Rows first, then sends.** When a question settles, each recipient gets a `message_log` row (`kind=settlement`,
  unique `idempotency_key`) in the settlement transaction: `held` inside quiet hours, else `pending`. `dispatch_due`
  sends `pending` and `held` rows only outside quiet hours (right after settling, and every 5 min from
  `flush_held_messages`), and records `sent` (`sent_at`, `linq_message_id`, latency), `failed` (error) or `skipped`
  (the player stopped or has no chat by then). `pending` and `skipped` extend SPEC's `sent/held/failed`. A crash
  between send and record leaves the row due; the retry reuses the key, which Linq dedupes (T12 puts it in the body).
- **`message_log.question_id`** (new nullable column, migration 3): the question a text is about, so the scorecard is
  rebuilt from storage when sent (no bodies are stored; `question_code` alone is ambiguous across days).
- **Recipients:** players with `channel='sms'`, a Linq chat id and `status='active'` who hold a forecast on the
  question — testers included (S0's texts go to testers only, since only they have S0 forecasts). Web players never
  get rows (I10).
- **Quiet hours** `[start, end)` in America/New_York, wrapping midnight: 07:30 exactly is outside. A malformed
  `SMS_QUIET_HOURS` falls back to `23:00-07:30` (logged) rather than to "never quiet".
- **`NullNotifier`** (until T12) sends nothing and returns `ok=False`, so due rows end `failed` with "no SMS transport
  configured yet": nothing is ever recorded as sent when it wasn't. No SMS players exist before T12 anyway; a resend
  re-queues failed rows later.
- **Resend:** without `force`, each eligible player's own key is created if missing, re-queued if `failed`/`skipped`,
  and left alone if `sent`/`held`/`pending`; `force=1` adds `settle-{q}-{p}-r{n}` rows for eligible **testers** only
  (n = 1 + the highest used). Both honor quiet hours.
- One dispatcher at a time per process (non-blocking lock; a busy call returns and the running one also picks up rows
  queued meanwhile); the leader lease keeps other processes' jobs out. `flush_held_messages` fails when a send failed.
- The notifier is `create_app(notifier=...)` → `app.state.notifier` and `JobContext.notifier` (T12 passes Linq's).
**Consequence:** T12 implements `Notifier.send_settlement` (render SETTLEMENT copy from `Scorecard`, idempotency key in
the message body, 403/429 handling) and passes it to `create_app`; nothing else changes. `/admin/shadow` lists the
text rows (key, status, times, error; never a body).

## D-026 Leaderboard rows, cohorts, scorecards and S0 testers (T09)
**Context:** SPEC §5.8 lists the player ranking and the non-human rows "per settled question, using the last snapshot
before `lock_deadline`"; SCORE-1 says model edge "compares against baseline at `model_ts`"; USR-2 wants testers out of
outside totals; §5.1 defines the S0 tester forecasts. Open: the exact snapshot/crowd rules per row, how ranks work for
testers, and how the built-in tester is identified.
**Decision:** in `app/services/leaderboard.py` and `app/services/shadow.py`:
- Only settled, non-shadow questions with an outcome count anywhere on the board; only `origin=player` forecasts make
  player rows. Players rank within their cohort (outside by default, testers separately); `player_rank` is what the
  SMS "Rank {rank} of {n_players}" uses, `None` while a player has no settled live forecast (e.g. S0 only).
- **Baseline** = the last snapshot with `created_at ≤ lock_deadline` (edge 0). **Raw sims** = that snapshot's `P_raw`
  (labeled "Raw 82 sims" only when every counted snapshot had 82 members, else "Raw sims"). **Each model** = its last
  snapshot with `model_ts ≤ lock_deadline`; edge against the snapshot current at its `model_ts` (SCORE-1); a "no
  forecast" pick is not scored (never invented, never counted as 0 or 1). **Crowd** = mean `p` of the outside players'
  forecasts on the question when n ≥ 3, edge against the deadline baseline (this differs from the reveal's crowd at
  lock time, D-022). Non-human rows rank among themselves with the same `aggregate_leaderboard` rules.
- `cohort_counts` (players and settled forecasts per cohort, settled live questions) is the number source for "every
  outside total excludes testers" and the future evidence export.
- `Scorecard` (per settled, scored forecast) carries raw values: settlement facts with a source label, the player's
  Brier/edge, the numbers bound at lock (through `play.visible_numbers`, the single gate), per-model Brier, rank in
  cohort and a first-settlement flag (earliest `settled_at`, then question id) for the one-time FEEDBACK line.
- **`autopilot-tester`** = a web player with `source_tag = nickname = "autopilot-tester"`, `is_tester=True` and **no
  `web_token`** (a fixed cookie value would let anyone browse as it). Its forecast and attach-testers forecasts are
  `origin=admin_shadow`, `locked_at = now`, `snapshot_id = prompt_snapshot_id =` the S0 snapshot current at now, model
  snapshots ≤ now, no crowd. Refused on non-shadow or void questions and for non-testers; the first forecast stands
  (a second `tester_p` is reported as `exists`). `attach-testers` covers every tester who isn't stopped, on every
  shadow question of that date (optional `station`), and scores at once when the question is settled.
**Consequence:** T10 (`/me`) and T12 (SMS) render `Scorecard`; T18 renders `Leaderboard` (Provisional badges, cohort
counters). The S0 path is proven by `settle_daily` the night after seeding: settlement, tester score, and (for SMS
testers) a held text released at 07:30 ET.

## D-027 Web live round: identity, lock time, refusals, /me, nickname and the text panel (T10)
**Context:** SPEC §6.1 fixes the routes, the `ci_player` cookie (128 random bits, HttpOnly, SameSite=Lax, Secure in
prod, 30 days), "lock_ts = HTTP request receipt time" (§5.6), a nickname of ≤ 24 characters with a profanity-light
filter and no phone/email patterns, and a play-by-text panel with an `sms:` link and `/qr.svg` for
`sms:<LINQ_PHONE_NUMBER>&body=PLAY`. It leaves open when a web player is created, how "receipt time" is taken, how web
input is parsed, what each refusal shows, what `/me` contains, and how the panel handles a bad number.
**Decision:**
- **Identity.** A web player row is created only when a browser locks its first answer or saves a nickname — never on a
  GET — so crawlers and one-off visitors add no rows. Tokens are minted server-side (`secrets.token_urlsafe(16)`); a
  cookie value we never issued (or one malformed: not `[A-Za-z0-9_-]{8,64}`) is treated as anonymous and replaced, so
  nobody can pre-set someone else's identity. A known player's cookie is re-issued on every page they load (30 days
  rolling) and `last_seen_at` is updated.
- **`lock_ts`.** A small ASGI middleware (`ReceivedAtMiddleware`) stamps every request with the app clock as it
  arrives; `POST /live/answer` locks at that stamp, not at handler time (an answer that arrives 1 s before the deadline
  locks even if the handler runs after it).
- **Parsing.** Web answers go through the same `core.parser.parse_probability` as SMS (`"65"`, `"65%"`, `"72.5%"`,
  `"0.4"` = 40 %), so identical answers on web and text lock identical `p`s (WEB-3). A bad answer re-shows the same
  question with "Enter one chance from 0 to 100 (like 65)…" and creates no player.
- **Refusals** are notes above the next step, never error pages (always HTTP 200: htmx doesn't swap 4xx bodies):
  already locked → the stored reveal again with "Your first answer stands"; past the deadline (or settled/void) →
  "That one closed at 12:00 PM EST. Here's the next:" (the SMS CLOSED copy); a shadow or unknown question id → "That
  question isn't open any more"; `unavailable` → a short note. No forecast is written in any of these cases.
- **`?ref=` (USR-3)** is cleaned to `[A-Za-z0-9_-]{1,32}`, uppercased, carried as a hidden form field, and stored as
  `source_tag` on the player created at the first lock (never changed later).
- **`/me`** shows only `origin=player` forecasts on non-shadow questions (I15): locked-but-unsettled calls with their
  reveal (the gate is open for the holder) and the results ETA; settled calls as `leaderboard.Scorecard`s; void ones
  with their reason; plus mean edge/Brier, rank in the player's cohort and the Provisional badge
  (`leaderboard.player_standing`). The crowd line on a scorecard is the crowd at the player's lock (no Brier: the
  leaderboard's Crowd row is a different number, D-026).
- **Nickname** (`core/nickname.py`): whitespace collapsed; empty clears; ≤ 24 characters; letters (any script),
  digits, spaces and `. _ - '` only; more than 6 digits or any `@` → refused as contact details; a light filter of
  slurs/obscenities, the trading words (NFR-5) and the non-human row names (Baseline, Crowd, Raw sims, model names) so
  nobody impersonates them, matched as whole words after undoing digit swaps (`b3t` → `bet`), plus a few fragments
  blocked anywhere. Saving creates the player if needed; clearing without a player creates nothing. The plain-form
  redirect goes to `/live` or `/me` only (no open redirect).
- **Times** tied to a question (lock deadline, model pick time) are shown in the station's zone with its abbreviation
  (`12:00 PM CST`); the round's results ETA in ET.
- **AI line.** With no configured models and no stored picks (before T08), the reveal says "Open-weight AI: not running
  yet" rather than omitting the line silently.
- **Text panel (WEB-4).** `LINQ_PHONE_NUMBER` is normalized with `core.privacy.normalize_e164`; unset or not a phone
  number → the panel is hidden everywhere (`/`, `/live`, `/me`) and `/qr.svg` is 404 (logged once at startup). The link
  is `sms:+1…?&body=PLAY` instead of SPEC's `sms:+1…&body=PLAY`: iOS reads `&body=`, Android reads the `?` query, and
  `?&body=` is the form both open with `PLAY` filled in (same behavior, wider reach). The QR SVG (segno, error level M)
  is built once at startup. The game number is shown on public pages on purpose (it's ours, not a player's); T22's
  page scan for phone patterns must allow exactly this number.
- Nav gains **My calls** (`/me`) after Live; `/` keeps the REPLAY banner, `/live` and `/me` carry the LIVE banner.
**Consequence:** T12 can count on web and SMS sharing `play.lock`/`reveal`/`next_step` and the parser; T18's leaderboard
shows nicknames that already passed these rules. Setting `LINQ_PHONE_NUMBER` before the bot (T12) answers would show
a number that doesn't reply yet, so it should be set when T12 deploys.

## D-028 Failure alerts and the public status page (T16)
**Context:** SPEC §8.3 and OPS-2/OPS-3 fix the trigger (a job failing twice in a row), a ≤ 10-line post to
`ALERT_WEBHOOK_URL` in the autopilot's formats, an hourly limit per job, `/admin/alerts/test`, and what `/status`
lists (§6.1). They leave open where the check runs, what the hour means across episodes, what happens without a URL
or when the post fails, which error text may leave the app, whether `/status` stays JSON, what the contact count
counts, which day the usage counters use, and what a public page may say about S0.
**Decision:**
- **Check:** the `alerts_check` job (5 min, leader only, SPEC §8.1) reads `job_runs`: a registered job whose latest
  *finished* run failed with `consecutive_failures ≥ 2` is failing. A retired job never alerts; a run in progress
  doesn't hide the streak before it. One post per failing job (no batching).
- **Hourly limit:** at most one delivered alert per job per hour, counted from the last delivered alert (so a job that
  recovers and breaks again within the hour waits for the hour; one that keeps failing gets an hourly reminder). State
  in `app_kv` (`alert_state:<job>`, plus `alerts:last_sent` / `alerts:last_test` for `/status`), so deploys keep it.
- **Delivery:** one POST per check (10 s timeout), no retries inside a check. A failed post doesn't start the hour,
  and `alerts_check` fails (`AlertDeliveryFailed`) so `/status` shows it; the next check retries in 5 min. With no
  `ALERT_WEBHOOK_URL`, nothing is posted, a warning is logged, the job stays green and the hour doesn't start;
  `/status` says alerts are "not set up yet".
- **Message:** title + 7 lines (job, consecutive failures, error, failing since, last success, `/status` link, next
  reminder time), UTC with Eastern in brackets. The error is `run_job`'s stored redacted text, flattened to one line,
  redacted again for secret setting values, anything phone-shaped → `[phone]`, ≤ 300 characters. The webhook URL is a
  secret (Discord/Slack URLs carry their token): never logged, returned or shown; delivery errors go through
  `describe_error`. Formats as the autopilot's notifier: Discord `content` (bold title), Slack `text`, otherwise
  ntfy-style (plain body, ASCII `Title`, `Priority` 4 + `Tags: warning`; the test alert is priority 3).
- **`POST /admin/alerts/test`** ignores the hourly limit and names the deployed version: 200 delivered, 409 no URL,
  502 refused (redacted error).
- **`/status` is the HTML page now; the JSON moved to `/status.json`** (same `ok`/`now`/`scheduler`/`jobs` keys plus
  the new sections). T05's four JSON checks call `/status.json` with unchanged assertions. The page answers 503 with a
  plain notice when the database can't be read. A footer link reaches it; it is not in the main nav (SPEC §6.1 list).
- **Sources** come from the freshness records (`app/data/freshness.py`) per source and station, the last valid answer
  (`p` not NULL) per configured Nebius model, and the last processed (`done`) Linq webhook. No "stale" colors on
  sources: their cadences differ by run and cycle, and a wrong red would cry wolf; jobs carry red/green.
- **Contact count** (`players.contact_counts`): SMS players only. Public = not a tester and not `capped` (a STOPped
  player still used a sandbox contact), shown as `X / PUBLIC_PLAYER_CAP`; testers/judges against the 25 reserved;
  capped players separately. T12's cap check should use `contact_counts(...).public`.
- **Usage day** = the UTC day (Open-Meteo's counter already is). Nebius spend = sum of `model_snapshots.cost_usd`
  whose `model_ts` falls on that day (unknown cost counts 0); T08's spend cap should count the same way
  (`status.nebius_usage`).
- **Linq expiry:** `LINQ_SANDBOX_EXPIRES_AT` in ISO 8601; no offset = UTC; a bare date = 23:59 UTC that day;
  unreadable → "set, but not a readable date". Compared with Dec 23 23:59 UTC (LINQ-1).
- **S0 on `/status`:** station, date, waiting/settled/void, settlement time and source, "tester forecasts scored n of m"
  — never a probability, threshold or observed high (I15: shadow numbers stay admin-only). This is what Gate B (H11)
  reads.
**Consequence:** Jason gets one alert per broken job per hour on the channel he configures and can prove the path with
`/admin/alerts/test`. A database outage can't alert (the lease and `job_runs` need the database); `/healthz` turns 503
instead (BACKLOG). T08 and T12 should reuse the spend and contact rules above so `/status` and the caps agree.

## D-029 Preliminary benchmark: design details, missing Nebius arms and the publication gate (T20)
**Context:** BENCH-1…BENCH-6 fix the sample (G = 16 dates, Dec 1–16, 2026; KNYC, KMDW, KMIA, KLAX), the 2 × 2
(No-Info vs Info-Parity × Nebius models vs NOAA baselines), the point-in-time contract (00Z run, 13:00 UTC evaluation,
`run_init + 6 h ≤ eval_ts`), RPS over 2 °F bins, binary Brier, date-clustered bootstrap CIs (10,000), the BENCH-5 gate
and the citations. They leave open where the bins sit, what the binary question is, the exact statistical baseline,
the climatology window, what happens without Nebius, and how the gate is checked. T08 (Nebius) hasn't run, and
`NEBIUS_API_KEY` is empty.
**Decision:** (all pre-registered in `docs/benchmark_preregistration.md`, committed before any score was computed)
- **Bins and binary event:** K = 20 ordered whole-°F bins: `≤ c−19`, 18 bins of 2 °F from `c−18` to `c+17`, `≥ c+18`.
  `c` is the median of the station's climatology sample for the date, rounded half up. The binary event is
  `high ≥ c` ("at or above the usual high"). Both are fixed before outcomes and blind to the NBM, so No-Info prompts
  leak nothing and every arm answers the same question.
- **Run:** the NBS 00Z run of the target date only. BENCH-2 also mentions 12Z, but 12Z + 6 h = 18Z > 13Z, so a same-day
  12Z run breaks BENCH-3. The build also refuses any stored run that isn't exactly 00Z on the target date (so an 06Z
  run, which would pass the 6 h rule, can't slip in).
- **Climatology:** ACIS `maxt` for 1996–2025 (the 30 Decembers before the cutoff), ± 7 calendar days around the
  month-day, missing days skipped; bin shares. Code checks every date is before 2026-12-01.
- **Statistical baseline:** anchor = NBS 00Z max; errors `obs − NBS` over D−30…D−1 (ACIS integers, NBS 00Z of each
  day; ≥ 20 pairs or the arm is missing for that row). Bias-corrected (primary): Normal(x̂ + mean e, sd e, ddof 1).
  Raw (b = 0): Normal(x̂, rmse e). σ ≥ 1 °F. Half-degree continuity correction on bin edges. The D−1 high is in the
  window: its final CLI is issued 06:00–09:30 UTC on D, before the 13:00 UTC evaluation.
- **Outcome:** the final IEM CLI high (SPEC §5.7 product rule); ACIS must agree or the build stops for a human (none
  disagreed on the 64 city-days). A city-day without a final CLI would be dropped from every arm and listed.
- **Nebius arms:** explicitly **missing** ("Not run yet") in the JSON and on the page, which BENCH-2's acceptance allows.
  This session's web access is read-only GETs (no paid POSTs), T08 hasn't picked the models, and there's no key. The
  runner is ready and tested offline (`--models --model 'id|Name|YYYY-MM-DD'`): 20 bin probabilities as JSON,
  temperature 0, one retry, strict parse (sum 1 ± 0.02, renormalized), raw text kept and re-parsed at build. Each
  model's release date is printed, and one on/after 2026-12-01 is flagged. Bins are elicited jointly, so the sum-to-1
  coherence error isn't reported (BENCH-4 asks for it only under per-bin elicitation).
- **Gate (BENCH-5):** `app/services/benchmark.py` publishes only when the results parse, every NBS row passed point in
  time, and ≥ 3 audit sections (`### <station> <date>` with `- Verdict: PASS` and `- Official CLI high: N`) match the
  JSON's observed high. The Sat 11 AM ET deadline is a process rule; code doesn't check the clock. The audit was done
  by this task from the raw sources (bulletin text, raw NBS JSON, ACIS), like T03's hand-check: 4 city-days, one per
  station.
- **Copy:** the Crosier note on the page says "about 10% lower RMSE across all city-days" (not "after the first hour
  of trading") to keep trading language off the site (NFR-5). The four arXiv links were opened and their titles,
  authors and dates checked on 2026-12-18. "Benchmark" joins the nav.
**Consequence:** `/benchmark` is published with the three baseline arms and two cells marked Missing. The NBM-based
baseline beats climatology by a wide margin (CI excludes zero). Bias correction vs raw is a draw on RPS but the
bias-corrected Brier is lower (CI excludes zero, small). Once T08 lands, running `--models` fills the model cells
without touching the design; a model released after Dec 1 shows a warning.

## D-030 Linq V3 contract: what differs from SPEC §6.2, and the choices T12 inherits (T11)
**Context:** T11 read the Linq V3 docs and OpenAPI file and made read-only calls (`docs/api-notes/linq.md`). Most of
SPEC §6.2 holds (endpoints, bearer auth, `message.idempotency_key` in the body, `?version=2026-02-03`, creation-only
`signing_secret`, Standard Webhooks signing, `data.chat.is_group`, `data.chat.health_status.status`). A few facts
differ or leave choices open, and one setting is wrong.
**Decision:**
- **STOP confirmation:** Linq blocks every send after an exact opt-out keyword (403 / `2024`), including our one STOP
  confirmation. That single message is sent with top-level `override_optout: true`; no other message ever sets it. A
  `2024` on any other send marks the player stopped, without retry. Our STOP stays permanent until `PLAY`/`START`
  (stricter than Linq, which lifts its block on any later message).
- **Tapback only on iMessage and RCS:** on SMS Linq delivers a tapback as a separate text (`Liked "65"`), which reads
  as clutter and counts toward ≤ 3 messages per inbound. T12 skips the tapback when the inbound `data.service` is
  `SMS`; the typing call is made anyway (accepted, invisible off iMessage). This is LINQ-6's "fall back cleanly".
- **Dedupe key:** the body's `event_id` (Linq: "deduplicate on `event_id`", identical on every retry) is the value
  stored in `webhook_events.webhook_id`; the `webhook-id` header is still the signature input. Processing also
  dedupes on the message id `data.id` (SPEC already asks for that).
- **Signature window:** reject `webhook-timestamp` more than 5 minutes old (Linq) **or** more than 5 minutes in the
  future (Standard Webhooks); verify against the raw body; any `v1,` entry in the space-separated header may match.
- **`is_group: null`:** the schema allows it. T12 then reads `is_group` from `GET /v3/chats/{id}`; if that call fails,
  the event is marked `error` and retried by the sweep. It never guesses 1:1 (blindness) or group (a lost player).
- **Other payload versions:** a `webhook_version` other than `2026-02-03` is logged and answered 200 without a reply.
- **Endpoint:** every send is `POST /v3/chats/{chatId}/messages` (chat id from the webhook), never `POST /v3/chats`
  or `POST /v3/messages`. Send success is **202**; T12's client accepts any 2xx.
- **Idempotency charset:** Linq only limits keys to 255 chars; our `/^[a-zA-Z0-9_-]+$/` rule (I16) stays as is.
- **Subscription:** events `message.received`, `message.failed`, `message.delivered`. Each `target_url` can exist
  once per account, so ensure-webhook reuses an exact URL match and never touches other subscriptions (the live
  account already has a Linq-owned `chat.created` one).
- **`display_name`** on chats defaults to the recipients' phone numbers, so it is never stored or shown.
- **Not fixed here:** `LINQ_PHONE_NUMBER` in `.env` is a chat participant's phone, not the line. The spike reports it
  (`phone_number_is_the_line` FAIL) without printing either number. `.env` and Railway are Jason's to change, and
  `.env.example` now says which number belongs there.
**Consequence:** T12 builds on `docs/api-notes/linq.md`, the fixtures and `tests/linq_fakes.py`; its tests can sign
fixture bodies with the verified signer. Until Jason fixes `LINQ_PHONE_NUMBER`, the web text panel and QR point at
the wrong phone. The brief's proof routes (`/api/health`, `/api/turns`, `/api/brain`, START button, counters) are in
BACKLOG for T12/T18.

## D-031 Text bot details SPEC §6.2 leaves open (T12)
**Context:** T12 builds the Linq bot on D-030's contract. SPEC §6.2 fixes the keywords, copy, limits, keys and the
webhook steps; it leaves open how events are claimed and retried, what a few edge texts do, and how to keep a wrong
text number off public pages.
**Decision:**
- **Async processing:** the route answers 200 after one insert and hands the row to FastAPI `BackgroundTasks` (runs
  after the response is sent). A worker claims a row atomically (`pending` → `working`, `attempts + 1`) under a
  per-chat `asyncio.Lock`, so one chat's texts run in arrival order. `process_webhooks` (60 s, leader) sweeps
  `pending` rows ≥ 30 s old, `working` rows ≥ 5 min old (dead worker) and `error` rows (< 5 attempts). New statuses:
  `working`, `skipped` (other payload versions, outbound echoes, unused event types). Migration 4 adds
  `webhook_events.message_id` (unique with `event_type`: the "dedupe on message id" of SPEC step 3, enforced at
  insert) and `attempts`.
- **Re-runs are safe:** replies are planned and written to `message_log` (`pending`, key `in-{message id}-{n}`) in
  the same transaction as the lock, then sent; a re-run reuses the keys (Linq sends nothing twice). A text whose own
  lock already exists (same player, `locked_at` = this event's `received_at`) gets the same reveal + next instead of
  being read as a new answer.
- **Which question a number answers:** the player's `active_question_id` (set whenever a prompt is built). A number
  that reached us before that prompt was recorded (two quick texts) re-shows the prompt instead of locking a
  question the player hadn't seen. A number for an already locked question gets "Your first answer stands: you X%."
  plus the next step. No active question → the next step. A number in the first text from a new chat never locks
  (the player hasn't seen a question): onboarding only.
- **Keywords:** first word, letters only, case-insensitive. STOP family = first word `STOP`/`STOPALL`/
  `UNSUBSCRIBE`, plus Linq's own opt-out words (`CANCEL`, `END`, `QUIT`, `OPTOUT`, `OPT OUT`) only as the whole
  message (as Linq treats them), so "end of day maybe 60" still answers. A STOP from an unknown chat records a
  stopped player and confirms once. Stopped players get silence except `PLAY`/`START`, which re-join with the consent
  message again. The judge keyword (`JUDGE_KEYWORD`, compared in constant time, case-insensitive) is never stored as a
  source tag. `PLAY <tag>` sets `source_tag` only if it was empty (the first invite counts). SCORE copy (not in the
  SPEC's list): locked/settled counts, mean Brier and edge, rank. `FEEDBACK` text is stored with phone-like digit runs
  and emails replaced, `consent_to_quote=false`.
- **Onboarding extras:** the first message is always CONSENT+Q (no link, no effect). If the first text was `WEB`,
  `HELP`, `RULES` or `FEEDBACK …`, its reply goes out as message 2 (so the link is never in the first outbound). With
  no open question the consent line goes with the paused notice ("Text PLAY to check again"): no cold texts later.
- **Cap:** `players.contact_counts(...).public ≥ PUBLIC_PLAYER_CAP` at a new chat's first text → `capped` + CAPPED (no
  link). A capped player's `PLAY` is re-checked (gets in if a place opened or with the judge keyword), `WEB` works,
  anything else repeats CAPPED (they texted us; no lock for capped players).
- **Health:** `CRITICAL` (Linq) or our `BLOCKED` mark (after a 403 other than 2024, or 409/2013) → nothing is sent
  except the one STOP confirmation; settlement texts skip such chats (`notify.eligible`). `OPTED_OUT` is not a gate
  (Linq: gate on the 403). The next inbound text replaces the mark with Linq's current status. A failed send stops
  the remaining replies to that text (marked `skipped`).
- **Group chats:** the GROUP reply is claimed once per chat in `app_kv` (`linq_group:<sha256 prefix of chat id>`);
  no player row is created (no cap use). If that one send fails, the claim is released so the next text retries.
- **Typing and tapbacks** are logged in `message_log` (kinds `typing`/`tapback`, no key) for `/proof` counts;
  results times in "Round done" are moved past quiet hours ("expected Sat Dec 19, 7:30 AM EST").
- **Sanitizing:** handles (and any whole phone- or email-shaped value) become the salted handle hash: the phone hash
  for numbers, `sha256(salt + "handle:" + lower-cased address)` for Apple ID emails; without `PHONE_HASH_SALT` they
  become `<handle>` and `phone_hash` stays empty (never unsalted). Chat ids are kept: the bot needs them.
- **Wrong text number (T11 finding):** `ensure-webhook` also compares `LINQ_PHONE_NUMBER` with `GET /phone_numbers`.
  On a mismatch it hides the play-by-text panel, `sms:` link and QR at once and stores the verdict with a salted hash
  of the configured number in `app_kv`, so the panel stays hidden after restarts until the setting changes.
- **Messages** check banned words through `app/core/wording.py` (the scanner rejects the pattern inside copy files).
**Consequence:** T17 adds the contact card and confetti on top of `LinqClient`/`LinqNotifier` (keys `card-{player}`
and `settle-…` already fit). T18 builds the feed from `message_log` (kinds, statuses, latencies; no bodies). The
brief's `/api/*` routes stay in BACKLOG for T18.

## D-032 Nebius models: picks, gate details, failure kinds and what the reveal shows (T08)
**Context:** SPEC §5.9 and MOD-1…MOD-6 fix the shape (≥ 2 open-weight families, facts = what players see, input-hash
gate, temperature 0, one retry, "no forecast", call log, daily spend cap) but leave the model choice, the hash's exact
contents, what a failed HTTP call means for the gate, and where response times appear (the Nebius brief asks for the
model name *and* actual response time beside the result, in the UI and in server responses). The account answered
every completion with 402 `credit_balance_exhausted` on Dec 19 (`GET /models` worked).
**Decision:**
- **Models:** `Qwen/Qwen3-30B-A3B-Instruct-2507` ("Qwen3 30B", Alibaba, 2025-07-30) and `openai/gpt-oss-120b` ("gpt-oss
  120B", OpenAI, 2025-08-05), both Apache-2.0 and `json_mode` (docs/api-notes/nebius.md). `config.DEFAULT_NEBIUS_MODELS`
  holds the pair: used when `NEBIUS_MODELS` is unset **and** a key is set (no key → no models, as before);
  `NEBIUS_MODELS` overrides. The catalog (`core/model_prompt.MODEL_CATALOG`) keeps family, developer, release date,
  license, prices and request settings per ID; an unlisted ID gets conservative prices ($1/$3 per 1M) so the spend cap
  errs safe, no JSON mode, and no release date.
- **Request:** one user message with the SPEC template, `temperature: 0`, `response_format: json_object`, `max_tokens`
  64 (Qwen) / 1024 with `reasoning_effort: low` (gpt-oss, whose thinking counts against `max_tokens`). Read timeout
  45 s (reasoning), connect 5 s; transport retries as the weather adapters (2, on 5xx incl. 529, timeouts, dropped
  connections; never on 4xx).
- **Prompt facts:** the question's latest forecast snapshot at run time, written as players see it: value with its
  decimal ("41.3°F"), "NBM run 2026-12-18T06Z", or "latest NBM run; run time not published" when the run is unknown
  (no fetch time: it isn't a forecast fact and would change every fetch), the anchor named honestly ("GFS" for the
  `gfs_seamless` fallback). Never an ensemble number.
- **Input hash:** SPEC's fields (question id, threshold, kind, station, target — the date, or the UTC target time for
  H1 —, NBM run, NBM value rounded to 0.01 °F, observation time and temperature) **plus** the anchor name and
  `PROMPT_VERSION`, since both change the prompt. A snapshot version whose model-visible facts didn't change (e.g.
  only the ensembles moved) asks nobody.
- **Gate and failure kinds:** call when the latest row for (question, model) doesn't hold an answer for the current
  hash. An answer = a valid `p`, or a malformed reply after the retry (`error` starts `invalid answer`; final for those
  facts: never a filler, never re-asked until the facts change). A first malformed reply is stored with
  `… (retrying)` and immediately retried. No usable HTTP answer (402, 401, 429, 5xx after retries, timeout) is logged
  with `p = NULL` and the HTTP error and is **not** an answer: the next run asks again. Every HTTP call is one row
  (MOD-4), so the reveal (latest row with `model_ts ≤ lock_ts`) honestly shows "no forecast" when the latest attempt
  for the current facts failed.
- **Row fields:** `model_ts` = `created_at` = when the answer arrived; `latency_ms` = the final attempt's request →
  body time; `cost_usd` from usage × catalog price (NULL without usage, e.g. 402); new column `request_body` (migration
  5) holds the exact JSON sent (no key); `raw_response` the body as received (≤ 50,000 chars).
- **Spend cap:** checked before every call with `models_llm.nebius_usage` (the UTC-day sum `/status` shows, D-028;
  `status.nebius_usage` now imports it). Reached (or a limit ≤ 0) → skip, log, no row; the job fails so the alert
  says AI picks are paused. Concurrent calls can overshoot by at most a few calls (cents).
- **Jobs:** `refresh_models` every 20 min, first run 60 s after start; `trigger_refresh_models` runs the same refresh
  for the questions `refresh_forecasts`/`roll_slate` just snapshotted, logs failures and never fails the weather job.
  One refresh at a time per event loop (a lock), so the trigger and the job can't ask twice. At most 4 calls at once.
  The job fails on HTTP errors or the cap, not on malformed answers (the model's fault, recorded) or when off.
- **Response time beside the pick:** `ModelPick.latency_ms`; web reveal "(open AI, 8:20 AM EST, answered in 420 ms)",
  text reveal "AI: Qwen3 30B 35% in 420 ms · gpt-oss 120B 40% in 1.8 s (8:20 AM EST)" (≥ 1 s shown as "1.8 s").
- **`/proof` and `/proof.json`:** per configured model: ID, family, developer, release date, license, price, calls,
  answers, final no-forecasts, median response time over calls the model answered, average cost per call, last
  answer. One sample call (newest valid answer with a stored request): from a settled question when one exists (answer
  shown), else the newest with the answer masked ("hidden until this question settles"), so `/proof` never shows an AI
  pick before players lock (I1). Shadow questions are never asked (they're never open).
- **Merge with T14–T23 (retry, Dec 20):** `/proof`'s Nebius section lives in `partials/proof_models.html`, the slot T18
  left for it (D-035); `/proof` keeps T18's feed and `/api/turns`, and adds `/proof.json`. The leaderboard's model rows
  show MOD-6 from the catalog and the call log ("released Wed Jul 30, 2025 · about $0.00002 per call";
  `leaderboard.model_facts`), and a configured model without a settled pick is listed as "no settled pick yet" instead
  of "coming". `/about`, README and `docs/SUBMISSION.md` no longer say "not running yet". T15's parity test now builds
  the real model prompt and checks the model input hash moves with the observation.
**Consequence:** the AI line runs whenever the account has credits; if they run out, every reveal says "no forecast"
for both models and `refresh_models` alerts. H1 already carries its observation into the prompt and hash (T15). T20
can run its Nebius arms with the same IDs. Completion fixtures are recorded (Dec 20).

## D-033 v2 fixes without peer notes: chatter after the last lock, and naming a city that isn't open (T14)
**Context:** T14 ships one fix per peer note, but `feedback/peer-notes.md` didn't exist by the deadline and no R1
review (T13) is in the tree, so the card's fallback applies: the two most valuable fixes from own testing of the live
round and the text bot, cited `source: "own test"`. A scripted walk on the test fakes (PLAY → answers → chatter →
keywords, then `/live`) showed two problems. (1) After a player's last lock, *any* non-keyword text ("thanks!",
"hi") got "Your first answer stands: you 40%." (D-031 sends that note whenever the active question is already
locked, before parsing). (2) With one city paused (stale data) or between its noon close and the next `roll_slate`,
calling the other city ended on "Round done" / "You've called every open question" with no word about the missing
city, so a player had no reason to come back for it. (D-032 is taken by the T08 branch that hasn't merged yet.)
**Decision:**
- **Chatter vs a changed answer:** when the active question is already locked, the text is parsed first.
  `bot.tries_an_answer` = a usable number, several numbers (`ambiguous`) or one out of range; only those get "Your
  first answer stands" + the next step. Anything else (no number, bare yes/no, empty) gets just the next step (the
  next question or the round-done line), one message, no typing or tapback. It still answers every such text
  (inbound-first; one message per inbound), rather than going quiet like ASK_NUMBER: a "thanks" after the round is
  a fair moment to say when results come.
- **Waiting cities:** `play.NextStep.waiting_cities` (round complete only) lists the daily-slate cities (`D1` New
  York, `D2` Chicago, from `slate.DAILY_SLATE`) with no open, pre-deadline, non-shadow question at `now`. It is
  derived from the open questions, so no job run or stored pause reason is needed, and it covers both "paused for
  data" and "between the noon close and the next roll". When nothing is open at all the step stays `paused` (the
  OPS-4 notice) with no list. Copy (`formatting.waiting_label`): "Chicago's question isn't open yet: we open a
  question only once fresh forecast data is in." + "Text PLAY later." (text, a line appended to SPEC §6.2's NEXT
  round-done line, which keeps its wording) or "Check back later." (web, under the round-done paragraph). NEXT stays
  ≤ 4 lines and, with a lead line, ≤ 6.
**Consequence:** H1 (T15) isn't in `DAILY_SLATE`, so a missing H1 slot is never listed; if T15 wants "the 3 PM
question opens at 1 PM" it can add its own line. When peer notes arrive, a later card (or a re-run of T14) adds their
fixes to the v2/v3 changelog with `source: "peer note PN-n"`.

## D-034 H1 details SPEC §5.1, §5.2, §5.7 and §5.9 leave open (T15)
**Context:** SPEC fixes the H1 targets (09:00/15:00/21:00 ET at `KNYC`, lock −2 h, "the next target whose deadline
is in the future"), the anchor (NBM at the target hour, members at that hour, `σ_floor` 1.5 °F, `c` = 0), the latest
routine observation in the prompt and the model input hash, and settlement (routine T-group METAR closest to the
target in `[target − 30 min, target + 5 min]`, poll every 5 min, wait before `target + 90 min`, void at/after it,
AWC fallback; D-014 already reads AWC and NWS together). It leaves open where the observation lives and how fresh it
must be, when a window counts as complete, what a void writes and who hears about it, and how parity is checked while
the Nebius layer (T08) sits on an unmerged branch.
**Decision:**
- **Observation store.** `refresh_forecasts` (20 min) also reads both METAR feeds for `KNYC` (last 3 h; AWC text wins,
  NWS fills gaps) and stores the newest routine report with a T-group (observed ≤ now) in `app_kv`
  `latest_obs:KNYC` (`app/data/observations.py`: time, exact T-group tenths, source, text, raw payload id, fetch
  time). An older report never replaces a newer one; a correction (`COR`, same time, new text) does. One feed down is
  a warning; both down fails the job (`WeatherRefreshError`, OPS-3), and the stored record stays.
- **H1 needs a usable observation to open or refresh** (fail closed): observed ≤ 3 h before `now` (two missed hourly
  reports, the same 3 h as NBM) and fetched by `now`. Without one H1 is paused (`roll_slate` fails like any paused
  code, so alerts fire); an open H1 keeps its last snapshot. The prompt facts SPEC lists for H1 are then always
  complete, and the model prompt always has the observation line.
- **Snapshot.** H1 snapshots carry `obs_time_utc`/`obs_temp_f` (decimal °F) and `raw_payload_ids["obs"]`; their
  `input_hash` adds `{time_utc, temp_c_tenths}` (not the source, so the same report from the other feed is no new
  version). Daily snapshots hash exactly as before (no `obs` key), so deploying T15 writes no spurious versions.
  A new observation → a new version → `report.new_snapshots` → the `refresh_models` hook (T08 re-asks the models).
- **Parity.** Players read `play.prompt(...)` and models read `models_llm.facts_for(question, snapshot)` (T08
  branch) — both from `slate.latest_snapshot(question, at=now)`, so the facts are equal by construction. T15's
  parity test compares the prompt with the exact snapshot fields T08's `facts_for` reads (threshold, kind, station,
  target, NBM value/run, observation time/temperature) and checks the observation is in the hash that gates new
  versions. Once T08 merges, the test should also build the real model prompt (BACKLOG).
- **Targets.** `next_h1_target(now)` scans today's and tomorrow's local targets for the first deadline strictly after
  `now` (a deadline equal to `now` has passed, as `close_due` closes at `now ≥ lock_deadline`): from 19:00 ET it is
  tomorrow 09:00. `target_date` is the local date (the 9 PM target is 02:00Z the next UTC day). One question per
  target hour in any status; if one exists but isn't open, H1 is paused rather than skipping ahead. Band slot =
  2 + index (0/1/2). Times come from `zoneinfo`, so DST shifts the UTC hours.
- **Settle timing.** An H1 is due from `target + 10 min`: the window closes at `target + 5 min`, and AWC receives a
  report ~3 min after observation (`docs/api-notes/awc.md`), so the closest report is chosen from a complete window
  rather than whatever is in at `target + 0`. The results ETA stays `target + 15 min` (T07).
- **Void.** At/after `target + 90 min` with no valid routine report, and only when at least one feed answered in that
  poll: a `settlements` row with `observed_f`/`outcome`/`source` NULL and a `void_reason`, status `void`, no scores, no
  texts. If both feeds are down it keeps waiting (`late`), and the job fails until they answer: voiding during an
  outage could discard a question that has an official reading. `settle_h1` also fails for 15 min after a void
  (≥ 2 runs at 5 min), so OPS-3 posts one alert, like D-024's ACIS window.
- **Stored reading.** `observed_f` = T-group °F (exact hundredths), `source` = the report's feed (`awc_metar`/
  `nws_metar`), `product_id` = `METAR KNYC 181951Z` (+ ` COR`; short, fits the column), `product_ts_utc` = the
  observation time, `raw_payload_id` = that feed's payload. Outcome `1[temp_f ≥ T]` (`core.scoring.hourly_temp_outcome`).
- **Copy.** Text QUESTION (H1) keeps SPEC's wording with `{target_label}` = `3 PM EST today` / `9 AM EST tomorrow` /
  `9 AM EST Sat Dec 19` and the place `NYC (Central Park)`; the SETTLEMENT first line for H1 is `Settled: NYC 3 PM EST
  Fri Dec 18 = 42.08°F (NWS METAR) -> YES` (SPEC's line is about daily highs). `nws_metar` is labeled `NWS METAR` like
  `awc_metar`. The web scorecard's "Source" badge now marks the ACIS fallback only (METAR is H1's primary source).
- **Tests.** `FakeOpenMeteo.mock()` also answers both METAR feeds (empty by default), so daily-slate tests keep H1
  paused for lack of an observation; four slate assertions that listed every code now name H1. No migration: every
  column H1 needs existed since T05.
**Consequence:** H1 opens on the first `refresh_forecasts` after deploy that stores a routine observation, is first in
every round while open, and settles ~10–15 min after the hour. The prompt's observation can lag a new hourly report by
up to ~20 min (labeled with its time). Voided H1s show on `/me` under "Not scored"; no text announces them (BACKLOG).

## D-035 Leaderboard, text feed and share block: details SPEC §5.8, §6.1 and T18 leave open (T18)
**Context:** T18 builds `/leaderboard` (WEB-6), the anonymized text feed on `/proof` (WEB-7), the share block (WEB-8)
and MOD-6 on the page. T08 (Nebius) hasn't merged: its branch is blocked, so there are no model snapshots in `main`.
The Linq brief (`docs/briefs/linq.md`) also asks for public health/turns routes that T11/T12 left for this card.
**Decision:**
- **One board.** WEB-6 says the raw sims, each model and the crowd "appear as players", so `/leaderboard` ranks the
  cohort's players and the non-human rows together in one `core.scoring.aggregate_leaderboard` call
  (`leaderboard.board_rows`; keys `player:<id>` vs `baseline`/`raw`/`crowd`/`model:<id>`, so ties sort the same way
  everywhere). The SMS `SCORE`/settlement rank stays the T09 player-only rank ("Rank 2 of 5 players"); the page shows
  the combined position. Non-human rows carry a badge (the zero line, unadjusted ensemble, open-weight AI, players'
  average) and the same Provisional rule (< 10 settled questions).
- **Counters.** T09's `cohort_counts` (players and calls with a settled live score, testers apart, settled questions)
  plus `joined_counts`: distinct players with ≥ 1 `origin=player` call on a live question, by cohort and channel, any
  status. It is one total per cohort across all questions, never per question, so it can't be read as an open
  question's crowd size next to a crowd %. `?cohort=testers` shows the testers' board; anything else → outside.
- **Feed = round trips.** A row is an inbound text (`message_log` direction `in`) whose first reply
  (`in-{message id}-1`) was **sent**; texts answered with silence (after STOP, unhealthy chat, failed send) are not
  round trips. Columns: arrival time (`received_at`, ET), channel from the stored webhook payload's `data.service`
  (`text` when unknown), what happened (from the first reply's kind), question code, typing and tapback (answer locks
  only; matched by player + question, which is unique per lock; SMS shows "not on SMS"), reply time = first reply
  `sent_at` − arrival (for a lock, the reveal latency), and the question's state now (waiting / settled / void).
  Last 10, newest first, from the newest 80 inbound rows. Group-guard replies count (no player, no question).
- **No probabilities in the feed at all**, also after settlement: WEB-7 only requires hiding them until settlement,
  but a locked answer next to a time and channel is more than the feed needs, and none of the columns needs a number.
  Texts about a shadow question are dropped (I15). No player id, nickname, chat id, handle hash or message text.
- **`/api/turns` and `/api/health`.** The Linq brief's routes: `/api/turns` = the feed as JSON (same fields, plus the
  sender counts); `/api/health` = the `/healthz` handler under a second path. The brief's `POST /api/brain` browser
  tester, START button and persisted web-visit counter stay in BACKLOG (not T18's card). Unique Linq senders are shown
  on `/proof` from `players.contact_counts` (outside, testers excluded, capped).
- **Share block.** After the replay summary and on the live round's "Round done" card only (never mid-round, never on
  the paused card). Replay text may give the player's result (settled days, numbers already public on the replay);
  live text has no number at all — not the sharer's own call either — because the reader may still play those
  questions. Link = `PUBLIC_BASE_URL` (fallback: the request's base URL) + `/` or `/live?ref=share` (USR-3 source
  tag). A read-only text box works without JavaScript; `share.js` adds Copy (clipboard API, `execCommand` fallback)
  and a Share button shown only where `navigator.share` exists. No nickname, no call to vote.
- **MOD-6 fallback.** No catalog of release dates/prices exists in `main` (it lives on the T08 branch), so model rows
  and the `/proof` model list say "release date and cost per call: coming" and `/leaderboard` names configured models
  without a scored pick as "coming". No number is shown for a model until real calls are logged.
- **Merge note for T08.** `formatting.latency_label` is the same function T08's branch adds (same text, same place);
  `/proof`'s Nebius card is a separate partial (`partials/proof_models.html`) so T08's section can replace it.
**Consequence:** The board, feed and share block work today on real data. The model rows, release dates and cost per
call appear once T08 lands and its catalog is wired into `proof_models.html` and the board's model badge.

## D-036 Replay of live rounds: export path, deck order and v2 item rules (T19)
**Context:** T19 rotates the frozen Friday (Dec 18) D1/D2 live rounds into the Blind Replay (WEB-2, SPEC §5.10 v3),
pulling them from the production database "via the admin export or a read-only admin JSON endpoint you add". No
deployed endpoint exports per-question snapshots (SPEC's `/admin/export/evidence` is aggregates only and isn't
built yet), this worktree's `DATABASE_URL` is a local SQLite file, and an endpoint added here isn't live until the
autopilot deploys it. T08 (Nebius) and T17 (Linq craft) haven't merged.
**Decision:**
- **Fallback taken.** Friday's questions aren't reachable from here, so the replay keeps its v1 items and the export
  path is complete and tested: `GET /admin/export/replay?date=YYYY-MM-DD` (read-only, bearer) and
  `scripts/build_replay_v2.py` (that GET by default, or `--database-url` with SELECTs only, or `--from-json`). It
  writes `data/replay/blind_replay_v2.json` only when the document passes the site's checks. No v2 file is committed
  and nothing was invented.
- **As issued = at the lock.** Each item's numbers come from `play.visible_numbers(session, question, None, models)`:
  the latest snapshot with `created_at ≤ lock_deadline` and each model's latest snapshot with `model_ts ≤
  lock_deadline` (the leaderboard's non-human rows use the same rule, SPEC §5.8). Using the gate means an unsettled
  question can't be exported at all (I1). Every configured model is listed; one without a valid pick is `p: null`,
  shown as "no forecast". With no model configured or picked (T08 not merged), the item still has an AI line,
  "Open-weight AI: no forecast", so the reveal doesn't imply the AI was left out on purpose.
- **What's exported.** Settled, non-shadow `daily_high` D1/D2 questions of the date (H1 asks about an hour, so the
  replay's "official high" wording doesn't fit it). Settled from the CLI or the labeled ACIS fallback; a non-whole
  official high is skipped. No player data: no forecasts, crowd, scores or ids. Left-out questions go to `skipped`.
- **Deck order.** v2 items first, then v1 items, capped at 3 (`REPLAY_LENGTH`; SPEC §5.10 "After 3: summary" and the
  45-second target). Friday has 2 daily questions, so the deck becomes Fri NYC, Fri Chicago, Dec 14 NYC. A missing v2
  file is normal; an invalid one is logged and skipped (v1 alone); an invalid v1 with a valid v2 serves v2 alone;
  neither → the paused notice. Each item keeps its own badge (I13).
- **Blind before the answer.** Item ids are opaque (`v2-1`, `v2-2`); the badge is "Settled live rounds, numbers
  frozen at lock" (7 words, no date, because every v2 item shares one date and a dated badge would give it away). The
  hidden-field list grows by `raw_sims`, `models`, `lock_deadline`, `snapshot`, `settlement_source`, … so a document
  that lists them as visible is refused. The prompt gains two labels: the badge and the anchor name ("NBM", or "GFS"
  for the `gfs_seamless` fallback, D-019), so a fallback snapshot isn't called NBM.
- **Checks on load.** v2 items need raw sims with p = k / M and a known family label, model picks with a timed
  `model_ts ≤ lock_deadline`, no duplicate model, and the settlement source's links (CLI JSON + bulletin, or ACIS).
  Source links come from the stored Open-Meteo request URLs only when they are on Open-Meteo's public hosts, else the
  API endpoint.
- **T04 tests pin v1.** The shared `client` fixture passes `replay_v2_path=None`, so the T04 walkthroughs keep testing
  the v1 deck by id once a v2 file is committed; `test_default_app_serves_the_committed_files` covers the real
  default.
- **v3 changelog.** Lists what shipped since v2's entry: H1 (T15), `/status` + alerts (T16), leaderboard, proof feed and
  share box (T18), the benchmark tab (T20, shipped before v2's tag but in no entry), and the replay export, worded
  so it doesn't claim Friday's rounds are in the replay yet. Contact card and confetti (T17) are left out because they
  didn't ship.
**Consequence:** After deploy, one command (`python scripts/build_replay_v2.py`, with `ADMIN_TOKEN` and
`PUBLIC_BASE_URL` in `.env`) plus a commit puts Friday's rounds in the replay. Until then the replay is v1, and the
changelog, `/about` and README say so.

## D-037 Hardening: what the checker adds, how the acceptance and smoke scripts judge, what "rebuild" covers (T22)
**Context:** T22 may only add checks to the frozen `scripts/check_invariants.py`, and the card leaves open how far the
new scans reach, what an outside acceptance check can prove without knowing hidden values, and what NFR-7's "rebuild
every score" means. `PUBLIC_BASE_URL` was empty in this worktree and H03 (`docs/briefs/help-answers.md`) was missing.
**Decision:**
- **Checker additions, nothing changed.** Every T00 check, pattern and test stays as it was. Added: banned words in
  string literals of all `app/**/*.py` (comments and docstrings aren't copy; `app/core/wording.py` and
  `app/core/nickname.py` hold the filter word lists and are skipped); phone shapes in every other file (string
  literals only for Python, matching T00's "a phone in an `app/core` comment passes" test; SPEC/CLAUDE/REQUIREMENTS/the
  checker and test code are skipped because they document or build fake numbers); `secret-log` and `pii-log` (AST, any
  `print`/`log.*` call that passes a secret setting, `.get_secret_value()`, or a variable named like a phone, handle
  or chat id, deliberately strict: even "is it set" logging must not name the secret); `pii-column` (an ORM attribute
  named phone/e164/msisdn/email/handle other than `phone_hash`); `env-file` (tracked or un-ignored `.env*` other than
  `.env.example`, or a database file); and `pages`.
- **`pages` runs in the gate.** The checker imports the app only for this check, builds it on a temp SQLite file
  with the scheduler off and every external client unset (explicit `None` beats environment variables), adds a canary
  text player, renders every public GET route without path parameters (admin excluded) and scans the bodies. It runs
  only when `app/main.py` exists under the root (temp test repos skip it), takes ~3 s, and a page check that can't run
  is a finding (fail closed); `--no-pages` exists for a Python without the app's dependencies. Attribution (I14) is
  checked on rendered `/about` and on README here, so T00's minimal-README test still passes.
- **Acceptance from outside.** The site's own text line is the one phone number allowed on public pages: the script
  allows exactly the numbers advertised in the page's `sms:` links (WEB-4 shows it on purpose) and flags any other
  phone shape. Without hidden values, "blind" is checked structurally: no reveal markup on a cookie-less `/live`, no
  probability-like keys in `/api/turns` and `/status.json`; the value-level scan of every route stays in the offline
  tests. The webhook check sends one unsigned and one badly signed POST (refused with 401 before anything is stored, so
  no side effect). Page budget 3 s (WEB-1). Exit 2 = unreachable, so "site down" isn't reported as a failed check.
- **Smoke run in-process.** `httpx.ASGITransport` with the app's lifespan, a fixed clock and a fake Linq client keeps
  it local, quick (~4 s at n = 25) and free of real contacts; SQLite (not Postgres) is the concurrency floor here.
  "Typing + tapback before reveal" is checked on the fake client's call order; p95 counts receipt to the last reply,
  because `BackgroundTasks` finish inside the ASGI call.
- **Rebuild scope.** `replay_all.py` re-derives each reading from its stored raw payload with settlement's own
  parsers, recomputes the outcome, re-checks the lock-time bindings (latest snapshot `created_at ≤ lock_ts`; each
  model's latest `model_ts ≤ lock_ts`; `admin_shadow` forecasts skip the binding check by design) and rescoring to
  1e-12. It does not refit `p_ref` from the raw ensemble payloads (the slate stores the snapshot it computed; a refit
  would need the whole input pipeline); BACKLOG.
- **Fallbacks.** No `PUBLIC_BASE_URL` → acceptance wasn't run against a live site; it ran against the real app
  in-process in tests. No `/help` answers (H03) → user evidence keeps the USR-4 aggregate shape and README makes no
  claim about the `/help` format.
**Consequence:** The gate now renders the site on every merge and catches copy, privacy and secret slips in code and
pages, not just in templates. Running `python scripts/acceptance.py --base-url <live url>` after deploy is the one
remaining live check (needs no secrets).

## D-038 v4 fix without outside feedback or usage data: ratios and number words in text answers, measured from the log (T21)
**Context:** T21 asks for the most valuable fix from outside-user feedback, a test, a before/after metric from the
event log (PROG-4) and a v4 changelog line. `feedback/user-feedback.md` didn't exist (H12 not ready), and the card's
fallback (real usage from the DB) wasn't reachable either: the worktree's `DATABASE_URL` is a local SQLite path with
no file, `PUBLIC_BASE_URL` is empty, and nothing in the repo records the deployed URL. So no outside text, parse
failure or drop-off could be read.
**Decision:**
- **Which fix.** By text, the one place a player can type anything is the answer, and a text that doesn't parse costs
  the player a round trip (ASK_NUMBER) and then silence (asked once per question, SPEC §6.2), right at their first
  question. Own testing of chance phrasings the v3 rules refuse found two clear, unambiguous families: a ratio
  (`7 out of 10`, `1 in 3`, `3/4`) and one number in words (`seventy`, `sixty-five percent`, `a hundred`,
  `zero chance`). The parser now reads them (rule 6 in `app/core/parser.py`, reasons `ratio` / `words`), still
  regex + `Decimal`, no LLM (CORE-3).
- **No v3 reading changes.** Rule 6 runs only when the §5.5 rules end in `ambiguous` (ratios have two numbers) or
  `no_number` (words have none). Every text v3 reads keeps exactly its value (randomized test), and the 30-case table,
  extras and property test are untouched. `parse_probability(text, extended=False)` is the v3 parser, kept so the
  metric re-reads the same texts both ways.
- **Guards, because answers lock for good.** A ratio needs N ≤ M, M from 2 to 100, and no other number in the text;
  with `/` only M in {2, 3, 4, 5, 10, 100}, so a date like `12/19` stays `ambiguous`. A tens/teens/hundred word counts
  anywhere (like a digit token does today: `"65 feels warmer"`); a single-digit word only with `%`/`percent`/`chance`
  after it or as the whole text, so prose such as "no one knows" or "five more minutes" stays `no_number`. Two number
  words → `ambiguous` (one ASK_NUMBER). A word temperature (`forty F`, `ten degrees`) is skipped. `1 in 3` stores
  0.333… unrounded (§2: unclipped floats; shown as 33%).
- **The metric.** `services/usage.py` defines an *answer text* as an inbound text the bot logged as `answer` for a
  question its sender hadn't locked before it arrived (the locking text counts; chatter after a lock doesn't), with
  its words from the stored, sanitized webhook payload. It reports, for outside players and testers apart (USR-2):
  the share that couldn't be read by the v3 parser and by today's (same texts), what rule 6 newly reads, the reasons
  still unread, and with `change_at` the answer texts and ASK_NUMBER replies before vs at/after that time. Aggregates
  only. Exposed as `GET /admin/export/usage[?change_at=]` (bearer, read-only; a time without a zone → 422) and
  `scripts/usage_metrics.py` (GET from `PUBLIC_BASE_URL`, `--database-url` SELECTs only, `--from-json`; exit 0/1/2).
- **Changelog honesty.** The v4 line cites `source: "own test"`, not "usage data" or an outside user: neither existed
  when this shipped, and the evidence says so and points to the built-in measure. The changelog entry opens `v4`
  (T23 completes it and tags), so from this deploy `/version` reports `v4` (it reads the newest changelog entry,
  D-001); T19's test that pinned v3 as newest now finds v3 by version.
**Consequence:** PROG-3's outside-user change is still open until Jason pastes `feedback/user-feedback.md`; PROG-4's
number comes from running `python scripts/usage_metrics.py` against the live app after deploy (BACKLOG), and the v4
evidence line can then quote the measured rates.

## D-039 Release v4: evidence export built here, START button, honest About and submission draft, changelog times (T23)
**Context:** T23 asks for a final README pass, `/proof` and `/about` complete, the v4 changelog entry and
`docs/SUBMISSION.md`, with the outside-user evidence "from `/admin/export/evidence`; fill in numbers if reachable,
else placeholders". That route (SPEC §6.3, USR-4) had never been built (BACKLOG since T09, flagged for T23 by T22).
`PUBLIC_BASE_URL` is empty in this worktree and the local `DATABASE_URL` is SQLite with no file, so no live number
was reachable. `docs/briefs/help-answers.md` (H03) doesn't exist. The Nebius runtime task (T08) and Linq craft (T17)
never merged. `/about` still said text play "joins the same live round next" and that the AI models "make their own
forecasts", both untrue at v4. The v3 and v4 changelog dates carried UTC clock times labeled ET (v3 "19:20 ET"; its
commit was 14:20 ET).
**Decision:**
- **Build the evidence export** (`services/evidence.py`, `GET /admin/export/evidence`, `scripts/evidence_summary.py`)
  so the submission's numbers come from one read-only source Jason can run in one command. Definitions: an answer is
  an `origin=player` forecast on a non-shadow question (I15); a player has ≥ 1; a settled answer has a score (void
  questions score nobody); days are Eastern dates of the lock. Every total is split into outside / testers with the
  tester count beside it (USR-2). Invite tags only for outside players (the judge keyword is never stored as a tag).
  Quotes: only `consent_to_quote` rows from outside players, at most 3, scrubbed again. SPEC says "aggregates only";
  USR-1 asks for per-player records in the export, so they are included **de-identified** (channel, first answer
  date, counts, tag, tester flag; no id, nickname, chat id or hash). No `/help` format was available (USR-6), so the
  lines follow USR-4's list; SUBMISSION tells Jason to reshape them if `/help` specified a format.
- **START button** beside "Text PLAY now" on the play-by-text panel (`sms:` link with START): the Linq brief asks for
  it, the bot already treats START like PLAY, and it's a two-line template change. The QR keeps PLAY.
- **Not built:** the brief's `POST /api/brain` browser tester and a persisted page-visit counter. Both add a new
  public write path days before the deadline (a new visitor POST route that must stay blind, and a DB write on every
  page view); the web live round already is the online way to play the same game through the same code, and
  `/proof` + `/leaderboard` already count unique text senders and players per channel. Listed in README known limits,
  SUBMISSION ("be upfront if asked") and BACKLOG.
- **Honest copy over aspirational copy:** `/about`, README and SUBMISSION say the Nebius models are wired but not
  running; SUBMISSION gives a hook without "AI picks" and a Nebius paragraph to use if they still aren't live, and
  the video script drops confetti and the contact card (cut). The `/proof` building banner now says v4 is out and
  some sections fill in as parts go live.
- **Changelog times:** v3 → "2026-12-19 14:20 ET" (the commit time of its entry), v4 → "2026-12-19 16:00 ET" (this
  release), so the public dates are Eastern and in release order. Content of v1–v3 is unchanged. The v4 entry keeps
  T21's line verbatim and adds three own-test lines (START button, About, evidence export), each with evidence.
- **No private keyword in the repo:** SUBMISSION uses `PLAY <JUDGE_KEYWORD>` and phrases like "that private keyword"
  and "contacts reserved for judges"; a test fails if the requirements' example keyword appears after `PLAY`, and on
  internal strategy terms. The repo URL, live URL and number stay placeholders (the changelog also keeps `<GITHUB_REPO_URL>`).
- `scripts/acceptance.py` now expects changelog versions v1–v4 by default (REQUIREMENTS §11).
**Consequence:** the submission draft is complete except for numbers and URLs only the live deployment has; Jason
runs `scripts/evidence_summary.py`, `scripts/usage_metrics.py --change-at …` and `scripts/acceptance.py` after the
deploy and pastes the results. The Linq brief's `/api/brain` and visit counter, and every Nebius proof item, remain
open.

## D-040 Platform v2: the peer-note fixes on the web only; °C for display; edge labels; bars that leave the cells alone (Platform v2)
**Context:** Three peer notes arrived on Dec 20 (`feedback/peer-notes.md`): PN-1 (@valentin) "Let me type 35, not only
the five presets"; PN-2 (@eliot) a °C toggle for international players, and the edge sign (+ good / − bad) "took a
second to parse"; PN-3 (@ilya-fayerman) say in the first seconds what you compete against and how you score, plus
streaks. Jason asked for one release named Platform v2 (internal v4 → Platform v2), limited to templates, CSS and light
client-side JS (no change to scoring, settlement, the schema or the Linq webhook), plus two post-T08 checks (Open-Meteo
units, `/proof` blindness), a doc sync, and no commit, tag or push.
**Decision:**
- **PN-1 was about finding the box, not a missing feature.** Both forms already accepted every whole number 0–100 (the
  replay's `parse_percent` and the live round's `parse_probability`, checked for each n). The box sat to the right of
  a full-width slider and the presets drew the eye. Now the box comes first, beside the presets, under "Type any whole
  number from 0 to 100, or tap a preset" (`aria-describedby`); the slider stays (SPEC §6.1) as the third way in.
- **°F | °C is display only and client side** (`app/static/units.js`). The server still sends °F, so the blind scans,
  the °F assertions, scoring and SMS are untouched. In °C mode the script converts `NN°F` text inside opt-in
  `[data-temps]` containers only (the replay, the live round, the `/me` calls), never the whole page: `/about` and the
  benchmark write spreads ("σ = 2.5 °F", "2 °F bins") that must not be converted as temperatures. One decimal, and up
  to 3 only when two different °F values in a container would otherwise read the same: an H1 METAR reading of
  35.96 °F and a 36 °F threshold are both 2.2 °C at one decimal, which would make a "no" look like a tie. Whole-degree
  °C was rejected for the same reason (39 °F and 40 °F are both 4 °C). The scored °F value is the span's `title`. The
  switch is hidden without JavaScript and rendered only where temperatures exist (not on a paused replay, whose test
  requires no "°F" on the page, nor on a done or paused live round); the choice lives in `localStorage` (nothing
  stored server side). In °F mode the script doesn't touch the page.
- **Edge labels:** one macro, `partials/macros.html` `edge_status`, wherever an edge shows on the web (replay reveal,
  replay summary rows and mean, scorecard, `/me`, leaderboard). The sign comes from the unrounded value with the
  replay's 1e-12 tolerance, so a 0.0004 edge reads "0.000 (beat baseline)" and agrees with "You beat the baseline on N
  of 3" (the scorecard used to decide on the rounded text; it now follows the replay). The baseline's own row says
  "(zero line)". On the leaderboard the label is its own cell under a two-column "Mean edge" header, because tests pin
  `<td>+0.240</td>`; on cards it follows the `<strong>` value. The caption "Edge = Baseline Brier − Yours; positive is
  better." is inline on each card ("− each row's Brier" on the leaderboard). The old phrases ("you beat the baseline",
  "the baseline was closer") gave way to the labels; the three test assertions that pinned them now pin the label.
- **PN-3:** "Beat the forecast: call the temperature against weather models and open-weight AI, and we score your Brier
  edge automatically." is the first line of `/` and `/live` (`partials/opener.html`); the retell line stays on `/`
  (SPEC §6.1). **Streaks skipped:** they need a per-player record of days played (new stored data).
- **Bars without touching the cells:** each reveal row gets `style="--p: NN%"` (the same `pct` text its Chance cell
  shows) and CSS draws a bar under the number; "no forecast" rows get none. Bars exist only in the reveal and scorecard
  templates, i.e. after the player locked, so no new string reaches a pre-lock page. Settled cards add one legend line
  ("It happened, so a longer bar was closer").
- **Legibility:** pills, badges and the precomputed label used 0.85–0.9 rem (14.5–15.3 px on the 17 px phone root);
  now `max(16px, 0.9rem)`. A test reads every `font-size` in `site.css` at the phone root. Card padding, heading
  margins and table cells are slightly tighter on every page, including `/`, `/live` and `/leaderboard`.
- **Changelog:** a "Platform v2" entry, first in the file as Jason asked (the page sorts by date anyway), in ET, one
  change per peer note (PN-2 twice) with `source: "peer note PN-n (@handle)"` and a short quoted phrase as evidence,
  plus one own-test line (bars, 16 px). Its `tag_url` is the full `…/tree/platform-v2` URL Jason gave for the tag he
  creates (not the `<GITHUB_REPO_URL>` placeholder of the older entries, so it shows even without that setting).
  `/about` says "Live now (Platform v2)" and
  the `/proof` banner "Platform v2 is out"; `test_release_v4.py` now reads v4 as the entry after Platform v2.
- **Unchanged on purpose:** SMS copy (results and SCORE texts keep "Edge +0.019"; texts stay in °F), the replay share
  text ("mean edge +0.041"), and everything in `app/services`, `app/core`, `app/data`, the schema and the webhook.
- **The two checks:** `app/data/openmeteo.py` sends `temperature_unit=fahrenheit` on both ensemble families and on the
  NBM and GFS forecast calls, and refuses a member column whose unit isn't °F (`_check_unit`). So "0 of 82 sims" in New
  York is not a unit bug (a °C payload would fail closed, and if one got through, every New York count would be 0 at
  every threshold). It is the raw ensemble's cold bias: in the recorded Dec 17 run the 82 Central Park members ran
  1.0–2.1 °F below NBM within a 4–7 °F spread (Dec 17: NBM 43.1 °F, members 40.6–44.9 °F, so T = 46 gives 0 of 82),
  which is what the NBM-centered baseline corrects for. No code change; a test now pins the unit on every request.
  `/proof` and `/proof.json` show an AI answer only for a settled question; a new test puts an open question's newer
  pick beside a settled one and finds only the settled one.
**Consequence:** the web reads the way the peer notes asked, with no backend change and the same blind guarantees.
Edge labels by text, °C by text, a labeled share text and streaks are in BACKLOG. Jason commits, tags `platform-v2`
(the entry already links to it) and deploys.

## D-041 Platform v3: Nebius benchmark arms not run; unrun cells say "Offline backfill pending" (Platform v3)
**Context:** Jason asked to fill the `/benchmark` model cells only if `scripts/build_benchmark.py` had a Nebius runner
that finishes within about 5 minutes and respects `NEBIUS_DAILY_SPEND_LIMIT_USD`; otherwise restyle the cells.
**Decision:** not run. `--models` exists, but it never reads the spend limit or counts cost (the cap lives in
`app/services/models_llm.py` and counts `ModelSnapshot` rows, which this script doesn't write), it makes
64 city-days × 2 arms × 2 models = 256 calls one after another with a 60 s timeout and one retry each, and it writes
the answers file only after the last call, so a stop partway loses everything. The unrun model cells and the two
model comparisons now say "Offline backfill pending" in neutral styling and link to `/live` and `/proof`, where the
same two models answer live questions. Baseline arms keep the red "Missing" badge, since a missing baseline would be
a real gap. No benchmark number, JSON or script changed.
**Consequence:** the page no longer reads as broken; the cells fill in once the runner has a cap and checkpoints
(BACKLOG) and someone runs it.

## D-042 Editorial CSS redesign and Google Fonts: look only, pinned markup kept, a third-party font request (design pass)
**Context:** Jason asked for a publication-grade look on every page, limited to `app/static/site.css`, Google Fonts
and light HTML structure in `app/templates/**`: no Python, no JS behavior, no `data/changelog.yaml`. The tests pin
exact strings, selectors, `data-*` and htmx attributes, a 16 px minimum font size and the 8.5 rem / 9ch chance box.
**Decision:**
- *Fonts:* Plus Jakarta Sans (500–800) and JetBrains Mono (500, 600) load from Google Fonts in `base.html` with
  `preconnect` and `display=swap`, system fonts as the fallback. Mono is used for numbers, temperatures, Brier
  scores, edges and times, with tighter word spacing where a mono run holds words ("NBM high 64°F").
- *Cards:* one neutral hairline border and soft shadow everywhere; the kind of card shows as a 3 px strip along the
  top (drawn as a background, so the rounded corners clip it), not as a colored outline.
- *Question card:* two columns from 54 rem (question and "Forecast brief" left, picker right), which puts the whole
  card including "Lock it in" above the fold at 1280 × 800; stacked below that. The form's markup is unchanged; the
  number and its % read as one field because the wrapper carries the border and focus ring.
- *Reveal bars:* still driven by each row's `--p`, now two pseudo-elements on the Chance cell (rounded track and
  fill) instead of a background gradient; the cells' text is untouched. The Chance cell has no side padding so the
  fill is exactly `--p` of the track.
- *Edge callout:* a new `edge_tone` macro returns `tone-good` / `tone-bad` / `tone-level` with the same tolerance as
  `edge_status`, so the tint can never disagree with the words.
- *Small labels are 16 px*, not smaller: `tests/test_platform_v2.py` (NFR-11) allows nothing below 16 px on a phone,
  so pills, badges and table headers sit at `max(16px, …)`.
- *Emerald as text* is `#047857` / `#065f46`, not the brief's `#059669`, which is about 3.8:1 on white (below 4.5:1
  for body-size text); `#059669` stays for bars, dots and borders.
- *Top bar:* sticky from 44 rem up; on phones it is not sticky and the links scroll sideways in one row, so the bar
  doesn't take a fifth of the screen. `.replay` has a scroll margin so htmx's scroll-to-top clears the bar.
- *Changelog:* the version is an `<a class="version-pill">` (without `href` when there is no tag URL), because
  `scripts/acceptance.py` accepts only an `<a …>` between the `<h2>` and the version.
- *Visible text added:* a "Forecast brief" label on question cards; on `/proof`, an "Always on" pill for craft items
  that are rules (no count) and a "Where:" prefix. *Moved:* the tagline on `/` sits under the H1 (the opener is
  still the first line, PN-3). *Beyond the listed pages:* the `/status` tables are wrapped in cards to match.
- `site.css` now declares what the Tailwind CDN's preflight would otherwise reset (heading weights, list bullets,
  link underlines, `[hidden]`), so the pages look the same whether or not that script loads.
**Consequence:** every page view now makes a request from the visitor's browser to Google's font hosts, a new third
party next to the jsDelivr CDN; README "Libraries" says so. Blocking it changes the typeface only. Hosting the two
font files under `/static` would remove that request (not done here: the brief named Google Fonts). No scoring,
settlement, schema, webhook, JS or changelog change, so `/version` still reports Platform v3.

## D-043 Blind Replay demo counter in `app_kv`, separate counts on `/leaderboard`, Replay → Live handoff (commit 84a0083)
**Context:** The Blind Replay is stateless (no `players` row, no `ci_player` cookie), so people who only play it
appeared in no count, and its summary card led with "Play again". Production was live with an H1 settlement due at
3 PM EST, so the change had to need no migration and touch no settlement, slate, model or Linq code. `SPEC.md` stays
frozen at v1.4 during the event; this entry is the record of the behavior it does not describe.
**Decision:**
- *Counter:* every valid `POST /replay/answer` (one that produces a reveal) adds 1 to `answers` in
  `app_kv["replay_stats"]`; the last item also adds 1 to `completions`; `last_played_at` is the request time in UTC.
  Bad or out-of-step posts count nothing. It counts runs, not people: one visitor replaying twice is two completions.
- *Fail open:* the write runs in its own short transaction (`replay_stats.record_answer_safely`). Any error (no
  database, no table, a lost race on the first insert) is logged by exception type and swallowed; the replay still
  answers. An undercount is accepted in exchange for the replay never breaking.
- *Still stateless:* no player, no cookie, no new table or column. A malformed record reads as zeros.
- *Where it shows:* `/leaderboard` gets a second counter row: live outside forecasters (by text · on the web),
  testers and reviewers excluded, and "Blind Replay demos: N completed · M answers", with a line saying demos are
  never counted as live outside forecasters. The existing counters and the "Players so far" line are unchanged.
  `GET /admin/export/evidence` gains `replay_stats` and a definition. `/status` (the page) gains a "Blind Replay
  demos" section.
- *Not in `/status.json`:* `tests/test_status_page.py` pins that document's exact key set, and tests are not
  changed to fit a patch. The counter is on the page and in the evidence export only.
- *Handoff:* the summary card's primary button is "Now call today's live weather →" (`/live`); "Play again" is the
  secondary. With `LINQ_PHONE_NUMBER` set (and the text panel not hidden by the line check) one line offers texting
  PLAY, built from the same `text_panel` values as the play-by-text panel. Existing CSS classes only, so no
  stylesheet change and no cache-bust.
- *Changelog:* the dark-mode toggle (c00b6ec, 59e3e2e) and this patch are recorded as two more changes under the
  existing "Platform v3" entry in `data/changelog.yaml`, not as a new version: the tests pin Platform v3 as the
  newest entry and as the `/version` label, and no new tag was cut.
**Why:** honest usage evidence needs the demo runs visible but never mixed with outside players (USR-2), and the
replay's job is to lead people into the live round.
**Consequences:** `last_played_at` on `/status` is printed as raw UTC on a page whose other times are Eastern. The
counter has no per-day breakdown and cannot tell repeat visitors apart.
