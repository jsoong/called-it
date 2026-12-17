```markdown
# Called It — Build Spec for Claude Code

Version 1.4 · Thu Dec 17, 2026 · Owner: Jason Soong · Implementer: Claude Code (Opus 5.5) driven by `autopilot/`

This file is the **how**. `docs/REQUIREMENTS.md` (gitignored, synced into worktrees) is the **what and why**
(IDs such as `CORE-2`, `LINQ-4`, `NFR-3` refer to it). Your task card is in §12.

---

## 0. Read me first (every session)

1. **Source of truth, in order:** `docs/REQUIREMENTS.md` (product rules) → this SPEC (design) → reality (live API
   responses and vendor docs). If an external API differs from this SPEC, follow reality, keep the requirement's
   behavior, and record a `D-###` entry in `docs/DECISIONS.md`. Never silently change product behavior.
2. **You run headless under the autopilot.** Nobody answers questions mid-run. If something only Jason can provide is
   missing (a key, a brief, a decision with real consequences), finish everything you can, then end with
   `RESULT: BLOCKED <exactly what Jason must do>`.
3. **Deadline context.** Submission closes Sun Dec 20 07:59 UTC; feature freeze Sat Dec 19 20:00 ET. Prefer the
   simplest design that meets the requirement. Don't build Tier/COULD items your card doesn't ask for.
4. **Read before you write:** this §0–§3, your card in §12 and the sections it references, the newest entries of
   `docs/PROGRESS.md`, `docs/DECISIONS.md`, the relevant `docs/api-notes/*.md`, and `git log --oneline -15`.

---

## 1. Product in one screen

**Retell line:** *"The text game where you forecast today's weather against weather models and open-weight AI—and it
texts you back with who got it right."*

**Hook (30 s):** Text our number, or play on the web with no login, to call live US temperatures in 30 seconds. You
see the morning forecast; the NBM-centered baseline, 82 physics simulations and open-weight AI picks stay hidden
until you lock. Then you see who's ahead, and you're scored automatically when the official NWS reading comes in.

**Surfaces (one backend):**
- **Web** (no login): default landing = 45-second **Blind Replay** of already-settled days; **Live round**; scorecards;
  leaderboard; `/proof`, `/about`, `/changelog`, `/status`.
- **iMessage/SMS via Linq**: inbound-first opt-in (`PLAY`), blind questions, instant reveal, settlement text.

**Questions:**

| Code | What | Settles from | Built in |
|---|---|---|---|
| `D1` | NYC Central Park (`KNYC`) daily high ≥ T °F? | NWS daily climate report (CLI) via IEM | T07/T09 |
| `D2` | Chicago Midway (`KMDW`) daily high ≥ T °F? | CLI via IEM | T07/T09 |
| `H1` | `KNYC` temperature ≥ T °F at 9 AM / 3 PM / 9 PM ET (lock 2 h before) | routine hourly METAR T-group | T15 |
| `S0` | Shadow `KNYC` daily high (tester-only) to prove live settlement | CLI via IEM | T09 |

**Hidden until the player locks:** NBM-centered baseline probability, raw "N of 82 sims", each Nebius model's
probability, crowd average. **Shown before locking:** city, station, target, threshold T, the NBM point forecast and
its run time (and, for `H1`, the latest routine observation).

**Non-goals:** trading or wagering language (`bet`, `odds`, `wager` are banned), logins, PNG scorecards, group-chat
leagues, prediction-market APIs, code copied from earlier projects (`Basis`, `Pretest`, anything pre-Dec 17).

---

## 2. Fixed decisions

| Area | Decision |
|---|---|
| Language / runtime | Python 3.12 (`.python-version`). Local dev may be 3.12 or 3.13 on Windows. |
| Web | FastAPI, Jinja2 templates, HTMX for partial updates, Tailwind via CDN, no JS build step. |
| DB | SQLAlchemy 2.x. SQLite for local dev and tests; **Postgres on Railway** (`DATABASE_URL`, psycopg 3). Normalize `postgres://` → `postgresql+psycopg://`. Use a `UTCDateTime(TypeDecorator)` wrapping `DateTime(timezone=True)` in `app/db.py` on every ORM timestamp column so both SQLite and Postgres always return UTC-aware `datetime` objects (never naive vs aware `TypeError`). |
| Migrations | `create_all()` + a `schema_version` table with ordered, idempotent migration functions in `app/db.py`, **plus a startup schema-drift check** (`sqlalchemy.inspect(engine)`) that refuses to boot if any ORM column is missing from the live DB. No Alembic. |
| Jobs | APScheduler 3.x `AsyncIOScheduler` in the web process, **one leader** via a DB lease row (§8.2). |
| HTTP | `httpx` (async) with explicit timeouts (connect 5 s, read 20 s), 2 retries with backoff on 5xx/timeouts. |
| Config | `pydantic-settings`; `.env` loaded in dev; env vars on Railway. |
| Tests | `pytest`, `pytest-timeout`, `respx` (httpx mocking), `time-machine` for clocks. **No network in default tests**; network tests are marked `live`. |
| Lint | `ruff` with `select = ["E9", "F"]` (syntax + pyflakes only). |
| Time | `zoneinfo` + `tzdata` (needed on Windows). Never naive datetimes. |
| QR | `segno` (pure Python, SVG). |
| YAML | `PyYAML` for `data/changelog.yaml`. |
| Host | Railway Hobby: one service, **1 replica, 1 worker**, GitHub auto-deploy of `main`, Postgres plugin. |
| Units | °F for everything shown; probabilities are floats in [0, 1], stored **unclipped**; shown as whole percents. |
| Version endpoint | `/version` → `{"sha": <commit>, "version": <last tag or "dev">, "started_at": ...}`; SHA from `RAILWAY_GIT_COMMIT_SHA`, else `RENDER_GIT_COMMIT`, `SOURCE_VERSION`, `GIT_SHA`, else `"unknown"`. The autopilot verifies deploys with it. |

### 2.1 Repository layout (target)

```
app/
  main.py              create_app(), lifespan (db init, scheduler start), routers
  config.py            Settings (all env vars in §8.5)
  db.py                engine, session, UTCDateTime, init_db/migrations + schema-drift check, lease helpers
  models.py            ORM models (§4)
  timeutil.py          UTC/local helpers, local-noon, next-local-midnight, ET formatting
  stations.py          station registry (§5.1) — coordinates verified in T01
  core/                pure functions, no I/O
    reference.py       §5.3 (Normal form: T02; ensemble members: T02B)   thresholds.py §5.4   parser.py §5.5
    scoring.py §5.8
  data/                adapters (I/O): http.py, openmeteo.py, iem.py, nws.py, awc.py, acis.py, raw_store.py
  services/            game logic using DB + core: slate.py, play.py (lock/reveal), settlement.py, notify.py,
                       leaderboard.py, models_llm.py (Nebius), replay.py, evidence.py
  channels/
    web.py             web routes
    linq/              client.py, webhooks.py, bot.py, messages.py
  jobs/                scheduler.py (leader lease, registry), tasks.py (job functions)
  ops/                 alerts.py, status.py
  admin.py             admin routes (bearer ADMIN_TOKEN)
  templates/  static/
data/
  replay/              blind_replay_v1.json (T03), blind_replay_v2.json (T19)
  changelog.yaml       public changelog source (PROG-1)
  benchmark/           (T20, optional)
scripts/               spike_weather.py, spike_linq.py, build_replay_v1.py, build_replay_v2.py,
                       check_invariants.py, acceptance.py, smoke_concurrency.py, replay_all.py
tests/                 unit + integration tests; tests/fixtures/<source>/*.json (recorded in spikes)
docs/                  REQUIREMENTS.md (Jason's, gitignored, read-only), ARCHITECTURE.md, PROGRESS.md, DECISIONS.md,
                       BACKLOG.md, SPIKE_REPORT.md, api-notes/*.md, BUILD_LOG.md (autopilot-owned),
                       briefs/ (Jason's, gitignored), SUBMISSION.md (T23)
feedback/              Jason's notes (gitignored): peer-notes.md, user-feedback.md
autopilot/             the runner (read-only for you)
.claude/settings.json  worktree settings for Claude Code (read-only for you)
Procfile  railway.json  .python-version  pyproject.toml  requirements.txt  requirements-dev.txt  .env.example

```

---

## 3. Architecture

```
            ┌──────────── jobs (leader only) ────────────┐
            │ refresh_forecasts  roll_slate  refresh_models│
            │ settle_daily  settle_h1  flush_held  alerts  │
            └──────┬───────────────┬──────────────┬────────┘
                   │               │              │
   Open-Meteo/IEM/NWS adapters  Nebius client   IEM CLI / NWS obs
   (raw payload persisted)      (logged calls)  (raw persisted)
                   │               │              │
                   ▼               ▼              ▼
   ForecastSnapshot ──► Question ◄── ModelSnapshot     Settlement ──► Score
                          ▲   ▲
        services/play.py  │   │  services/settlement.py, leaderboard.py
         (open slate, lock, reveal — one implementation for all channels)
                ▲                     ▲
         channels/web.py        channels/linq/bot.py ◄── webhooks.py (verify, dedupe, queue)
```

Rules:
- **Channels never compute game numbers.** They call `services/play.py`, which returns channel-agnostic dataclasses
  (`Prompt`, `LockResult`, `Reveal`, `NextStep`, `Scorecard`). Web and SMS only render them.
- **Core is pure.** `app/core/*` has no I/O, no DB, no clock reads (pass `now` in). That's where the math is tested.
- **Every number traces to stored data.** Reveals and scores read stored snapshots and settlements, never live API
  calls (NFR-7, CORE-5).
- **Fail closed.** No question without a verified station, fresh forecast snapshot and a valid threshold; no score
  without an official reading; no model pick without valid JSON (NFR-2).

---

## 4. Data model

All tables have `id` (int PK) and `created_at` (`UTCDateTime`) unless noted. Names are suggestions; keep the meaning.

