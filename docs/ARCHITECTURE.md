# Architecture

Kept current by every task. Target layout and rules: SPEC §2.1 and §3. This file says what exists **now**.

## Module map (as of T05)

| Module | What it does |
|---|---|
| `app/main.py` | `create_app(settings, now, changelog_path, replay_path, job_registry)`: engine + session factory, `LeaderLease` (`app.state.lease`), job registry, version info, the Blind Replay deck (`load_replay_deck`: `None` + logged error if invalid, D-010), Jinja templates, `/static`, routers (health, status, admin, web). Lifespan: `init_db()` (raises → refuses to boot), then `SchedulerService.start()` when `SCHEDULER_ENABLED`; on shutdown stops the scheduler, releases the lease, disposes the engine. Module-level `app` for `uvicorn app.main:app`. OpenAPI/docs routes are off. |
| `app/config.py` | `Settings` (pydantic-settings) with every SPEC §8.5 variable plus `SCHEDULER_ENABLED` (default on; off in tests); secrets are `SecretStr`; blank env values fall back to defaults; `get_settings()` caches. `nebius_model_list` parses `NEBIUS_MODELS`. |
| `app/db.py` | Engine/sessions: `normalize_database_url` (`postgres://` → `postgresql+psycopg://`), `make_engine` (in-memory SQLite → one shared connection), `make_session_factory`, `session_scope` (commit/rollback/close), `ping` (`SELECT 1`), `utcnow`. `UTCDateTime` (`DateTime(timezone=True)`; naive → `ValueError`; always returns `tzinfo=timezone.utc`). Migrations: `Migration(version, name, apply)`, `MIGRATIONS` (v1 baseline), `schema_version` table, `run_migrations`, helpers `add_column_if_missing`/`create_index_if_missing`. `schema_drift`/`check_schema` (`SchemaDriftError`, a `RuntimeError`). `init_db(engine)` = advisory lock (Postgres) → `create_all` → pending migrations → drift check → schema version. Lease SQL (SPEC §8.2): `try_acquire_lease` (update-or-insert, returns expiry or `None`), `release_lease`, `lease_holder`. D-017, D-018. |
| `app/models.py` | ORM models for every SPEC §4 table (`Player`, `Question`, `ForecastSnapshot`, `ModelSnapshot`, `Forecast`, `Settlement`, `Score`, `RawPayload`, `WebhookEvent`, `MessageLog`, `JobRun`, `Lease`, `Feedback`, `AppKV`) on `Base`; every timestamp is `UTCDateTime`, JSON columns store `None` as NULL; §4 indexes plus unique `forecasts(player_id, question_id)`, `forecast_snapshots(question_id, version)`, `settlements.question_id`, `scores.forecast_id`, `webhook_events.webhook_id`, `message_log.idempotency_key`. Naming choices: D-017. |
| `app/deps.py` | FastAPI dependencies: `db_session` (one `session_scope` per request). |
| `app/jobs/scheduler.py` | Job backbone (SPEC §8.1–8.2): `LeaderLease` (heartbeat/is_leader with a 10 s margin/release; TTL 90 s), `JobContext` (engine, session factory, settings, lease, injectable clock), `JobSpec`/`JobRegistry` (`@registry.job(name, every, leader_only)`), `run_job` (leader check → `job_runs` row → sync job in a thread or async job → outcome, error redacted by `describe_error`; never raises, bookkeeping errors swallowed), `build_scheduler` (`AsyncIOScheduler`, UTC interval triggers, `max_instances=1`, coalesce), `SchedulerService` (claims the lease at start, stops + releases at shutdown). |
| `app/jobs/tasks.py` | `REGISTRY`, the app's jobs. T05: `lease_heartbeat` (30 s, every process). Later cards add `refresh_forecasts`, `roll_slate`, … here. |
| `app/admin.py` | Admin router (`/admin`, SPEC §6.3) behind `require_admin` (bearer `ADMIN_TOKEN`, constant-time compare, 401 when missing/wrong/unset). T05 route: `GET /admin/jobs?limit=&job=` (recent `job_runs` with redacted errors, lease holder). |
| `app/ops/status.py` | `GET /status` (minimal JSON until T16's page): scheduler `enabled`/`running`/`leader` and, per job (registered first, then any seen in `job_runs`), `last_run_at`, `last_ok`, `last_success_at`, `consecutive_failures`; no error text; 503 if the DB can't be read. `job_summaries(session, names)`. |
| `app/data/raw_store.py` | DATA-5: `store_raw_payload(session, source, url, body, fetched_at, http_status, params)` (text/bytes/JSON body, UTF-8 size, flushed id; refuses credential-looking params), `latest_raw_payload(session, source, params, fetched_since, ok_only)` for caches, `params_hash`, `payload_json`. |
| `app/core/privacy.py` | Pure: `normalize_e164` (separators stripped, 10 digits → `+1`), `phone_hash(phone, salt)` = sha256(salt + E.164), refuses an empty salt. |
| `app/services/players.py` | `phone_hash_for(settings, phone)` with `PHONE_HASH_SALT`. More player logic arrives in T07/T12. |
| `app/version.py` | `resolve_sha(env)` (Railway → Render → `SOURCE_VERSION` → `GIT_SHA` → `"unknown"`), `resolve_version()` (newest changelog entry, else `"dev"`; see D-001). |
| `app/changelog.py` | Parses `data/changelog.yaml` into `ChangelogEntry`/`Change`, newest first; fills `<GITHUB_REPO_URL>` in tag links. |
| `app/ops/health.py` | `GET /healthz` (DB `SELECT 1` → 200, else 503; never external APIs), `GET /version`. |
| `app/channels/web.py` | Page routes, `render()`, Jinja filters. Real: `/` (Blind Replay), `POST /replay/answer` (htmx partial, full page without `HX-Request`), `GET /replay/answer` (→ `/`), `/about`, `/changelog`. Placeholders: `/live`, `/leaderboard`, `/proof`. |
| `app/channels/formatting.py` | Display only: `percent` (whole, halves up), `brier_text` (3 decimals), `signed` (edge, typographic minus), `temp_f`, `day_label`, `short_day`. Registered as Jinja filters `pct`, `brier`, `signed`, `temp`, `day`, `shortday`. |
| `app/services/replay.py` | Blind Replay (SPEC §5.10, D-010): `load_deck`/`parse_deck` validate the JSON (fail closed, `ReplayDataError`); `prompt_for` builds the pre-answer `ReplayPrompt` from `visible_before_answer` only (no date/baseline/high/outcome fields exist on it); `answer(deck, item_id, p, answers)` → `ReplayStep` (reveal + next prompt, or reveal + summary; bad input re-asks, out-of-step history restarts); `reveal_for` scores with `core.scoring.score_forecast` on the stored `p_ref`; `summarize` gives mean Brier/edge. |
| `app/templates/` | `base.html` (nav, `head_extra` + `banner` blocks, footer attribution), `index.html` (Blind Replay landing), `about.html`, `changelog.html`, `coming_soon.html`, `proof.html`; partials: `replay_banner` (REPLAY), `replay_body` (one step: reveal, then question or summary, or the paused notice), `replay_question`, `replay_reveal`, `replay_summary`, `building_banner`. |
| `app/static/site.css` | Base styles (18 px root font) that keep pages legible even without the Tailwind CDN; replay cards with large type and ≥ 44 px touch targets. |
| `app/static/replay.js` | Keeps the replay slider, number box and quick picks in sync (event delegation, survives htmx swaps). Optional: the number box works alone. |
| `app/core/reference.py` | `p_ref(anchor_f, threshold_f, *, sigma_floor_f, continuity, members=None) -> Reference`: the single baseline entry point (SPEC §5.3). No members → Normal form `1 − Φ((T − c − x̂)/σ_floor)`. Members (`EnsembleMembers`: ECMWF and GEFS float tuples, either may be empty; non-finite or missing values rejected) → per-model demeaning (`demeaned_anomalies`), `σ_a` ddof 0 (`pooled_sigma`), recentering on `x̂` with the floor factor `max(σ_a, σ_floor)/σ_a` (`floor_scale`, `recentered_members`), `P_ref` = share of recentered members ≥ `T − c` (`count_reaching`, 1e-9 °F tie tolerance), untouched `k_raw`/`P_raw`, `inter_model_gap`; `σ_a < 1e-9` → Normal form with the raw count kept (D-016). One family alone works the same (M = 31 or 51). `Reference` mirrors the `forecast_snapshots` columns (`method` = `members`/`normal`). Also `p_ref_normal`, `normal_cdf`, σ priors (`sigma_floor_for`) and `continuity_for`. |
| `app/core/thresholds.py` | `pick_threshold(anchor_f, band, p_of_threshold)` → `ThresholdPick` or `None` (SPEC §5.4): candidates `⌊x̂⌋−2…⌈x̂⌉+3`, valid `[0.15, 0.85]`, closest to the band target, ties → lower `T`. `band_for(date, slot)`, `question_slot(code, h1_index)`. Takes a `p_of_threshold` callable so it works for both reference forms. |
| `app/core/parser.py` | `parse_probability(text) -> Parsed(value, reason)` (SPEC §5.5, D-005). Regex + `Decimal`, no LLM. |
| `app/core/scoring.py` | `brier`, `edge`, `score_forecast(p, y, p_ref, p_raw, model_ps) -> ForecastScore` (mirrors `scores`), `aggregate_leaderboard(ScoreEntry...) -> [LeaderboardRow]` (mean edge desc, ties → more settled, provisional < 10; D-006). |
| `app/stations.py` | Station registry (SPEC §5.1, T01): `Station` (id, city, NWS name, time zone, CLI PIL, lat/lon, elevation) for KNYC, KMDW, KMIA, KLAX, verified against `api.weather.gov/stations/<ID>`; `GAME_STATIONS` (KNYC, KMDW); `get_station` (KeyError on unknown ids). σ priors stay in `core/reference.py`. |
| `app/timeutil.py` | `as_utc` (rejects naive), `local_midnight_utc`, `next_local_midnight_utc(day, tz)` (the CLI "final" boundary, SPEC §5.7), `iso_utc`. |
| `app/data/iem.py` | IEM URLs + pure parsing (T03): CLI JSON rows (`parse_cli_payload`, `cli_product_time`, `is_final_cli`, `settled_high`), raw CLI bulletin (`parse_cli_text`), NBS MOS rows (`parse_nbs_payload`, `nbs_daytime_max` = `txn` at 00Z, D-007) and the replay point-in-time run (`select_replay_run`, D-008). Async fetchers arrive in T06/T09. |
| `scripts/build_replay_v1.py` | Builds `data/replay/blind_replay_v1.json` + `docs/replay_v1_handcheck.md` from `tests/fixtures/iem/` (offline); `--fetch` refreshes the fixtures (read-only GETs); `--check` validates the committed JSON offline (schema, recomputed `p_ref`/`T`/band, NBS and CLI agreement, final-CLI rule, exact rebuild) — T03's extra gate. Selection rule: D-009. |
| `scripts/spike_weather.py` | T01 spike (network, read-only GETs): checks every SPEC §7 weather source for KNYC/KMDW and refreshes `tests/fixtures/{openmeteo,iem,nws,awc,acis}/`; `--no-write`, `--only`. Its pure validators (`validate_*`, `report_kind`, `tgroup_temp_c`, `member_columns`, `cross_check_nws_awc`) are reused offline by `tests/test_fixtures.py`. Production adapters are T06's. |
| `data/replay/blind_replay_v1.json` | 3 Blind Replay items (KNYC Dec 14, KMDW Dec 14, KMDW Dec 15) with `visible_before_answer` (the only fields a page may show before the answer). Loaded once at startup by `app/services/replay.py`. |
| `data/changelog.yaml` | Public changelog (PROG-1), rendered at `/changelog`; its newest entry is `/version`'s `version` (D-001). v1 added in T04. |
| `scripts/check_invariants.py` | SPEC §9 scans (frozen after T00; T22 may only add checks). See D-003. |

## Request flow

```
browser ─► FastAPI router (app/channels/web.py) ─► Jinja template (app/templates) ─► HTML
Railway health check ─► /healthz ─► app.db.ping(engine) ─► SELECT 1 on DATABASE_URL
autopilot deploy check ─► /version ─► sha from RAILWAY_GIT_COMMIT_SHA, version from data/changelog.yaml
anyone ─► /status ─► job_runs summaries + scheduler state (JSON, no error text)
admin (Bearer ADMIN_TOKEN) ─► /admin/* ─► require_admin ─► 401 | route (T05: /admin/jobs)
```

## Startup and jobs (T05)

```
uvicorn start ─► lifespan ─► init_db(engine): [pg advisory lock] create_all ─► MIGRATIONS (schema_version)
                                             ─► drift check ─► raise → boot refused (Railway keeps the old container)
              ─► SCHEDULER_ENABLED? ─► SchedulerService.start: lease heartbeat now ─► AsyncIOScheduler (UTC)
every 30 s on every process: lease_heartbeat ─► UPDATE leases … WHERE holder=me OR expires_at<now (else INSERT)
each job tick ─► run_job: leader-only and not leader (≥ 10 s left)? skip
                         ─► job_runs row (ok NULL) ─► job(ctx) [thread if sync] ─► ok / redacted error, streak
shutdown ─► scheduler.shutdown(wait=False) ─► release lease ─► engine.dispose()
```

## Blind Replay request flow (T04, stateless)

```
startup: data/replay/blind_replay_v1.json ─► replay.load_deck (validate; None → "paused" page) ─► app.state.replay_deck
GET /  ─► replay.first_step ─► ReplayPrompt (visible_before_answer fields only) ─► index.html + replay_question
POST /replay/answer (item_id, p, answers)
   ─► replay.answer: parse_answers (deck order) ─► parse_percent ─► reveal_for (core.scoring on stored p_ref)
   ─► ReplayStep(reveal + next ReplayPrompt | reveal + summary; error ─► same question; out of step ─► question 1)
   ─► HX-Request: partials/replay_body.html (swapped into #replay) │ otherwise: full index.html
```

## Core math flow (pure, `app/core`)

```
NBM anchor x̂, σ_floor, c ─────────────┐
ECMWF (51) + GEFS (31) members, or none ┴─► reference.p_ref(T) ──► thresholds.pick_threshold ──► T, P_ref(T)  (question opens)
   members: demean per family ─► pool, σ_a ─► x̂ + max(σ_a, σ_floor)/σ_a · a ─► share ≥ T − c   (+ raw k of M, gap)
player text ──► parser.parse_probability ──► p                                              (lock)
p, y, P_ref, P_raw, model p's ──► scoring.score_forecast ──► scores row ──► aggregate_leaderboard
```

## Blind Replay v1 data flow (offline build, T03)

```
IEM NBS MOS 06Z run (txn @ 00Z) ─► x̂ ─┐
SPEC §5.4 band by date + slot ────────┼─► reference.p_ref / thresholds.pick_threshold ─► T, P_ref
IEM CLI JSON (final product) + bulletin MAXIMUM ─► official high ─► outcome
6 city-days ─► first combination covering low/mid/high + both stations (outcome-blind) ─► 3 items ─► JSON + hand-check doc
```

## Tests

`tests/conftest.py` builds `Settings(_env_file=None)` with a temp SQLite file and an empty changelog, so tests never
read the developer's `.env`; an autouse fixture sets `SCHEDULER_ENABLED=false`, so no test starts background jobs
unless it asks. Suites: health/version (incl. refusing to boot without a DB), pages (nav, attribution, banned words), config + DB URL;
T05 backbone (`test_db.py`: `UTCDateTime` UTC-aware on SQLite and Postgres-dialect binds, every §4 table/column/index,
Postgres DDL compiles, migrations twice + a column-adding migration, drift check by dropped/omitted column and at app
boot; `test_lease.py`: one winner, renewals, expiry takeover, release, 8 concurrent claimers; `test_jobs.py`: registry,
`job_runs` rows, failure streaks, async jobs, follower skip, lapsed lease, broken bookkeeping, secret redaction,
scheduler wiring and lifespan start/stop; `test_status_admin.py`: `/status` JSON and admin 401/200;
`test_raw_store_privacy.py`: raw payloads, cache lookup, credential refusal, E.164 + salted hash;
`test_db_postgres.py`, `live`, opt-in via `TEST_POSTGRES_URL`),
changelog parsing, deploy files, invariant checker; core math (`test_core_*`: hand-computed
Normal values, threshold tables, the §5.5 parser table + property test, Brier/edge, leaderboard; ensemble members in `test_core_reference_members.py`: bimodal vs one pooled mean, spread floor, `σ_a = 0`, continuity and float-noise ties, GEFS-only/ECMWF-only, raw counts, agreement with the Normal form on large normal samples, random-ensemble properties, the recorded T01 ensembles); IEM parsing
(`test_iem.py`: final-CLI timestamps, bulletin cross-check, NBS `txn`, point-in-time run) and the replay data
(`test_replay_v1.py`: committed JSON = fresh build, hand values, outcome-blind selection, `--check` tamper cases);
Blind Replay service (`test_replay_service.py`: deck validation fails closed, `ReplayPrompt` has no hidden field,
percent input, history round trip and tampering, Brier/edge/summary by hand) and web (`test_replay_web.py`: landing,
blind scan of every pre-answer card for each item's date/baseline/high/outcome/sources, reveal with both Brier scores,
summary after 3, reload resets, no-JS full page, bad input, paused deck); display formatting (`test_formatting.py`); recorded weather fixtures (`test_fixtures.py`: every T01 fixture parses with the fields later code uses, station registry = NWS metadata, NWS routine rule = AWC `metarType`, ACIS = CLI highs, real afternoon preliminary CLI rejected by the final-product rule, hourly vs native ensemble maxima).

## Weather inputs (verified in T01; adapters arrive in T06)

```
Open-Meteo forecast (models=ncep_nbm_conus, hourly °F, local tz) ──► NBM anchor x̂ ┐  run label: ncep_nbm_conus/static/meta.json (D-011)
Open-Meteo ensemble models=ecmwf_ifs025 (51) ┐ one call per family (D-013)        ├─► reference (core) ─► thresholds
Open-Meteo ensemble models=gfs025 (31) ──────┘ cycles: <domain>/static/meta.json ┘
AWC /api/data/metar  ┐ keyed by obs time, AWC text first, routine = METAR prefix or SLP group (D-012, D-014) ─► H1 obs + settlement
NWS /observations   ─┘
IEM CLI JSON (final-product timestamp rule) ─► daily-high settlement;  ACIS StnData maxt ─► labeled fallback
```