| Table | Key columns |
|---|---|
| `players` | `channel` (`web`/`sms`), `web_token` (unique, nullable), `linq_chat_id` (unique, nullable), `phone_hash` (sha256(salt+E.164), nullable), `nickname`, `source_tag`, `is_tester` (bool), `status` (`active`/`stopped`/`capped`), `consent_at`, `stopped_at`, `active_question_id`, `prompt_snapshot_id`, `last_seen_at`, `chat_health` |
| `questions` | `code` (`D1`/`D2`/`H1`/`S0`), `kind` (`daily_high`/`hourly_temp`), `station`, `target_date` (local date), `target_time_utc` (H1 only), `threshold_f` (int), `band` (`low`/`mid`/`high`), `opens_at`, `lock_deadline`, `status` (`open`/`closed`/`settled`/`void`), `is_shadow`, `continuity` (0.5 for daily highs, 0 for H1) |
| `forecast_snapshots` | `question_id`, `version` (1, 2, …), `nbm_run_utc` (nullable: "latest (fetched HH:MMZ)"), `nbm_fetched_at`, `nbm_value_f`, `nbm_argmax_local` (daily), `ens_families` (`ECMWF+GEFS`/`GEFS`/`ECMWF`/`NONE`), `ens_cycles` (json: family → cycle UTC or null), `ens_fetched_at`, `members_used` (`82`/`51`/`31`/`0`), `p_ref`, `p_raw`, `k_raw`, `m_raw`, `sigma_a`, `sigma_floor`, `inter_model_gap_f`, `obs_time_utc`/`obs_temp_f` (H1), `input_hash`, raw payload ids |
| `model_snapshots` | `question_id`, `model_id`, `input_hash`, `p` (nullable = "no forecast"), `model_ts`, `latency_ms`, `tokens_in/out`, `cost_usd`, `raw_response`, `prompt_hash` |
| `forecasts` | `player_id`, `question_id` (**unique pair**: first answer locks), `p`, `locked_at` (`lock_ts`, §5.6), `channel`, `origin` (`player` default; `admin_shadow` for tester forecasts on shadow questions, §5.1), `prompt_snapshot_id` (nullable: snapshot shown at prompt, for audit & drift note), `snapshot_id` (latest snapshot at `lock_ts`, used for reveal and scoring), `model_snapshot_ids` (json), `crowd_p_at_lock`, `crowd_n_at_lock` |
| `settlements` | `question_id` (unique), `observed_f`, `outcome` (0/1), `source` (`iem_cli`/`acis`/`nws_metar`/`awc_metar`), `product_id`, `product_ts_utc`, `raw_payload_id`, `settled_at`, `void_reason` |
| `scores` | `forecast_id` (unique), `brier`, `brier_ref`, `brier_raw`, `edge` (= `brier_ref − brier`), `brier_models` (json) |
| `raw_payloads` | `source`, `url`, `params_hash`, `fetched_at`, `http_status`, `body` (text/JSON), `bytes` (DATA-5) |
| `webhook_events` | `webhook_id` (unique), `event_type`, `received_at`, `status` (`pending`/`done`/`error`), `payload` (sanitized: phone numbers replaced by hashes), `error`, `processed_at` |
| `message_log` | `player_id`, `direction` (`in`/`out`), `kind` (`consent`/`question`/`reveal`/`next`/`settlement`/`help`/…), `question_code`, `idempotency_key` (outbound; unique), `linq_message_id`, `status` (`sent`/`held`/`failed`), `sent_at`, `latency_ms`, `ok`, `error` (no message bodies with phone numbers) |
| `job_runs` | `job`, `started_at`, `finished_at`, `ok`, `error`, `consecutive_failures` |
| `leases` | `name` (PK), `holder`, `expires_at` |
| `feedback` | `player_id`, `channel`, `text`, `created_at`, `consent_to_quote` (bool, default false) |
| `app_kv` | `key` (PK), `value` (json) — e.g. Linq webhook subscription id/secret, alert state |

Indexes: `forecasts(question_id)`, `questions(status, code)`, `model_snapshots(question_id, model_id, model_ts)`,
`forecast_snapshots(question_id, version)`, `message_log(sent_at)`.

---

## 5. Algorithms

### 5.1 Stations, time and the slate

| Station | Name | Time zone | CLI product | σ_floor daily (°F) | Used for |
|---|---|---|---|---|---|
| `KNYC` | Central Park, New York | America/New_York | CLINYC | 2.5 | D1, H1, S0 |
| `KMDW` | Chicago Midway | America/Chicago | CLIMDW | 2.5 | D2 |
| `KMIA` | Miami | America/New_York | CLIMIA | 1.6 | benchmark only |
| `KLAX` | Los Angeles | America/Los_Angeles | CLILAX | 2.0 | benchmark only |

`σ_floor` for `H1` = 1.5 °F. These are **priors** (document as such; refit after the event). Coordinates come from
`https://api.weather.gov/stations/<ID>` (verified in T01) and live in `app/stations.py` with a comment citing the date.

**Climate day:** the CLI daily high covers local standard time midnight→midnight (December = local time).

**Rolling daily questions (CORE-1, D1/D2).** For each station at any moment exactly one daily question is `open`:
- target = local **today** if `now_local < 12:00` **and** the NBM hourly maximum for today occurs at or after
  12:00 local (cold-front guard); otherwise local **tomorrow**.
- `lock_deadline` = 12:00 local on the target date. When it passes, the question becomes `closed` and the next one
  opens. If the cold-front guard trips for an open "today" question, close it immediately.
- Opening requires: verified station, **usable forecast inputs** (§5.2 "Freshness and fallback": a usable NBM
  anchor and at least one usable ensemble family) and at least one valid T (§5.4). Otherwise don't open; log why;
  the live round shows a paused notice (OPS-4).

**H1 (T15).** Targets 09:00, 15:00, 21:00 America/New_York at `KNYC`; `lock_deadline` = target − 2 h. The open H1 is
the next target whose deadline is in the future; it opens as soon as the previous one locks.

**S0.** Admin-seeded (`POST /admin/seed-shadow?station=KNYC&date=YYYY-MM-DD[&tester_p=0.6]`, idempotent): a
`daily_high` question with `is_shadow=True`, threshold = round(NBM daily max for that date if available, else 40),
status `closed`, **always accompanied by a valid `forecast_snapshots` row** (using live NBM/ensembles if available,
else Normal fallback anchored at `threshold` with `σ_floor`, `ens_families="NONE"`, `members_used=0` so scoring never
fails when S0 is seeded late in the day). It exists to prove the live settlement path before the first real
settlement (early Saturday):
- `tester_p` also adds one forecast for the built-in tester player `autopilot-tester` (channel `web`,
  `is_tester=True`, `origin=admin_shadow`), linked to S0's snapshot, so Friday's settlement exercises scoring too.
- `POST /admin/shadow/attach-testers?date=YYYY-MM-DD&p=0.6` adds the same kind of forecast for every tester player
  who has none on that date's shadow question (e.g. Jason after texting `PLAY <JUDGE_KEYWORD>`); **if that shadow
  question is already `settled`, it immediately computes and writes the corresponding `scores` row** so
  `POST /admin/settlements/{question_id}/resend?force=1` can send the formatted settlement text cleanly (honoring
  quiet hours, §5.7).
- `origin=admin_shadow` forecasts may exist only on shadow questions and are the **only** forecasts allowed after a
  question's lock. Shadow questions are never shown to players and are excluded from every leaderboard row, crowd
  number, evidence export and outside-player count.

**Round order shown to a player:** H1 (if open, v3+), D1, D2. A player's "round" is the open questions they haven't
locked. One question at a time.

### 5.2 Forecast inputs (DATA-1)

- **NBM anchor:** Open-Meteo forecast API, `models=ncep_nbm_conus` (explicit; fallback `gfs_seamless`, **never**
  `best_match`), `hourly=temperature_2m`, `temperature_unit=fahrenheit`, `timezone=<station tz>`, station lat/lon,
  `forecast_days=3`. Daily anchor `x̂` = max of hourly values within the local target date; `argmax` = its local hour.
  H1 anchor = the hourly value at the target hour.
- **NBM run time:** read from Open-Meteo's model metadata (expected `https://api.open-meteo.com/data/ncep_nbm_conus/static/meta.json`,
  field like `last_run_initialisation_time`; T01 verifies the exact source). Show it as "run 06Z".
- **Ensembles (DATA-2):** Open-Meteo ensemble API, ECMWF IFS 0.25° (51 members) + NOAA GEFS 0.25° (31 members) =
  82 members (model names/column names verified in T01; fallback GEFS alone = 31). Members are often 3-hourly:
  for daily highs take the max over the target date's available steps; for H1 interpolate linearly between the
  bracketing steps. Cache per station per model **cycle**; never call per user; never use `past_days` for replays.
- **Observations (H1):** latest **routine** METAR at `KNYC` (see §5.7) shown to humans and models alike.
- Persist every raw payload (`raw_payloads`) with its fetch time. Replays and benchmarks run from stored data only.
- **Freshness and fallback (NFR-2, OPS-4).** Track two ages per source: *fetch age* (time since our last successful
  fetch) and *run age* (model run/cycle time, when known — from the model's `static/meta.json` if T01 finds one).
  - **NBM** is usable when its last successful fetch is ≤ 3 h old and its hourly series covers the target. The run
    time is display-only: if `meta.json` fails or stops advancing, store `nbm_run_utc=NULL`, display
    `"latest (fetched HH:MMZ)"` (using `nbm_fetched_at`), and keep going — never pause because of the metadata
    endpoint.
  - **Each ensemble family (ECMWF, GEFS)** is usable when its last successful fetch is ≤ 6 h old, it has at least
    90% of its members (≥ 46 of 51, ≥ 28 of 31), and its cycle, when known, is ≤ 24 h old. ECMWF runs often arrive
    late; that's what the fallback is for.
  - Both families usable → 82 members. One usable → that family alone (GEFS M = 31, the fallback DATA-2 names; or
    ECMWF M = 51), labeled in the reveal (`19 of 31 sims (GEFS only)`), recorded in `ens_families`, and alerted once
    per fallback episode (OPS-3). Neither usable, or no usable NBM → don't open or refresh questions (paused notice).
    Questions already open keep their last snapshot; reveals always use the latest stored snapshot at `lock_ts`.

### 5.3 Reference distribution (DATA-2) — `app/core/reference.py`

Inputs: members `x^(E)` (ECMWF, size 51) and `x^(G)` (GEFS, size 31), anchor `x̂`, floor `σ_floor`, threshold `T`,
continuity `c` (0.5 for daily highs, 0 for H1).

1. Per-model demeaning: `a^(E)_i = x^(E)_i − mean(x^(E))`, `a^(G)_j = x^(G)_j − mean(x^(G))`. Pool `a = [a^(E), a^(G)]`
   (each member weight 1/M, M = 82). `σ_a` = population SD of `a` (ddof = 0).
2. Recenter + spread floor: `x̃_m = x̂ + (max(σ_a, σ_floor) / σ_a) · a_m`.
3. `P_ref(X ≥ T) = (1/M) Σ 1[x̃_m ≥ T − c]`.
4. If `σ_a < 1e-9` or members are missing: Normal fallback `P_ref = 1 − Φ((T − c − x̂) / σ_floor)`.
   With one usable family (§5.2), steps 1–3 and 5 run on that family alone (M = 31 or 51).
5. Raw count (display + its own leaderboard row): `k_raw = Σ 1[x_m ≥ T − c]` over the untouched raw members,
   `P_raw = k_raw / M`. Shown as "61 of 82 sims (74%)". Also record `inter_model_gap = mean(x^(E)) − mean(x^(G))`.
6. Blind Replay v1 uses the Normal form with `x̂` = the NBM MOS (`NBS`) daytime max (no members, no raw line).

Build split: the Normal form (steps 4 and 6) and the continuity correction are T02 (Blind Replay v1 needs them);
the member math (steps 1–3, 5) is T02B. Tests must include: a **bimodal** case (ECMWF around 40 °F, GEFS around
46 °F → pooled anomalies centered on 0, so `P_ref` is centered on `x̂`, not on the clump midpoint), spread-floor
scaling, `σ_a = 0`, the continuity correction, GEFS-only (M = 31), ECMWF-only (M = 51), and `P_raw` counts.

### 5.4 Thresholds (CORE-2) — `app/core/thresholds.py`

- Candidates: integers `T ∈ [⌊x̂⌋ − 2, ⌈x̂⌉ + 3]` (H1 the same around the hourly anchor).
- Valid: `0.15 ≤ P_ref(T) ≤ 0.85`.
- Band per question: `band = ["mid", "high", "low"][(date.toordinal() + slot) % 3]`, `slot`: D1 = 0, D2 = 1,
  H1 = 2 + index of the target hour (0/1/2). Targets: low 0.30, mid 0.50, high 0.70.
- Pick the valid `T` minimizing `|P_ref(T) − target|`; ties → lower `T`. No valid `T` → no question (log + alert).
- `T` is fixed when the question opens; later snapshots recompute `P_ref(T)` for the same `T`.

### 5.5 Probability parser (CORE-3) — `app/core/parser.py`, regex only, zero LLM

`parse_probability(text) -> Parsed(value: float | None, reason: str)`:
- Special phrases (case-insensitive, checked first): `50/50`, `50-50`, `fifty fifty`, `coin flip`, `coinflip`,
  `toss up` → 0.50.
- Bare `yes`/`no`/`y`/`n` → `None` with reason `yes_no`.
- Extract all numeric tokens `(-?(?:\d+(?:\.\d+)?|\.\d+))` with optional trailing unit/suffix:
  - **Ignore temperature tokens** immediately followed by `°[FC]?` or `[FC]\b` (case-insensitive, e.g. `45F`,
    `42°F`, `38.5°F` — prevents mis-locking a quoted temperature from the prompt while keeping `"70for sure"` →
    `0.70`).
  - If there is a **unique** remaining token followed by `%`, `pct`, or `percent`, pick that token (even if other
    unmarked numbers appear in the text).
  - Otherwise, if **more than one** candidate number remains (no unique `%` token), return `None` with reason
    `ambiguous` (ask once rather than permanently locking the wrong number).
  - If zero candidate numbers remain, return `None` (`no_number`).
- Validate and convert the selected token:
  - Negative (`< 0`) or `> 100` → `None` (`out_of_range`).
  - Followed by `%`, `pct`, or `percent`: always interpret as a percent (`val / 100`, e.g. `0.5%` → 0.005, `65%` →
    0.65, `100%` → 1.0).
  - Otherwise, if the token contains a decimal point **and** `val <= 1.0`: interpret as a fraction (`.65` → 0.65,
    `0.65` → 0.65, `1.0` → 1.0, `0.0` → 0.0, `.5` → 0.50, `0.9` → 0.90).
  - Otherwise, interpret as a percent: `0`–`100` → `/ 100` (`65` → 0.65, `65.5` → 0.655, `1` → 0.01, `100` → 1.0,
    `99.9` → 0.999).
- Must pass this 30-case table plus `"45F? I'd say 30" → 0.30`, `"45°F? I'd say 30%" → 0.30`, `"70for sure" → 0.70`,
  and `"0.5%" → 0.005` (and property test: every integer 0–100 → n/100):

| Input | Value | | Input | Value |
|---|---|---|---|---|
| `65` | 0.65 | | `I think 70, maybe 75` | None (ambiguous) |
| `65%` | 0.65 | | `100` | 1.00 |
| `.65` | 0.65 | | `0` | 0.00 |
| `0.65` | 0.65 | | `1` | 0.01 |
| `65 feels warmer` | 0.65 | | `1.0` | 1.00 |
| `50/50` | 0.50 | | `65.5` | 0.655 |
| `coin flip` | 0.50 | | `  42 %  ` | 0.42 |
| `65 percent` | 0.65 | | `yes` | None (yes_no) |
| `PLAY` | None | | `no` | None (yes_no) |
| `150` | None | | `-5` | None |
| `lol` | None | | `` (empty) | None |
| `30pct` | 0.30 | | `Toss up` | 0.50 |
| `9` | 0.09 | | `0.9` | 0.90 |
| `fifty fifty` | 0.50 | | `100%` | 1.00 |
| `99.9` | 0.999 | | `.5` | 0.50 |

### 5.6 Lock and reveal (CORE-4, CORE-5) — `app/services/play.py`

- **Prompt** (before lock): city, station, target ("today's high" / "Fri 3 PM"), `T`, NBM value + run (and H1
  latest routine obs). Record `prompt_snapshot_id` (`players.prompt_snapshot_id` for SMS; hidden form field for web,
  validated to belong to the question) for auditability and drift disclosure.
- **`lock_ts` definition:** the UTC time the player's answer **reached the app** — `webhook_events.received_at` on
  SMS (never the later async worker/sweep time), and HTTP request receipt time on web.
- **Lock:** first valid answer per (player, question) wins (unique constraint); no edits. Enforce
  `lock_ts <= question.lock_deadline` (accepting a pre-deadline queued SMS webhook even if `roll_slate` just flipped
  status to `closed`, as long as the question is not `settled` or `void`); after `lock_deadline`, refuse with a
  friendly "closed" message and the next question. **Bind `forecasts.snapshot_id` to the latest stored
  `forecast_snapshots` row for that question with `created_at <= lock_ts`** (matching `REQUIREMENTS.md` `SCORE-1` so
  late SMS replies cannot free-roll a stale prompt baseline and so Baseline, Raw sims, and Nebius AI all align to the
  same `lock_ts`). Also store `prompt_snapshot_id` on `forecasts`.
- **Reveal** (≤ 5 s p95, no LLM, all numbers aligned to `lock_ts` from storage):
  - You: `p`
  - Baseline (NBM-centered): `P_ref` from `forecasts.snapshot_id` (at `lock_ts`) — this is the leaderboard zero
  - Raw sims: `k of M sims (P_raw)` from `forecasts.snapshot_id` (at `lock_ts`) — live questions only
  - AI: each Nebius model's latest snapshot with `model_ts ≤ lock_ts` for this question, with its time
    ("Llama 52% · Qwen 70% (06:20)"); a model with no valid snapshot shows "no forecast"
  - Crowd: mean `p` of locked non-tester forecasts, shown only when n ≥ 3 ("Crowd 61% (n=7)"; "prov." while n < 10)
  - Facts line: `"NBM 41°F, run 06Z · Central Park"` — and if `prompt_snapshot_id` had an NBM value differing by
    `≥ 1°F` from `snapshot_id`, note it concisely: `"NBM 44°F (was 41°F at prompt), run 12Z · Central Park"`
  - **No narrative text, ever.**
- **Next step:** the next question in the round, or "round complete" with when results arrive.
- **Blind invariant:** no route, page, JSON, `/proof` feed, leaderboard, SMS or log line visible to players exposes
  `P_ref`, `P_raw`, `k_raw`, model `p`s or crowd numbers for a question before (a) that player locked it or (b) it
  settled. Enforced in `services/play.py` (one function decides visibility) and tested by scanning every route.

### 5.7 Settlement (CORE-6, DATA-3, DATA-6) — `app/services/settlement.py`

**Daily highs (D1, D2, S0):**
- IEM `https://mesonet.agron.iastate.edu/json/cli.py?station=<ID>&year=<YYYY>` (whole year; cache 15 min/station).
- Find the row whose `valid` date = target date. The row's `product` starts with `YYYYMMDDHHMM` in UTC. Settle only
  if `product_ts_utc ≥ next local midnight after the target date` (the final CLI, not the afternoon preliminary one).
  Value = the integer `high` (°F); missing → wait.
- Outcome `y = 1[high ≥ T]`.
- Poll every 15 min starting 01:00 local the next day. If not settled 6 h after the expected time (~01:15 local),
  try NOAA ACIS `StnData` (`maxt`) as a labeled fallback and alert (OPS-3).

**H1:**
- NWS `https://api.weather.gov/stations/KNYC/observations?start=…&end=…` with a `User-Agent` containing contact info
  (`NWS_USER_AGENT`). Window `[target − 30 min, target + 5 min]`.
- Use **routine** reports only (raw text starts with `METAR`, not `SPECI`) that contain a T-group: temperature,
  usually followed by dew point (`T00561017`), sometimes alone when the dew point is missing (`T0056`). Parse with
  `\bT([01])(\d{3})(?:[01]\d{3})?\b`; temperature °C = sign × ddd / 10 (sign 1 = negative); °F = °C × 9/5 + 32
  (keep the decimal). Test both forms, negative temperatures, and a report without a T-group.
- Pick the routine report closest to the target time. None on NWS → try `aviationweather.gov` METAR JSON.
- Poll every 5 min after the target time. **If neither source has a valid routine T-group METAR yet and
  `now < target + 90 min`, keep waiting** (do not void early on NWS ingest lag). Only once `now >= target + 90 min`
  with still no valid routine report, **void** `H1` cleanly for everyone (no scores). `y = 1[temp_f ≥ T]` (no
  continuity correction).

**After settling:** write `settlements`, score every locked forecast (§5.8), mark the question `settled`, and hand
SMS players their scorecard via the notifier interface (`services/notify.py` → Linq in T12; no-op before).
**Quiet hours:** settlement texts that come due between 23:00 and 07:30 ET (`SMS_QUIET_HOURS`, default
`23:00-07:30`, America/New_York) are held (`message_log.status=held`) and sent once quiet hours end at 07:30 ET by
the `flush_held_messages` job (§8.1). Daily highs settle around 01:15–06:00 ET, so this keeps 1 AM texts off friends'
phones; the web scorecard updates at once.

### 5.8 Scoring and leaderboard (SCORE-1, SCORE-2) — `app/core/scoring.py`, `app/services/leaderboard.py`

- Per forecast: `BS = (p − y)²`; `BS_ref` from `forecast.snapshot_id`'s `P_ref` (at `lock_ts`); `BS_raw` from its
  `P_raw` (at `lock_ts`); `BS_model[i]` from the model snapshots used at lock. **Edge = BS_ref − BS** (positive =
  beat the baseline).
- Player rank: mean edge (desc), ties → more settled forecasts; column 2 = mean Brier; **Provisional** until
  N ≥ 10 settled forecasts.
- Non-human rows (per settled question, using the last snapshot before `lock_deadline`): **Baseline** (edge 0.000),
  **Raw 82 sims**, each **Nebius model**, **Crowd** (questions with n ≥ 3). Shadow questions excluded.
- Cohorts: outside players vs testers (`is_tester`); every outside total excludes testers (USR-2).

### 5.9 Nebius model snapshots (MOD-1…MOD-6) — `app/services/models_llm.py`

- OpenAI-compatible client at `NEBIUS_BASE_URL` (`https://api.tokenfactory.nebius.com/v1/`). Model IDs come from
  `GET /v1/models` (T08 picks ≥ 2 open-weight models from **different families**, public release before
  2026-12-01; IDs and display names in config/env `NEBIUS_MODELS`).
- Prompt = exactly the facts players see. Template (daily):
```
  You are forecasting a weather outcome. Answer with a probability only.
  Station: KNYC (Central Park, New York). Quantity: the official NWS daily high temperature (°F) for Fri Dec 18, 2026 (local standard time day).
  Morning NBM forecast of the daily high: 41°F (NBM run 2026-12-18T06Z).
  Question: what is the probability that the official daily high is at least 42°F?
  Reply with JSON only: {"probability": <number between 0 and 1>}
  ```
  H1 adds: `Latest routine observation: 38.5°F at 13:51 ET.` and asks about the temperature at the target time.
- `temperature=0`, small `max_tokens` (raise only if a model needs room to reason), JSON response format when the
  model supports it. Parse strictly: a single number in [0, 1]. One retry on malformed output, then store
  `p = None` ("no forecast"). Never invent a value.
- **Input-hash gate:** `input_hash = sha256(canonical JSON of {question_id, threshold, kind, station, target,
  nbm_run_utc, nbm_value_f, obs_time, obs_temp})`. `refresh_models` runs both on its 20-min schedule **and
  immediately at the end of `refresh_forecasts` whenever a new forecast snapshot is written**, calling Nebius only
  when the hash for (question, model) changed. **Zero LLM calls on any user request path.**
- Log every call (model_id, prompt_hash, raw response, latency, tokens, cost estimate, UTC time) in `model_snapshots`.
  Daily spend cap `NEBIUS_DAILY_SPEND_LIMIT_USD` (skip + log when reached).

### 5.10 Blind Replay (WEB-2) — `app/services/replay.py`

- v1 (T03/T04): `data/replay/blind_replay_v1.json`, 3 items from settled Dec 14–16 `KNYC`/`KMDW` highs, sourced from
  IEM NBS MOS (point-in-time: the latest NBS run issued ≥ 6 h before 13:00 UTC on the target date) + IEM CLI; badge
  "Dec 14–16 settled NWS highs; NBM MOS". Normal reference (§5.3 step 6). **No raw-sims line.**
- Item JSON: `id`, `station`, `city`, `nbm_f`, `nbm_run_label`, `threshold_f`, `p_ref`, `sigma_floor`,
  `observed_high_f`, `outcome`, `date` (hidden until answered), `cli_product`, `sources` (URLs).
- Flow: shows city, station, NBM forecast, `T` **before** the answer; date, baseline, outcome hidden until answered.
  Answer → reveal (you vs baseline, observed high, outcome, Brier for both, edge) → next. After 3: summary.
  Stateless; fresh state on reload; served from the static JSON. Target: a stranger finishes in < 45 s.
- v3 (T19): `blind_replay_v2.json` adds frozen, settled **Friday live rounds**: the as-issued snapshot (baseline,
  real raw sims `k of M` with the family label) **and each Nebius model's pick** (the last model snapshot before the
  question's lock, with its time). The replay reveal then shows the raw-sims and AI lines too. Same flow.

---

## 6. Surfaces

### 6.1 Web routes

| Route | What |
|---|---|
| `GET /` | Blind Replay (default landing): retell line, hook, REPLAY banner, item card, 0–100 input (slider + number + 10/30/50/70/90 buttons), Lock |
| `POST /replay/answer` | HTMX: reveal partial for one item + next item / summary |
| `GET /live` | Live round (LIVE banner): next unanswered open question for this browser; nickname field; paused notice when degraded |
| `POST /live/answer` | Lock + reveal + next (HTMX) |
| `GET /me` | Returning visitor: locked forecasts, settled scorecards (WEB-3) |
| `POST /me/nickname` | Optional nickname (≤ 24 chars, profanity-light filter, no phone/email patterns) |
| `GET /leaderboard` | Leaderboard (T18) with Provisional badges and cohort counters |
| `GET /proof` | Linq craft list, anonymized live SMS feed (T18), Nebius model IDs, call counts, latency, one sample request/response (MOD-5) |
| `GET /about` | What's real vs precomputed vs mocked; data sources + attribution (Open-Meteo CC BY 4.0 link; NOAA/NWS/IEM); stations; math summary (incl. why H1 has no continuity correction: daily highs are whole °F, so `≥ T` is scored as `≥ T − 0.5` on the continuous forecast, while H1 settles on the 0.1 °C METAR reading in decimal °F and compares `≥ T` directly); AI tools disclosure |
| `GET /changelog` | Renders `data/changelog.yaml`, newest first, with tag links |
| `GET /status` | Last success per data source and job, Linq expiry, contact count `X / 70` (25 reserved), daily Open-Meteo calls, Nebius spend (OPS-2) |
| `GET /benchmark` | Only if T20 ships; otherwise "In progress" |
| `GET /healthz`, `GET /version` | Health JSON (runs `SELECT 1` on internal DB, never external APIs); version JSON (§2) |
| `GET /qr.svg` | QR for `sms:<LINQ_PHONE_NUMBER>&body=PLAY` |
| `POST /webhooks/linq` | Linq webhooks (§6.2) |

Web identity: random 128-bit `ci_player` cookie (HttpOnly, SameSite=Lax, Secure in prod, 30 days) → `players.web_token`.
Every page: ≥ 16 px body text, projector-legible contrast, no empty states (seed text explains what's coming),
nav to `/`, `/live`, `/leaderboard`, `/proof`, `/about`, `/changelog`. A "Play by text" panel (WEB-4) shows the
number, `PLAY`, an `sms:` link and the QR — hidden when `LINQ_PHONE_NUMBER` is unset.

### 6.2 Linq bot (LINQ-1…LINQ-10)

**Transport (verify everything in T11 and pin it in `docs/api-notes/linq.md`).** Docs: start from the index
`https://docs.linqapp.com/channel/imessage/llms.txt` and fetch only the per-page `.md` links you need (sending
messages, typing, reactions, webhook subscriptions, webhook events/signatures); don't pull `llms-full.txt` in one go
(a single huge fetch gets truncated). Partner API V3 at `https://api.linqapp.com/api/partner/v3`, bearer
`LINQ_API_KEY`. Needed: send a message (`POST /v3/messages` or `POST /v3/chats/{chatId}/messages`, confirmed in T11);
start/stop typing (`POST`/`DELETE /chats/{chatId}/typing`, iMessage 1:1 only); send a tapback/reaction to a message;
send a message with an effect (confetti); share the contact card; create/list webhook subscriptions. **Payload
version:** the docs' example pins it in the subscription's target URL query string, so subscribe
`{PUBLIC_BASE_URL}/webhooks/linq?version=2026-02-03` (T11 confirms); the route accepts and ignores the query parameter.
**Idempotency:** every outbound message send carries a deterministic `idempotency_key` inside the **message body**
(`message.idempotency_key`, not an HTTP header, max 255 chars; T11 confirms V3 exact placement), stored in
`message_log.idempotency_key`; a retry reuses its key, so a timeout-then-retry or a redelivered webhook can't text
someone twice. Use strictly alphanumeric, hyphen, and underscore characters (`/^[a-zA-Z0-9_-]+$/` — **no colons**):
every reply to an inbound message is `in-{inbound_message_id}-{n}` (`n` = 1..3: consent+question, reveal, next,
keyword replies, the WEB link); proactive sends are `settle-{question}-{player}` (settlement text, incl. confetti)
and `card-{player}` (contact card, T17). A new inbound gets new keys, so a player who texts again still gets answers.

**Webhook endpoint `POST /webhooks/linq`:**
1. Read the **raw body**. Verify the signature exactly as the docs specify (expected: Standard Webhooks —
   `webhook-id`, `webhook-timestamp`, `webhook-signature` = space-separated `v1,<base64>`; HMAC-SHA256 over
   `"{id}.{timestamp}.{raw_body}"` with the base64-decoded secret after stripping `whsec_`; constant-time compare;
   reject timestamps > 5 min old). The secret comes from `LINQ_WEBHOOK_SECRET`, else from `app_kv` (stored when the
   app created the subscription). Bad/missing signature → 401.
2. Dedupe on `webhook-id` (unique insert into `webhook_events`); duplicates → 200 immediately.
3. Store the sanitized payload as `pending` with `received_at` (used as `lock_ts`, §5.6), return **200 in < 1 s**,
   process asynchronously (in-process worker + a 1-minute sweep for leftover `pending` rows after restarts). Processing
   is idempotent (also dedupe on message id).

**Inbound message handling (1:1 chats):**
- `data.chat.is_group == true` → reply once (GROUP copy), then stay silent in that chat (LINQ-10).
- Record `data.chat.health_status.status`; don't send to unhealthy chats. On send: HTTP 403 → mark the chat
  unhealthy and stop; 429 → honor `Retry-After`.
- Keywords (case-insensitive, first word): `STOP`/`UNSUBSCRIBE` → STOP copy once, `status=stopped`, then silence
  (only `PLAY`/`START` re-subscribes). `PLAY`/`START` [`<TAG>`] → join/resume with `source_tag`. `PLAY <JUDGE_KEYWORD>`
  (from env `JUDGE_KEYWORD`, default `JUDGE` for local dev/tests; set a private value in Railway) → join, bypass the
  cap, `is_tester = True`. `HELP`, `SCORE`, `RULES`, `WEB` (sends the URL as its own message), `FEEDBACK <text>`
  (stores feedback, thanks them).
- A first message from an unknown number (anything) = onboarding: CONSENT + first question in **one** message, with
  **no link and no effect** (LINQ-5).
- Public cap: 70 non-tester players (`PUBLIC_PLAYER_CAP`); #71+ get CAPPED copy (no link) and `status=capped`;
  `WEB` still works for them.
- Otherwise parse a probability (§5.5) for the player's active question:
  valid → lock at `lock_ts = webhook_events.received_at` → **typing indicator immediately** → **tapback ("like") on
  their message** → Msg 1 REVEAL → Msg 2 NEXT. Invalid (incl. `ambiguous` or `yes_no`) → ASK_NUMBER once per question
  (then stay quiet until a valid number or keyword).
- Limits: plain text only (no markdown), ≤ 6 lines per message, ≤ 3 messages per inbound, < 30 messages / 60 s per
  chat (enforced in `messages.py` / client), `link` parts alone in their message.
- Settlement texts (from §5.7) go to every SMS player with a locked forecast on that question, once per player
  per question, outside quiet hours (held ones go out at 07:30 ET via `flush_held_messages`).

**Copy templates** (`app/channels/linq/messages.py`; keep the wording, fill the braces; plain ASCII where possible):

  ```
CONSENT+Q (first outbound; no link):
Called It: call today's weather vs weather models + open AI. We store your chat ID and answers to score you. Text STOP anytime.
{city} high {day_label}: will it reach {T}°F or more?
Morning NBM forecast: {nbm}°F ({run_label})
Reply with a chance from 0 to 100.

QUESTION:
{city} high {day_label}: {T}°F or more?
Morning NBM forecast: {nbm}°F ({run_label})
Reply 0-100.

QUESTION (H1):
NYC (Central Park) at {target_label}: {T}°F or more?
NBM: {nbm}°F for that hour ({run_label}) · Latest obs: {obs}°F at {obs_time}
Reply 0-100. Locks at {lock_label}.

REVEAL (Msg 1, <= 6 lines):
Locked: you {p}%
Baseline: {p_ref}%
Raw sims: {k} of {m} ({p_raw}%){ (GEFS only)}
AI: {model_a} {pa}% · {model_b} {pb}% ({model_time})
Crowd: {crowd}% (n={n})        <- only when n >= 3
NBM {nbm}°F{ (was {prompt_nbm}°F at prompt)}, {run_label} · {station_label}

NEXT (Msg 2, <= 4 lines):  the next QUESTION, or
Round done. Results text after the official NWS reading ({eta_label}). Text SCORE anytime.

SETTLEMENT:
Settled: {city} high {date_label} = {obs}°F (NWS) -> {YES|NO}
You {p}% · Brier {bs} · Edge {edge:+.3f}
Baseline {p_ref}% · Sims {p_raw}% · {model_a} {pa}% · {model_b} {pb}%
Rank {rank} of {n_players}{ (provisional)}
What would make you play tomorrow? Reply FEEDBACK + your idea.   <- after a player's first settlement only

ASK_NUMBER: Reply with one chance from 0 to 100 (like 65%). Yes/no or multiple numbers won't lock.
CLOSED: That one closed at {lock_label}. Here's the next:
HELP: Called It: reply a number 0-100 to answer. SCORE = your stats. RULES = scoring. WEB = play on the web. STOP = quit.
RULES: You give a % chance. Brier score = (chance - outcome)^2, lower is better. Edge = baseline's Brier minus yours. Your first answer locks. Hidden numbers show after you lock. Official NWS readings settle it.
STOP: You're unsubscribed from Called It. No more texts.
GROUP: Called It works 1-on-1 so forecasts stay blind. Text this number directly to play.
CAPPED: Called It's text line is full right now. Reply WEB to play the same live round on the web.
WEB (own message): {PUBLIC_BASE_URL}/live
FEEDBACK: Thanks, noted.
```
Effects/typing render on iMessage (blue bubbles) only and fall back cleanly on SMS — say so in the README (LINQ-6).

### 6.3 Admin (bearer `ADMIN_TOKEN`; 401 otherwise; never linked publicly)

`POST /admin/seed-shadow?station=&date=[&tester_p=]` (idempotent; §5.1) · `POST /admin/shadow/attach-testers?date=&p=`
(§5.1, scores immediately if already settled) · `POST /admin/linq/ensure-webhook` (create or verify the subscription
for `{PUBLIC_BASE_URL}/webhooks/linq?version=2026-02-03`; persist returned `signing_secret` immediately to `app_kv`
since Linq returns it only at creation; if an existing subscription has no stored secret and `LINQ_WEBHOOK_SECRET` is
unset, return `{"warning": "missing_secret", ...}`; idempotent) ·
`POST /admin/questions/{id}/rebuild` · `POST /admin/settlements/{question_id}/resend` (reuses `settle-{question}-{player}`
so a resend reaches only players who haven't had the text; `?force=1` re-sends to tester players only, with a fresh
key `settle-{question}-{player}-r{n}`) ·
`POST /admin/players/{id}/tester?value=true` · `GET /admin/export/evidence` (USR-4: aggregates only, zero phone
numbers) · `POST /admin/alerts/test` · `GET /admin/shadow` (S0: id, status, settlement, scored tester forecasts).

---

## 7. External APIs (verify in T01/T03/T08/T11; record in `docs/api-notes/<source>.md` + fixtures)

| Source | Endpoint (expected) | Used for | Notes |
|---|---|---|---|
| Open-Meteo forecast | `GET https://api.open-meteo.com/v1/forecast` (`models=ncep_nbm_conus`) | NBM anchor | CC BY 4.0 attribution; free tier ~10k weighted calls/day: cache per run |
| Open-Meteo model meta | `GET https://api.open-meteo.com/data/<model>/static/meta.json` | NBM run time | verify path/field; never pause if frozen |
| Open-Meteo ensemble | `GET https://ensemble-api.open-meteo.com/v1/ensemble` (ECMWF IFS 0.25°, GEFS 0.25°) | 82 members | verify model names, member column names, step size, weighting |
| IEM CLI | `GET https://mesonet.agron.iastate.edu/json/cli.py?station=KNYC&year=2026` | settlement | `product` UTC prefix; cache 15 min |
| IEM NBS MOS | IEM MOS JSON for `model=NBS` (verify URL: `/api/1/mos.json` or `/mos.py`) | Blind Replay v1, benchmark | `n_x` daytime max; run times |
| NWS observations | `GET https://api.weather.gov/stations/KNYC/observations` | H1 obs + settlement | `User-Agent` required; `properties.rawMessage` |
| AviationWeather | `GET https://aviationweather.gov/api/data/metar?ids=KNYC&format=json&hours=3` | H1 fallback | verify |
| NOAA ACIS | `https://data.rcc-acis.org/StnData` (`sid`, `sdate`, `edate`, `elems=maxt`) | CLI fallback, benchmark | verify |
| Nebius Token Factory | `https://api.tokenfactory.nebius.com/v1/` (`/models`, `/chat/completions`) | MOD-* | OpenAI-compatible; JSON mode support varies by model |
| Linq Partner API V3 | `https://api.linqapp.com/api/partner/v3` | LINQ-* | docs index `https://docs.linqapp.com/channel/imessage/llms.txt` → per-page `.md` links |

Rules: one shared `httpx.AsyncClient`; timeouts; retries only on 5xx/timeouts; persist raw payloads; fixtures are
trimmed to what tests need (each < 300 KB) and contain no secrets or phone numbers; vendor docs may be cached for
reading under `.cache/` (gitignored) but are **not committed**; write our own notes in `docs/api-notes/`.

---

## 8. Ops and deploy

### 8.1 Jobs (`app/jobs/tasks.py`)

| Job | Every | Does |
|---|---|---|
| `lease_heartbeat` | 30 s | acquire/renew the leader lease (TTL 90 s) |
| `refresh_forecasts` | 20 min | per active station: new NBM run? new ensemble cycle? → fetch (cached), persist raw, write new snapshots for open questions, and immediately trigger `refresh_models` for any question receiving a new snapshot |
| `roll_slate` | 5 min | close past-deadline questions, open the next per §5.1 |
| `refresh_models` | 20 min (+ after new snapshot) | input-hash-gated Nebius calls (T08) |
| `settle_daily` | 15 min | §5.7 daily (from 01:00 local next day) |
| `settle_h1` | 5 min | §5.7 H1 (T15; void only after `target + 90 min`) |
| `flush_held_messages` | 5 min | outside `SMS_QUIET_HOURS`, dispatch any `message_log.status='held'` settlement texts using their stored `idempotency_key` (T09/T12) |
| `process_webhooks` | 60 s + on arrival | leftover `pending` webhook events |
| `alerts_check` | 5 min | 2 consecutive failures of any job → alert (T16) |
| `nudge` | daily 09:30 ET | LINQ-7 (Tier 3; only if a card asks) |

Every job: leader-only, wrapped in a `job_runs` row, exceptions caught and recorded, never crashes the process.

### 8.2 Leader lease
`leases(name='scheduler')`: `UPDATE … SET holder=:me, expires_at=now+90s WHERE name='scheduler' AND (holder=:me OR
expires_at < now)`; insert if missing. Only the holder runs jobs. This keeps Railway's overlapping deploys from
double-running jobs or double-sending texts.

### 8.3 Alerts (OPS-3, T16)
`ALERT_WEBHOOK_URL` (Discord/Slack/ntfy formats like the autopilot's). ≤ 10-line message: job, error, consecutive
failures, link to `/status`. Rate-limit to once per job per hour.

### 8.4 Degraded mode (OPS-4)
Per §5.2 "Freshness and fallback": one late or broken ensemble family → keep playing on the other (labeled, alerted);
no usable NBM, or neither family usable, or a source down → don't open/refresh questions; `/live` shows "Live round
paused while we wait for fresh forecast data" (cut-able banner, but the refusal itself stays). A frozen model
metadata endpoint is never a reason to pause. Blind Replay keeps working; never invent numbers.

### 8.5 Environment variables (`.env.example` is the list; keep it in sync)

`APP_ENV`, `PUBLIC_BASE_URL`, `DATABASE_URL`, `ADMIN_TOKEN`, `PHONE_HASH_SALT`, `NWS_USER_AGENT`,
`LINQ_API_KEY`, `LINQ_API_BASE`, `LINQ_PHONE_NUMBER`, `LINQ_WEBHOOK_SECRET` (optional), `LINQ_SANDBOX_EXPIRES_AT`,
`JUDGE_KEYWORD` (default `JUDGE`; set private value on Railway), `NEBIUS_API_KEY`, `NEBIUS_BASE_URL`,
`NEBIUS_MODELS` (comma list `id|Display Name`), `NEBIUS_DAILY_SPEND_LIMIT_USD`, `ALERT_WEBHOOK_URL`,
`PUBLIC_PLAYER_CAP` (70), `SMS_QUIET_HOURS` (`23:00-07:30`, ET), `GITHUB_REPO_URL`. Railway sets `PORT`,
`RAILWAY_GIT_COMMIT_SHA`.

### 8.6 Railway
`Procfile`: `web: uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1`. `railway.json`: start command as
above, `healthcheckPath: /healthz`, 1 replica, restart on failure. Startup runs `init_db()` (migrations +
schema-drift check—refuses to boot if any ORM column is missing in Postgres so Railway keeps the old container
serving); the scheduler starts in the FastAPI lifespan. `GET /healthz` runs `SELECT 1` on the internal DB and must
not depend on external APIs.

---

## 9. Invariants (test them; they map to NFRs)

| # | Invariant | Req |
|---|---|---|
| I1 | Blind until lock (§5.6) on every surface | CORE-4 |
| I2 | Fail closed: no question/score/model pick without valid inputs | NFR-2, OPS-4 |
| I3 | No LLM in parse, settlement, scoring or reveal paths | CORE-3, MOD-2 |
| I4 | No phone numbers or raw chat IDs on public pages, exports, logs shown to users | NFR-4 |
| I5 | Forecasting language only; zero `bet`/`odds`/`wager` in user-facing copy | NFR-5 |
| I6 | Point in time: reveals and scores align Baseline, Raw sims, and AI all to the latest stored snapshots at `lock_ts` (`ts ≤ lock_ts`, where `lock_ts` = webhook `received_at` on SMS / request time on web), disclosing if NBM moved ≥ 1°F since prompt | CORE-5, SCORE-1, MOD-2 |
| I7 | Settlement only from official readings with the timestamp rules in §5.7 | CORE-6 |
| I8 | Secrets only in env; never logged, printed, committed | OPS-5 |
| I9 | `STOP` honored immediately and permanently (until PLAY/START) | G10 |
| I10 | Inbound-first: no code path messages a number that never texted us | LINQ-2 |
| I11 | SMS limits: plain text, ≤ 6 lines, ≤ 3 msgs/inbound, first outbound link-free | LINQ-5 |
| I12 | Every displayed number traces to a stored snapshot/settlement/raw payload | NFR-7 |
| I13 | `LIVE`/`REPLAY` banner on every play screen; precomputed items labeled in 5–8 words | NFR-3 |
| I14 | Open-Meteo CC BY 4.0 + NOAA/NWS/IEM attribution on `/about` and README | G11, NFR-6 |
| I15 | No forecast is created after its question's lock, except `origin=admin_shadow` on shadow questions; shadow questions and their forecasts never reach players, leaderboards, crowd numbers or evidence | CORE-4, USR-2 |
| I16 | Every outbound Linq send has a deterministic idempotency key (`/^[a-zA-Z0-9_-]+$/`, in the message body); retries reuse it; settlement texts go once per player per question and respect quiet hours | LINQ-5, G10 |

`scripts/check_invariants.py` (T00, extended in T22) scans:
- user-facing files (`app/templates/**`, `app/channels/linq/messages.py`, `data/changelog.yaml`, `README.md`) for
  banned words with word boundaries: `\b(bet|bets|betting|odds|wager|wagers|wagering)\b` (so "better" is fine);
- tracked files for **actual secret values with leading boundaries** so ordinary slugs like
  `task-t07-live-slate-questions` never false-trigger:
  `(?<![A-Za-z0-9_-])whsec_[A-Za-z0-9+/=]{16,}`, `(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{20,}`,
  `\bBearer [A-Za-z0-9._-]{30,}`, `-----BEGIN [A-Z ]*PRIVATE KEY-----`, skipping `.env.example`, `autopilot/`,
  `SPEC.md`, `CLAUDE.md`, `docs/REQUIREMENTS.md`, and `scripts/check_invariants.py` itself (tests should construct
  dummy secret strings programmatically rather than embedding literal tokens);
- `app/templates/**`, `data/**`, and `tests/fixtures/**` for phone-number patterns **requiring `+1` or explicit
  separators** (`\+1\d{10}` and `(?<!\d)(?:\+?1[-.\s])?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)`) — **never bare
  10-digit numbers**, which false-trigger on Unix timestamps like `1766000000` in weather fixtures.
Exit 1 with findings (file:line). Ruff and the scans must exclude `autopilot/` (runner code the agent can't edit).
**After T00 the checker is frozen:** only T22 may change it, and only to add checks. The autopilot enforces this (and
every other protected path in §13) by diffing each branch against `main` before the gates.

---

## 10. Testing

- `pytest -q -m "not live"` runs offline in < 2 min. Network tests use `@pytest.mark.live` (run by hand).
- Fixtures under `tests/fixtures/<source>/` come from the spikes (real payloads, trimmed, sanitized).
- Use FastAPI `TestClient`; never start a server in the background; never sleep for real (inject clocks).
- Required suites by the end: parser table (30 cases + temperature/percent/word-boundary edge cases) + property;
  reference/threshold math; scoring; `UTCDateTime` tz-awareness on SQLite + startup schema-drift check; IEM CLI
  `product` timestamp rule; METAR T-group parsing + `target + 90 min` void deadline; rollover and cold-front guard;
  `lock_ts` deadline rule (queued pre-deadline webhook accepted even after `roll_slate`) + lock-time snapshot
  alignment + NBM-drift disclosure; blind invariant (scan all routes and SMS builders); webhook signature (valid,
  bad, stale, duplicate); STOP/judge-bypass/cap/group; message limits; settlement end-to-end on fixtures (incl. S0
  with fallback snapshot, tester forecast scored, post-settlement `attach-testers` scored, and excluded from boards);
  model input-hash gating and "no forecast"; ensemble family fallback (ECMWF late → GEFS-only, labeled; both late →
  paused; frozen meta.json → still open); Linq hyphenated idempotency keys in message body reused on retry;
  settlement texts held in quiet hours and flushed at 07:30 ET.
- `scripts/acceptance.py --base-url <url>` (T22) checks the live site (no secrets needed).

---

## 11. Docs, changelog, commits

- **`docs/PROGRESS.md`** — append one entry per task (newest last):
```
  ## T07 Live slate — 2026-12-17 15:40 ET
  - Built: …
  - Decisions: D-007 …
  - Verified: pytest 84 passed; manual: …
  - Not done / follow-ups: … (also in BACKLOG.md)
  ```
- **`docs/DECISIONS.md`** — `## D-### <title> (T0x)` with Context / Decision / Consequence. Any deviation from
  this SPEC or REQUIREMENTS goes here.
- **`docs/ARCHITECTURE.md`** — keep the module map and data flow current.
- **`docs/api-notes/<source>.md`** — verified endpoints, params, fields, quirks, limits, attribution.
- **`README.md`** — what it is, try it, how it works, real vs precomputed vs mocked, data sources and attribution,
  station map, the math (per-model demeaning, σ priors), tests, AI tools used (Claude Code + Opus 5.5 via the
  autopilot; runtime Nebius models), "all application code written from Dec 17, 2026 in this repo (initial commit was
  spec + autopilot runner only)", changelog link, known limits.
- **`data/changelog.yaml`** (rendered at `/changelog`, PROG-1):
  ```yaml
  - version: v2
    date: "2026-12-18 10:40 ET"
    title: "Live round on web and by text"
    tag_url: "<GITHUB_REPO_URL>/tree/v2"
    changes:
      - what: "Reveal now shows the forecast run time next to the NBM value"
        source: "peer note PN-1"          # peer note PN-n | outside user UF-n (consented) | own test
        evidence: "before: 3/5 testers asked which run; after: 0/4"
  ```
  Only milestone cards (T04, T14, T19, T21, T23) add entries. Every change names its source.
- **`docs/BUILD_LOG.md`** is written by the autopilot at each merge. Don't edit it.
- **Commits:** small and often on your branch, conventional style with the task id: `feat(T07): open rolling D1/D2
  questions`. Never `--amend` after a merge from main, never rebase, never push.

---

## 12. Task cards

Each card: **Goal**, **Do**, **Done when** (acceptance), **Fallback** where an input can be missing. The default gates
(pytest, ruff, `scripts/check_invariants.py`) always run; extra gates are listed in `autopilot/tasks.toml`.

### T00 — Bootstrap a deployable skeleton (low)
**Goal:** a FastAPI app Railway can deploy, plus the test/lint/invariant harness and docs skeleton.
**Do:**
- `pyproject.toml` (ruff `select=["E9","F"]`, `extend-exclude=["autopilot", ".claude", ".autopilot"]`; pytest `testpaths=["tests"]`, `pythonpath=["."]`, `markers=["live: needs network"]`, `addopts='-q -m "not live"'`, `timeout=60`), `requirements.txt` (fastapi, uvicorn[standard], jinja2, sqlalchemy>=2, psycopg[binary], httpx, pydantic-settings, apscheduler>=3.10,<4, python-multipart, pyyaml, segno, tzdata), `requirements-dev.txt` (pytest, pytest-timeout, respx, ruff, time-machine).
- `app/main.py` `create_app()`; `/healthz` (runs `SELECT 1` on the DB), `/version` (§2); base template with nav, banner slot, footer attribution; placeholder `/`, `/about`, `/changelog`, `/proof` pages that look intentional (no empty states).
- `app/config.py` with every §8.5 variable (optional ones default to `None`); `app/db.py` engine/session (SQLite default `sqlite:///./local.db`).
- `Procfile`, `railway.json`, `.python-version` (`3.12`); keep `.env.example` in sync (it exists; extend, don't drop keys).
- `scripts/check_invariants.py` (§9: banned words; boundary-anchored secret scan that does NOT match inside slugs like
  `task-t07-live-slate-questions`; phone scan on `app/templates/**`, `data/**`, `tests/fixtures/**` using
  `+1`/separator patterns — **never bare 10-digit numbers**) + its test (verifying both `task-t07-live-slate-questions`
  and `1766000000` pass cleanly, while real secret shapes and `+15551234567` fail) — write all of §9's scans now: after
  T00 only T22 may change it. `tests/test_health.py` (`/healthz`, `/version` picks `RAILWAY_GIT_COMMIT_SHA`).
- `.claude/settings.json` already exists (worktree settings for Claude Code); leave it alone.
- `docs/ARCHITECTURE.md`, `docs/PROGRESS.md`, `docs/DECISIONS.md`, `docs/BACKLOG.md`, `README.md` skeleton (status: building), `data/changelog.yaml` (empty list).
**Done when:** gates pass; `uvicorn app.main:app` starts locally; `/version` returns the env SHA.

### T01 — Spike: verify weather APIs, record fixtures (medium; WebFetch/WebSearch allowed)
**Goal:** later tasks code against reality. Runs right after v1 ships (v1 doesn't need it); T03 already verified
IEM NBS and IEM CLI — extend its `docs/api-notes/iem.md` and fixtures instead of redoing them.
**Do:** `scripts/spike_weather.py` (re-runnable, network) that checks each weather row of §7 for `KNYC` and `KMDW`
and saves trimmed fixtures to `tests/fixtures/{openmeteo,iem,nws,awc,acis}/`:
(a) NBM forecast + the run-time source (and what happens when it lags the forecast); (b) ensemble API: exact model names for ECMWF IFS 0.25° and GEFS 0.25°,
member column names and counts (expect 51 + 31), time step, weighted call cost, and whether each family's cycle
time can be read (e.g. a per-model `static/meta.json`) — §5.2 "Freshness and fallback" needs it, and works without
it; (c) IEM CLI JSON for 2026 incl.
Dec 14–16 rows and the `product` format; (d) IEM NBS MOS for Dec 14–16 runs (`n_x` semantics, run times, which run
is ≥ 6 h before 13 UTC); (e) NWS observations: routine METAR with T-group present, `User-Agent` rule; (f) AWC METAR
JSON; (g) ACIS `StnData` maxt for Dec 2026; (h) station coordinates from `api.weather.gov/stations/<ID>`.
Write `docs/api-notes/<source>.md` for each and `docs/SPIKE_REPORT.md` (PASS/FAIL per item, decisions, surprises).
Record deviations as D-entries. `tests/test_fixtures.py` checks each fixture parses and has the keys later code uses.
**Done when:** fixtures + notes + report committed; any FAIL has a fallback decision recorded.

### T02 — Core math: Normal reference, thresholds, parser, scoring (medium)
**Goal:** the pure math Blind Replay v1 and every later task need, in `app/core/{reference,thresholds,parser,scoring}.py`.
**Do:** §5.3's Normal form (step 4, step 6) with the continuity correction `c` (0.5 daily, 0 for H1) and
`σ_floor`; §5.4 thresholds; §5.5 parser (incl. word-bounded temperature exclusion `°[FC]?|[FC]\b`, unique-`%`
preference, multi-number ambiguity rejection, `%` precedence over decimal fraction, and negative rejection); §5.8
per-forecast Brier/edge and leaderboard aggregation. Plain Python with `math.erf` for Φ. Leave the ensemble-member
functions to T02B, but shape `reference.py` so they slot in (one `p_ref(...)` entry point that takes members or none).
**Done when:** gates pass; tests: Normal `P_ref` against hand-computed values incl. `c`, §5.4 (valid range, band
cycling, fractional anchors 41.3/41.5/41.7, no-valid-T), the full 30-case §5.5 table + `"45F? I'd say 30"` +
`"45°F? I'd say 30%"` + `"70for sure"` + `"0.5%"` + property test, Brier/edge fixtures computed by hand, leaderboard
aggregation (provisional < 10, ties).

### T02B — Ensemble reference: per-model demeaning, floor, raw sims (high)
**Goal:** the member math of §5.3 (steps 1–3 and 5) in `app/core/reference.py`, behind T02's entry point.
**Do:** per-model demeaning, pooled `σ_a` (ddof = 0), recenter on `x̂` with the spread floor, `P_ref` over members,
untouched `k_raw`/`P_raw`, `inter_model_gap`, and single-family operation (GEFS M = 31 or ECMWF M = 51, §5.2).
**Done when:** gates pass; tests: the bimodal case, spread-floor scaling, `σ_a = 0` → Normal fallback, the continuity
correction on members, GEFS-only and ECMWF-only, `P_raw` counts, and agreement with T02's Normal form when the
members are a large normal sample.

### T03 — Blind Replay v1 data (medium; WebFetch allowed)
**Goal:** `data/replay/blind_replay_v1.json` (3 items) + `docs/replay_v1_handcheck.md`.
**Do:** first verify the two sources yourself (T01 runs after v1): IEM NBS MOS for the Dec 14–16 runs (URL per §7,
`n_x` semantics, run times) and IEM CLI JSON (Dec 14–16 rows, `product` format). Save trimmed fixtures to
`tests/fixtures/iem/` and notes to `docs/api-notes/iem.md`. Then `scripts/build_replay_v1.py` builds from those
fixtures (network optional), using T02's Normal reference and thresholds: for the 6 city-days
(`KNYC`, `KMDW` × Dec 14/15/16) compute `x̂` from the point-in-time NBS run (§5.10), pick `T` per §5.4 with the
Normal reference, keep 3 items that are valid in [0.15, 0.85], cover low/mid/high bands, and include both cities.
`--check` mode validates the JSON offline (schema, recomputes `p_ref`, outcome vs CLI fixture) and is the task's
extra gate. The hand-check doc lists, per item, the raw NBS row, CLI row, URLs and arithmetic so Jason can verify 3
rows by eye.
**Fallback:** if IEM `NBS` MOS is unreachable or lacks Dec 14–16 runs, fall back to Open-Meteo Single Runs (`00Z`)
for Dec 14–16, label the badge honestly (`"Dec 14–16 settled NWS highs; Open-Meteo 00Z"`), and record a `D-###` entry
in `docs/DECISIONS.md`.
**Done when:** `--check` passes; doc committed.

### T04 — Blind Replay UI + about/changelog (medium) → tag v1
**Goal:** Level 1 "Ship it": the public URL opens straight into the 45-second Blind Replay (WEB-1, WEB-2, WEB-5).
**Do:** routes/templates per §6.1 and §5.10. REPLAY banner and "Dec 14–16 settled NWS highs; NBM MOS" badge.
`/about` per §6.1 (real vs precomputed, attribution, AI tools). `/changelog` renders the YAML. Add the **v1** entry
(source: own test). Mobile + projector legible.
**Done when:** tests: `GET /` contains "Blind Replay" and item 1's city; the pre-answer HTML contains no item's
date, outcome, observed high or `p_ref` (blind test); answering returns the reveal with both Brier scores; summary
after 3; reload resets. The autopilot tags v1 and checks the live page.

### T05 — Database, migrations, scheduler with leader lease (medium)
**Goal:** the persistence and job backbone (§4, §8.1, §8.2).
**Do:** `UTCDateTime(TypeDecorator)` in `app/db.py` wrapping `DateTime(timezone=True)` (normalizes writes to UTC and
attaches `timezone.utc` on read so SQLite and Postgres return identical UTC-aware `datetime` objects); all §4 models
using `UTCDateTime`; `init_db()` + `schema_version` migrations + **startup schema-drift check** using
`sqlalchemy.inspect(engine)` that raises `RuntimeError` if any ORM table/column is missing from the live DB (so a
bad deploy fails Railway's startup/healthcheck rather than crashing live traffic on Postgres); session helpers;
`raw_store` writing `raw_payloads`; lease + `AsyncIOScheduler` started in the lifespan (disabled in tests via
setting); job registry with `job_runs` bookkeeping and exception capture; admin auth dependency; `/healthz` running
`SELECT 1`; minimal `/status` JSON (jobs + last success); SQLite in tests, Postgres URL normalization;
`players.phone_hash` helper using `PHONE_HASH_SALT`.
**Done when:** tests for `UTCDateTime` returning `tzinfo == timezone.utc` on SQLite, migrations (idempotent twice),
schema-drift check (dropping/omitting a column makes `init_db()` raise), lease (two holders → one wins; expiry
takeover), job wrapper (failure recorded, process survives), `/healthz` DB check, admin 401/200.

### T06 — Weather adapters + snapshots (high)
**Goal:** production adapters for every §7 weather source, using T01's notes and fixtures.
**Do:** `app/data/*` per §2.1 with caching rules from §5.2/§5.7 (per run/cycle; IEM 15 min), raw payload persistence,
parsing to typed dataclasses: `NbmForecast(run_utc, hourly_local, daily_max(date), argmax_hour(date), value_at(dt))`,
`Ensemble(cycle_utc, members: dict[model, list[series]])` with `daily_max_members(date)` and `members_at(dt)`
(linear interpolation), `CliRow(valid, high, product_id, product_ts_utc)` + `is_final_for(date, tz)`,
`NbsRun(...)`, `Metar(obs_time_utc, raw, is_routine, temp_f_tenths)` + `parse_tgroup`, ACIS `maxt`.
Weighted Open-Meteo call counter persisted daily (`app_kv`). Live smoke tests (`@pytest.mark.live`) for each source.
Track freshness per §5.2: last successful fetch time per source and per ensemble family, member counts per family,
and each family's cycle time when it can be read; expose `usable_inputs(station, target)` → NBM + the usable families.
**Done when:** offline tests on fixtures cover every parser incl. the CLI final-product rule (afternoon preliminary
rejected; after-midnight accepted), T-group edge cases (temperature + dew point, temperature only, negative temps,
missing T-group, SPECI ignored) and the freshness rules (stale ECMWF → GEFS only; both stale → unusable; meta.json
frozen → still usable with `"latest (fetched HH:MMZ)"`).

### T07 — Live slate: questions, snapshots, lock + reveal (high)
**Goal:** the shared game engine (CORE-1, -2, -4, -5) used by web and SMS.
**Do:** `services/slate.py` (§5.1 rolling D1/D2 with cold-front guard; snapshot refresh writing versioned
`forecast_snapshots` using §5.3/§5.4 with whichever ensemble families are usable (§5.2), recording `ens_families`;
fail-closed opening), jobs `refresh_forecasts` (triggering a `refresh_models` hook whenever a new snapshot is written;
no-op until T08) and `roll_slate`;
`services/play.py` (`open_round(player)`, `prompt(question, player)`, `lock(player, question, p, prompt_snapshot_id,
lock_ts)` enforcing `lock_ts <= question.lock_deadline`—even if `roll_slate` flipped status to `closed`, as long as
not `settled`/`void`—and binding `forecasts.snapshot_id` to the latest snapshot with `created_at <= lock_ts` while
storing `prompt_snapshot_id`, `reveal(forecast)` aligning Baseline/Raw/AI to `lock_ts` and noting `(was X°F at prompt)`
if NBM moved ≥ 1°F, `next_step(player)`, `visible_numbers(question, player)` — the **single** blind gate);
crowd stats; `POST /admin/seed-shadow` (S0 per §5.1, with fallback `forecast_snapshots` row; without `tester_p` — T09
adds it); `/admin/shadow`.
**Done when:** tests with frozen clocks + fixtures: rollover at local noon for both time zones, cold-front guard,
threshold band cycling, fail-closed (no usable NBM or no usable family → no question; one family → labeled
single-family snapshot), unique lock, `lock_ts <= lock_deadline` accepting a pre-deadline queued answer after status
flipped to `closed` and refusing post-deadline answers, lock-time snapshot alignment (including NBM moving between
prompt and lock → reveal scores against `lock_ts` snapshot and displays `(was X°F at prompt)`), crowd shown only at
n ≥ 3, and a **route-scanning blind test** (create an open question with snapshots/model snapshots, request every GET
route as a non-locked player, assert none of the hidden values appear in any formatting).

### T08 — Nebius open models (medium; WebFetch allowed) — needs `NEBIUS_API_KEY`
**Goal:** MOD-1…MOD-6 per §5.9.
**Do:** `GET /v1/models` → choose ≥ 2 open-weight models from different families (release dates before Dec 1, 2026;
check the model cards; record IDs, display names, release dates, prices in `docs/api-notes/nebius.md` and
`NEBIUS_MODELS` in `.env.example`); client with strict JSON parsing, `temperature=0`, one retry, "no forecast";
`refresh_models` job with the input-hash gate (scheduled every 20 min AND triggered from `refresh_forecasts` on new
snapshots); reveal integration (`model_ts ≤ lock_ts`); `/proof` data source (IDs, call counts, p50 latency, one
sample request/response). If `docs/briefs/nebius.md` exists, satisfy its proof checks.
**Fallback:** brief missing → follow §5.9 and REQUIREMENTS MOD-*; note it in PROGRESS.
**Done when:** offline tests with `respx` (valid, malformed → retry → no forecast, unchanged hash → no call); one
`live` test passes against Nebius; `docs/api-notes/nebius.md` committed.

### T09 — Settlement poller, scoring, leaderboard, S0 (high)
**Goal:** CORE-6, DATA-3/6, SCORE-1/2 for daily highs, plus the S0 proof.
**Do:** `services/settlement.py` (§5.7 daily + ACIS fallback), `settle_daily` job, scoring + `scores` rows (against
`forecast.snapshot_id` at `lock_ts`), `services/leaderboard.py` (§5.8 incl. baseline/raw/model/crowd rows, cohorts),
notifier interface (`services/notify.py`, no-op until T12) for settlement messages with quiet hours (§5.7: held, then
released by registered `flush_held_messages` job in §8.1), `/admin/settlements/{id}/resend`. S0 tester forecasts
(§5.1): `tester_p` on `seed-shadow` (ensuring a valid fallback `forecast_snapshots` row exists even if Dec 17 NBM is
gone), the `autopilot-tester` player, `POST /admin/shadow/attach-testers` (immediately writing a `scores` row if S0
is already `settled`), `origin=admin_shadow`, and their exclusion everywhere (I15). The autopilot seeds S0 after
deploy (`POST /admin/seed-shadow?station=KNYC&date=2026-12-17&tester_p=0.6`).
**Done when:** tests: preliminary CLI ignored, final CLI settles, missing `high` waits, outcome math, Brier/edge per
forecast, leaderboard ordering/provisional, shadow excluded (S0's tester forecast is scored—including fallback
snapshot case and post-settlement `attach-testers` case—but appears in no leaderboard row, crowd number or evidence
count), `admin_shadow` forecasts refused on non-shadow questions, quiet hours hold and `flush_held_messages` release,
ACIS fallback labeled; an end-to-end test (open → lock → settle on fixtures → scores → leaderboard).

### T10 — Web live round, scorecards, play-by-text panel (medium)
**Goal:** WEB-3, WEB-4 on top of `services/play.py`.
**Do:** `/live`, `POST /live/answer` (HTMX), `/me` scorecards, nickname, play-by-text panel + `/qr.svg`, LIVE banner,
paused notice (OPS-4), identical scoring to SMS (shared service). Wire nav.
**Done when:** tests: cookie identity, lock/reveal/next via web, scorecard after settlement (fixtures), blind test
still green, QR returns SVG, panel hidden without `LINQ_PHONE_NUMBER`.

### T11 — Spike: verify Linq V3 API (medium; WebFetch allowed) — needs `LINQ_API_KEY`
**Goal:** pin the exact Linq contract before T12 writes code.
**Do:** read the Linq docs from the index `https://docs.linqapp.com/channel/imessage/llms.txt`, fetching only the
per-page `.md` links you need (cache to `.cache/`, don't commit), and make **read-only** authenticated calls (e.g. list
phone numbers/chats/webhook subscriptions) to confirm auth. Write `docs/api-notes/linq.md`: base URL, auth, send
message (exact endpoint, body shape, parts, link parts, and `message.idempotency_key` placement/charset `/^[a-zA-Z0-9_-]+$/`
and repeated-key behavior), typing start/stop, reactions/tapbacks (values), effects (confetti name), contact card share,
webhook subscription create/list (confirm `?version=2026-02-03` on target URL, creation-only `signing_secret`, and events
to subscribe to), signature scheme (headers, signed content, secret format, tolerance), inbound payload fields
(`data.chat.id`, `data.chat.is_group`, `data.chat.health_status.status`, message id, text parts, sender handle), error
codes (403/429), rate limits, sandbox limits (100 contacts / 7 days). Save sanitized example payloads from the docs as
`tests/fixtures/linq/*.json` (zero phone numbers!). If `docs/briefs/linq.md` exists, list its proof checks in the notes.
**Never** send a message, create a subscription, or call anything with side effects in this task.
**Done when:** notes + fixtures committed; `scripts/spike_linq.py` re-runs the read-only checks.

### T12 — Linq bot (high)
**Goal:** LINQ-1…LINQ-5, LINQ-8…LINQ-10 and the floor half of LINQ-6 (typing + tapback), per §6.2 and T11's notes.
**Do:** `channels/linq/{client,webhooks,bot,messages}.py`; webhook verify/dedupe/200-fast/async + sweep (passing
`webhook_events.received_at` as `lock_ts` to `play.lock()`); keyword router; onboarding; caps +
`PLAY <JUDGE_KEYWORD>` (from env `JUDGE_KEYWORD`, default `JUDGE`); group guard; health/403/429 handling; message
builder enforcing limits; lock → typing → tapback → reveal (6-line template with the facts line) → next;
deterministic hyphenated `idempotency_key` inside the message body on every send (§6.2); settlement texts through the
notifier (quiet hours + `flush_held_messages`, §5.7); `POST /admin/linq/ensure-webhook` subscribing
`{PUBLIC_BASE_URL}/webhooks/linq?version=2026-02-03` and persisting creation-only `signing_secret` to `app_kv` (the
autopilot calls it after deploy); `/proof` craft list data. Sanitize stored payloads (hash phone numbers).
**Fallback:** if T11 found that webhook subscriptions can't be created through the API (dashboard only),
`ensure-webhook` returns 200 with `{"manual": true, "url": "<PUBLIC_BASE_URL>/webhooks/linq"}`; put the exact
dashboard steps (URL, events, payload version, where the signing secret goes: Railway `LINQ_WEBHOOK_SECRET`) at the
top of README "Linq setup" and in your final summary.
**Done when:** tests on fixtures: valid/bad/stale/duplicate signatures; STOP then silence; PLAY with tag; judge-keyword
bypass + tester flag; #71 capped + WEB link as its own message; group → exactly one reply; first outbound has no link;
each message ≤ 6 lines and ≤ 3 per inbound; typing + tapback calls happen before the reveal; unparseable/ambiguous →
one ASK_NUMBER; lock uses `webhook_events.received_at` as `lock_ts` and reveal numbers equal stored lock-time
snapshots; settlement text sent once per player per question; a retried send reuses its hyphenated `idempotency_key`
in the body; settlement texts due in quiet hours are held until 07:30 ET. No real messages are sent by tests (mock
the client).

### T13 — Independent review (high)
**Goal:** a fresh pair of eyes on the money paths before v2: blind invariant, lock/reveal point-in-time rules,
settlement timestamp rules, scoring, webhook security, privacy (I1–I16).
**Do:** read the code and tests against §5–§9 without trusting earlier PROGRESS claims. Write
`docs/reviews/R1.md` (findings with severity, file:line, how verified). Fix what you can safely fix now (with
tests); put the rest in BACKLOG with severity.
**Done when:** R1.md committed; any fix has a test; gates pass.

### T14 — v2: fixes from peer notes + changelog (medium) → tag v2
**Goal:** PROG-1/3 and gate G6 ("Ship 1 change"): at least one shipped change per peer note.
**Do:** read `feedback/peer-notes.md` (entries `## PN-n`). For each note ship the smallest fix that addresses it,
with a test where it makes sense. Add the **v2** changelog entry (one change per note, `source: "peer note PN-n"`,
before/after evidence; quote at most a short phrase). Also add own-test changes for the live round + text bot.
**Fallback (no notes by the deadline):** ship the two most valuable fixes from your own testing and from R1, cite
`source: "own test"`, and write in PROGRESS that peer notes were missing (Jason will add notes later).
**Done when:** changelog shows v2 with sourced entries; gates pass.

### T15 — H1 fixed-hour question (high)
**Goal:** CORE-1 (H1), DATA-3 (METAR), obs parity for humans and models, settlement every 5 min.
**Do:** per §5.1/§5.2/§5.7/§5.9: H1 slate (09:00/15:00/21:00 ET, lock −2 h), hourly anchor + interpolated members,
σ_floor 1.5, no continuity correction, latest routine obs shown in the prompt and included in the model input hash,
`settle_h1` job with AWC fallback and `target + 90 min` void deadline (never void earlier on NWS ingest lag), SMS +
web copy (QUESTION H1). H1 becomes the first question in a round when open. Add the "why H1 has no continuity
correction" note to `/about` and README (§6.1).
**Done when:** tests: target/lock times across the day boundary; routine vs SPECI; T-group with and without dew
point; closest report in window; waiting before `target + 90 min` vs voiding at/after `target + 90 min`; parity
(prompt facts == model prompt facts); end-to-end settle on fixtures.

### T16 — Ops: failure alerts + public /status (low)
**Goal:** OPS-3 and OPS-2.
**Do:** `ops/alerts.py` (2 consecutive failures → ≤ 10-line webhook post, hourly rate limit, `/admin/alerts/test`);
`/status` page (no login) per §6.1.
**Done when:** tests for alert triggering/rate limit and the status page contents.

### T17 — Linq craft: contact card + confetti (medium)
**Goal:** the Tier 1 half of LINQ-6.
**Do:** share the contact card after the first outbound in a new chat (as its own step, not in the first message);
confetti effect (plus optional threaded reply) on a settlement where the player beat the baseline **and** every AI
model; list both on `/proof` and in README with the iMessage-only note.
**Done when:** tests with the mocked client for both behaviors and their conditions.

### T18 — Leaderboard, /proof feed, share block (medium)
**Goal:** WEB-6, WEB-7, WEB-8, MOD-5/6 on the page.
**Do:** `/leaderboard` (§5.8 rows, Provisional badges, cohort counters that match the DB); `/proof` anonymized live
SMS feed (last 10 round trips: channel, question code, tapback ✓, reveal latency, time; **no** phone numbers and **no**
probabilities of open questions); model release dates and cost/call beside model names; 1-tap copy/share block after
replay and live rounds (no PII, no voting prompts).
**Fallback:** T08 not done → show models as "coming"; don't fake numbers.
**Done when:** tests incl. a blind scan of `/proof` and `/leaderboard` with open questions present.

### T19 — v3: rotate Friday rounds into Blind Replay (medium) → tag v3
**Goal:** WEB-2 (Sat AM rotation) and the v3 changelog entry.
**Do:** `scripts/build_replay_v2.py` exports settled, frozen Friday (Dec 18) D1/D2 live questions (with their
as-issued snapshots incl. raw sims and their family label, **and each Nebius model's pick** — the last model snapshot
before the lock, with its time) into `data/replay/blind_replay_v2.json` (pull from the production DB via the admin
export or a read-only admin JSON endpoint you add, e.g. `GET /admin/export/replay?date=2026-12-18`); the replay
serves v2 items first (raw-sims and AI lines shown for them), keeping v1 as fallback. Add the **v3** changelog entry
covering the shipped v3 work (H1, alerts, craft, leaderboard/proof) with sources.
**Fallback:** if Friday's questions aren't settled or reachable, keep v1 items, write the export path anyway, and
note it.
**Done when:** replay works with either file; v2 items reveal the baseline, raw sims and each model's pick (a
model with no pick shows "no forecast"); blind test still green; changelog v3; gates pass.

### T20 — Preliminary benchmark (medium; COULD; WebFetch allowed)
**Goal:** BENCH-1…BENCH-6 if there's slack (the autopilot cuts it otherwise).
**Do:** offline script → `data/benchmark/prelim_g16.json` + `/benchmark` tab; 2×2 design (No-Info vs Info-Parity ×
Nebius models vs ACIS climatology / statistical NWP baselines), point-in-time assertion in code
(`run_init + 6h ≤ eval_ts`), RPS over 2 °F bins, Brier, date-clustered bootstrap CIs (10,000 resamples) with the
G = 16 under-coverage caveat, model release dates, verified citations only. Publication gate (BENCH-5): 3 city-days
hand-verified in `data/reconciliation_audit.md`; otherwise the tab says "In progress".
**Done when:** JSON + tab + audit (or "In progress" state) committed; tests for the point-in-time assertion and RPS.

### T21 — v4: fix from outside-user feedback (medium)
**Goal:** PROG-3 (≥ 1 change tied to an outside user) + PROG-4 (one measured before/after metric).
**Do:** read `feedback/user-feedback.md` (entries `## UF-n`; only quote items marked as consented). Ship the most
valuable fix with a test; compute a before/after metric from the event log (e.g. parse-error rate, time to first
answer, completion rate) via a small script; add the change to the **v4** changelog entry (`source: "outside user
UF-n"`).
**Fallback (no feedback in time):** use the DB's real usage (parse failures, drop-offs) as the evidence source,
label it "usage data", and note it in PROGRESS.
**Done when:** fix + test + metric + changelog line; gates pass.

### T22 — Hardening (medium)
**Goal:** NFR audit before freeze.
**Do:** extend `scripts/check_invariants.py` (I4/I5/I8 + pages; you're the only task after T00 allowed to change it,
and only to add checks), finish the blind/privacy scans, `scripts/acceptance.py --base-url` (public pages load fast,
`/version`, banners present, blind API check, no phone patterns, webhook rejects unsigned, `/changelog` lists v1–v3),
`scripts/smoke_concurrency.py` (25 concurrent requests to `/` + `/replay/answer` and to `/webhooks/linq` with a mocked
client, locally), `scripts/replay_all.py` (rebuild every score from stored data, NFR-7), README sections complete (§11)
incl. the Q&A cheat sheet from REQUIREMENTS §10. If `docs/briefs/help-answers.md` exists, format user evidence exactly
as `/help` said (USR-6).
**Done when:** all scripts run; acceptance passes against `PUBLIC_BASE_URL` if reachable (else document); gates pass.

### T23 — Release v4: README, proof, submission draft (low) → tag v4
**Goal:** ready-to-submit materials.
**Do:** final README pass; `/proof` and `/about` complete; **v4** changelog entry; `docs/SUBMISSION.md` with:
title, retell line, hook, live URL, repo URL, how judges play (web path; text `PLAY <JUDGE_KEYWORD>` to the number —
placeholder Jason fills with his live private `JUDGE_KEYWORD` before pasting into the portal), Linq and Nebius proof
bullets (from the briefs), AI tools used, "built from scratch Dec 17 (initial commit was spec + autopilot runner only)"
statement with public libraries, outside-user evidence summary (from `/admin/export/evidence`; fill in numbers if
reachable, else placeholders Jason fills), the 60-second video script (REQUIREMENTS §10), and the 7-question Q&A
cheat sheet.
**Done when:** `/changelog` shows v4 live (the autopilot checks); gates pass.

---

## 13. Boundaries (what you never do)

- Never push, tag, merge into `main`, switch branches, rebase, delete branches, or manage worktrees — the autopilot does.
- Never edit `autopilot/**`, `SPEC.md`, `CLAUDE.md`, `docs/REQUIREMENTS.md`, `docs/BUILD_LOG.md`, `.claude/**`,
  `.worktreeinclude`, `.env`, `feedback/**`, `docs/briefs/**`, or — after T00 — `scripts/check_invariants.py` (T22
  may add checks). Propose changes in `docs/DECISIONS.md`. The autopilot diffs your branch against `main` before the
  gates and sends any change to these files back to you to undo.
- Never copy internal hackathon strategy sections (rubric scoring map, voting strategy, resume positioning, or the
  live judge bypass keyword) from `docs/REQUIREMENTS.md` into any committed code or documentation.
- Never send a real iMessage/SMS, create Linq subscriptions, or call any external endpoint with side effects from
  tests or scripts. (The deployed app's normal replies to people who texted it are the product, not a test.)
- Never deploy, run Railway/GitHub CLIs, or change hosted settings.
- Never print or commit secrets; never put phone numbers in fixtures, logs or docs.
- Never weaken, skip or delete a test or gate to make it pass.