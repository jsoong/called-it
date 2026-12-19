# Architecture

Kept current by every task. Target layout and rules: SPEC §2.1 and §3. This file says what exists **now**.

## Module map (as of T18)

| Module | What it does |
|---|---|
| `app/main.py` | `create_app(settings, now, changelog_path, replay_path, benchmark_path, audit_path, job_registry, clock, notifier, linq_client)` (T12: `app.state.linq_client` = the given fake or `LinqClient.from_settings`, `app.state.linq_bot`, notifier = `LinqNotifier` when a client exists else `NullNotifier`; the lifespan hides the text panel when the stored line check failed for the configured number and closes the client): `app.state.clock` (what routes and the scheduler's `JobContext` take as now; tests freeze it, D-023), engine + session factory, `LeaderLease` (`app.state.lease`), job registry, version info, the Blind Replay deck (`load_replay_deck`: `None` + logged error if invalid, D-010), the benchmark page (`app.state.benchmark` = `services.benchmark.load_benchmark`, read once, D-029), Jinja templates, `/static`, routers (health, status, admin, web). Lifespan: `init_db()` (raises → refuses to boot), then `SchedulerService.start()` when `SCHEDULER_ENABLED`; on shutdown stops the scheduler, releases the lease, closes the shared HTTP client, disposes the engine. Module-level `app` for `uvicorn app.main:app`. OpenAPI/docs routes are off. |
| `app/config.py` | `Settings` (pydantic-settings) with every SPEC §8.5 variable plus `SCHEDULER_ENABLED` (default on; off in tests); secrets are `SecretStr`; blank env values fall back to defaults; `get_settings()` caches. `nebius_model_list` parses `NEBIUS_MODELS`. |
| `app/db.py` | Engine/sessions: `normalize_database_url` (`postgres://` → `postgresql+psycopg://`), `make_engine` (in-memory SQLite → one shared connection), `make_session_factory`, `session_scope` (commit/rollback/close), `ping` (`SELECT 1`), `utcnow`. `UTCDateTime` (`DateTime(timezone=True)`; naive → `ValueError`; always returns `tzinfo=timezone.utc`). Migrations: `Migration(version, name, apply)`, `MIGRATIONS` (v1 baseline; v2 T07: `forecast_snapshots.nbm_model`), `schema_version` table, `run_migrations`, helpers `add_column_if_missing`/`create_index_if_missing`. `schema_drift`/`check_schema` (`SchemaDriftError`, a `RuntimeError`). `init_db(engine)` = advisory lock (Postgres) → `create_all` → pending migrations → drift check → schema version. Lease SQL (SPEC §8.2): `try_acquire_lease` (update-or-insert, returns expiry or `None`), `release_lease`, `lease_holder`. D-017, D-018. |
| `app/models.py` | ORM models for every SPEC §4 table (`Player`, `Question`, `ForecastSnapshot`, `ModelSnapshot`, `Forecast`, `Settlement`, `Score`, `RawPayload`, `WebhookEvent`, `MessageLog`, `JobRun`, `Lease`, `Feedback`, `AppKV`) on `Base`; every timestamp is `UTCDateTime`, JSON columns store `None` as NULL; §4 indexes plus unique `forecasts(player_id, question_id)`, `forecast_snapshots.nbm_model` (T07: `ncep_nbm_conus`/`gfs_seamless`/`threshold`, D-021), `forecast_snapshots(question_id, version)`, `settlements.question_id`, `scores.forecast_id`, `webhook_events.webhook_id`, `message_log.idempotency_key`; `message_log.question_id` (T09, migration 3, D-025); `webhook_events.message_id` + `attempts` and the unique (`event_type`, `message_id`) index (T12, migration 4, D-031). Naming choices: D-017. |
| `app/deps.py` | FastAPI dependencies: `db_session` (one `session_scope` per request). |
| `app/jobs/scheduler.py` | Job backbone (SPEC §8.1–8.2): `LeaderLease` (heartbeat/is_leader with a 10 s margin/release; TTL 90 s), `JobContext` (engine, session factory, settings, lease, injectable clock, `http_client()`: the one shared `httpx.AsyncClient` for async jobs, created lazily, closed by `aclose()`), `JobSpec`/`JobRegistry` (`@registry.job(name, every, leader_only, start_after)`; `start_after` = optional early first run, T07), `run_job` (leader check → `job_runs` row → sync job in a thread or async job → outcome, error redacted by `describe_error`; never raises, bookkeeping errors swallowed), `build_scheduler` (`AsyncIOScheduler`, UTC interval triggers, `max_instances=1`, coalesce), `SchedulerService` (claims the lease at start, stops + releases at shutdown). |
| `app/jobs/tasks.py` | `REGISTRY`, the app's jobs. T05: `lease_heartbeat` (30 s, every process). T07: `refresh_forecasts` (20 min, first run 30 s after start: `refresh_inputs` → `slate.refresh_slate` → `trigger_refresh_models` hook, no-op until T08; raises `WeatherRefreshError` after the slate work when a source failed) and `roll_slate` (5 min, DB only: `slate.roll`; raises `SlatePaused` with the reasons while a code has no open question). D-021. T09: `settle_daily` (15 min: `settlement.settle_daily` → `notify.dispatch_due`; raises `SettlementNeedsAttention` on a source error, a question 6 h late, or an ACIS settlement in the last hour) and `flush_held_messages` (5 min: `notify.dispatch_due`; raises `SettlementTextsFailed` when a send failed). D-024, D-025. T16: `alerts_check` (5 min: `alerts.check_and_alert` over `REGISTRY.names()`; raises `AlertDeliveryFailed` when a due alert couldn't be posted). D-028. T12: `process_webhooks` (60 s: `ctx.bot.sweep()`; raises `WebhookEventsFailed` when an event ended `error`). T15: `refresh_forecasts` also runs `observations.refresh_observation` for `KNYC` (raises `WeatherRefreshError` when no METAR feed answered); `settle_h1` (5 min: `settlement.settle_h1` → `notify.dispatch_due`; raises `SettlementNeedsAttention` when no feed answered, an H1 is past its void time unsettled, or an H1 was voided in the last 15 min). D-034. |
| `app/admin.py` | Admin router (`/admin`, SPEC §6.3) behind `require_admin` (bearer `ADMIN_TOKEN`, constant-time compare, 401 when missing/wrong/unset). T05 route: `GET /admin/jobs?limit=&job=` (recent `job_runs` with redacted errors, lease holder). T07: `POST /admin/seed-shadow?station=&date=` (S0, idempotent, `slate.seed_shadow` in a `slate_transaction`) and `GET /admin/shadow` (each S0: question, latest snapshot, settlement, forecasts + scores, settlement-text rows). D-023. T09: `tester_p` on seed-shadow, `POST /admin/shadow/attach-testers?date=&p=[&station=]` (404 without S0), `POST /admin/settlements/{question_id}/resend[?force=1]` (async; 404/409; quiet hours reported). D-026. T16: `POST /admin/alerts/test` (one test post, no rate limit; 200 / 409 no URL / 502 refused; outcome kept for `/status`). D-028. |
| `app/ops/status.py` | T16 public status (OPS-2, D-028): `GET /status` (HTML page, `status.html`; 503 notice when the DB can't be read) and `GET /status.json` (same facts; T05's `ok`/`now`/`scheduler`/`jobs` keys kept). `build_status(session, settings, job_names, now)` → `StatusReport`: `job_summaries` (registered jobs first, then any seen in `job_runs`; never error text) + `job_state`/`every_label`/`JOB_PURPOSES`; `weather_rows` (freshness records per source and station, run/cycle/members/fallback-model detail), `nebius_row` (last `p` not NULL per configured model), `linq_row` (last `done` webhook); `linq_expiry` (ISO 8601, vs Dec 23 23:59 UTC); `players.contact_counts`; `usage_today` (UTC day: Open-Meteo calls/weight, `nebius_usage` calls/spend vs the limit); `alerts.alerts_overview`; `shadow_checks` (S0 state, source, tester scores n of m, no numbers). |
| `app/ops/alerts.py` | T16 failure alerts (OPS-3, SPEC §8.3, D-028): `failing_jobs` (latest finished run of a registered job failed with streak ≥ 2) → `JobFailure`; `job_alert`/`make_test_alert` → `Alert` (title + lines, ≤ 10, single-line); `clean_error` (flattened, secrets `***`, phone shapes `[phone]`, ≤ 300 chars); `status_url`; `webhook_format`/`webhook_request` (Discord `content`, Slack `text`, else ntfy headers + plain body); async `deliver` (one POST, never raises, redacted errors); hourly limit per job in `app_kv` (`alert_state:<job>`: `is_due`, `record_sent`, `last_sent_at`); `record_test`; `alerts_overview`; async `check_and_alert(factory, client, settings, job_names, now)` → `AlertReport` (sent / rate-limited / failed / unconfigured). |
| `app/data/raw_store.py` | DATA-5: `store_raw_payload(session, source, url, body, fetched_at, http_status, params)` (text/bytes/JSON body, UTF-8 size, flushed id; refuses credential-looking params), `latest_raw_payload(session, source, params, fetched_since, ok_only)` for caches, `params_hash`, `payload_json`. T06: async `fetch_and_store(client, factory, source, url, params, headers, clock, sleep, max_age)` → `StoredFetch(result, raw_payload_id, from_cache)`: GET, store any status in a worker thread, or serve a stored 2xx ≤ `max_age` old. |
| `app/data/http.py` | T06: `make_client()` (connect 5 s, read 20 s, redirects, plain UA), `fetch(client, url, params, headers, clock, sleep)` → `FetchResult` (url, status, text, headers, started/fetched times, attempts; `.ok`, `.json()`, `.header()`, `.raise_for_status()`); 2 retries (1 s, 3 s) on 5xx/timeouts/dropped connections, never 4xx; `FetchError` when nothing answered. D-020. |
| `app/data/freshness.py` | T06: `FetchState` (last successful fetch per source and station: time, raw payload id, model, run/cycle, member columns) in `app_kv` `weather_state:<source>:<station>` (`save_state`, `load_state`, `all_states`, async `remember_ok`); daily Open-Meteo counter `openmeteo_calls:<UTC date>` (`record_openmeteo_call`, `openmeteo_usage`: calls and weight per kind). |
| `app/data/openmeteo.py` | T06, pure: request params (`forecast_params`, `ensemble_params`, `meta_url`), `EnsembleFamily` (`ECMWF` 51 / `GEFS` 31, `min_members` 46 / 28), `parse_meta` → `ModelMeta` (`settled` = availability + 10 min), `nbm_run_utc` (D-011 label rule incl. stalled meta.json), `parse_forecast` → `NbmForecast` (UTC instants from local stamps; `daily_max`, `argmax_hour`, `value_at`, `covers`, `hourly_local`; strict day coverage), `parse_ensemble` → `Ensemble` (members per family; `spans`, `daily_max_members`, `members_at` with linear interpolation), `ensemble_members` → `core.reference.EnsembleMembers`, `call_weight`. D-013, D-019. |
| `app/data/metar.py` | T06, pure: `parse_tgroup` (tenths °C), `tenths_c_to_f` (exact hundredths), `report_kind` (routine = `METAR` prefix or `SLP` group, D-012), `Metar` (`kind`, `is_routine`, `temp_c_tenths`, `temp_c`, `temp_f`, `usable`), `merge_reports` (AWC text first, NWS fills gaps, latest correction, D-014), `latest_routine` (H1 prompt), `closest_routine` (settlement window −30/+5 min). |
| `app/data/nws.py` | T06: `nws_headers` (required `User-Agent`, GeoJSON), `observation_params`, `parse_observations` → `Metar`s (never `temperature.value`), async `fetch_observations` (stored, freshness recorded). |
| `app/data/awc.py` | T06: `metar_params`, `parse_metars` (`obsTime` = observation time, `receiptTime`), async `fetch_metars`. |
| `app/data/acis.py` | T06: `stndata_params`, `parse_maxt` → `AcisMaxt` (`"M"` → `None`; error answers and other stations rejected), async `fetch_maxt`. |
| `app/data/observations.py` | T15 (D-034): H1 observations. `ObservationRecord` (time, exact T-group tenths, source, METAR text, raw payload id, fetch time; `temp_f`) in `app_kv` `latest_obs:<station>` (`save_observation`, `load_observation`, `replaces`: newer or a correction only), `usable_observation(session, station, now)` (observed ≤ 3 h before now, fetched by now), async `fetch_reports(client, factory, station, start, end, user_agent)` → `ReportsFetch` (AWC + NWS merged per D-014, `answered`, raw payload ids, `failures`; `awc_hours` covers the span), async `refresh_observation(...)` → `ObservationRefresh` (errors only when no feed answered). |
| `app/data/inputs.py` | T06: `refresh_inputs(client, factory, stations, clock, sleep)` → `RefreshReport` (meta.json once per domain; NBM per settled run, on time hourly when meta.json fails/stalls; `gfs_seamless` fallback when NBM data ≥ 2 h old; families per cycle and every 3 h; every response stored, calls counted, states replaced only on success; never raises per source) and `usable_inputs(session, station, target, now)` → `UsableInputs` (`nbm: NbmInput`, `families: FamilyStatus…`, `usable`, `ens_families`, `ensemble_members()`, `ens_cycles`, `ens_fetched_at`, `members_used`, `raw_payload_ids`, `reasons`); pure `should_fetch_nbm`/`should_fetch_family`/`evaluate_nbm`/`evaluate_family`. D-019, D-020. |
| `app/core/privacy.py` | Pure: `normalize_e164` (separators stripped, 10 digits → `+1`), `phone_hash(phone, salt)` = sha256(salt + E.164), refuses an empty salt. |
| `app/services/players.py` | `phone_hash_for(settings, phone)` with `PHONE_HASH_SALT`; T10 web identity (D-027): `WEB_COOKIE` (`ci_player`, 30 days), `new_web_token` (128 random bits), `web_player(session, token)` (only tokens we issued), `ensure_web_player(session, token, now, source_tag)` (creates the anonymous web player on first lock or nickname save, never on a GET; a made-up token is never adopted), `clean_source_tag` (`?ref=`), `set_nickname`. T16: `contact_counts(session, cap)` → `ContactCounts` (SMS only: public = not tester, not capped; testers; capped), the one rule for the cap and `/status` (D-028). |
| `app/services/history.py` | T10 `/me` (WEB-3, D-027): `player_history(session, player, models)` → `PlayerHistory` (`waiting`: `WaitingCall` = `play.reveal` + results ETA; `settled`: `leaderboard.Scorecard`s; `void`: `VoidCall`; rank/n/provisional/mean edge/mean Brier from `leaderboard.player_standing`). Only `origin=player` forecasts on non-shadow questions (I15). |
| `app/core/nickname.py` | T10, pure: `clean_nickname(text)` → `NicknameCheck` (trim/collapse, empty clears, ≤ 24 chars, letters/digits/space/`._-'`, ≤ 6 digits and no `@` (no contact details), light word filter incl. trading words and the non-human row names, digit swaps undone), `is_blocked`, `MESSAGES`. |
| `app/version.py` | `resolve_sha(env)` (Railway → Render → `SOURCE_VERSION` → `GIT_SHA` → `"unknown"`), `resolve_version()` (newest changelog entry, else `"dev"`; see D-001). |
| `app/changelog.py` | Parses `data/changelog.yaml` into `ChangelogEntry`/`Change`, newest first; fills `<GITHUB_REPO_URL>` in tag links. |
| `app/ops/health.py` | `GET /healthz` and its alias `GET /api/health` (T18, Linq brief) (DB `SELECT 1` → 200, else 503; never external APIs), `GET /version`. |
| `app/channels/share.py` | T18 (WEB-8, D-035): `ShareBlock`, `share_url`, `replay_share(summary, base)` (result on settled replay days + link), `live_share(base)` (an invitation with no numbers + `/live?ref=share`). No nickname, no vote prompt. |
| `app/channels/web.py` | Page routes, `render()`, Jinja filters. Real: `/` (Blind Replay), `POST /replay/answer` (htmx partial, full page without `HX-Request`), `GET /replay/answer` (→ `/`), `/about`, `/changelog`; T10 (D-027): `GET /live` (`play.next_step` for the cookie's player: prompt, round complete + ETA, or the paused notice; `?ref=` carried in the form), `POST /live/answer` (`lock_ts` = `request.state.received_at`; `core.parser.parse_probability` like SMS; bad input re-asks without creating a player; `play.lock` → `play.reveal` + next step, or the closed/already-locked/unavailable note; htmx partial or full page, always 200), `GET /live/answer` (→ `/live`), `GET /me` (`history.player_history`), `POST /me/nickname` (htmx form back with a note, else 303 to `/live` or `/me` with `?nick=`), `GET /qr.svg` (cached SVG, 404 without a number). T20: `GET /benchmark` (renders `app.state.benchmark`: results + 2 × 2 grid from `benchmark.arm_grid` when published, else "In progress" with reasons and no numbers; nav "Benchmark"). `ReceivedAtMiddleware` stamps every request with the app clock on arrival. `TextPanel`/`text_panel_for(settings)` (hidden unless `LINQ_PHONE_NUMBER` is a phone number) and `qr_svg` (segno). T12: `hide_text_panel(app)` (line check). T18 (D-035): `GET /leaderboard` (`leaderboard.board_page`, `?cohort=testers`), `GET /proof` (`proof.linq_craft` + `proof.text_feed` + configured models as "coming"), `GET /api/turns` (`proof.feed_json`), Jinja globals `share_base`/`replay_share`/`live_share` for the share block, filter `latency`. |
| `app/channels/formatting.py` | Display only: `percent` (whole, halves up), `brier_text` (3 decimals), `signed` (edge, typographic minus), `temp_f`, `latency_label` (T18: `850 ms`, `1.3 s`), `day_label`, `short_day`, `nbm_run_label` (`run 06Z` / `latest (fetched 14:38Z)`, T06); T10: `clock_label` (`12:00 PM EST`), `when_label` (`Sat Dec 19, 1:15 AM EST`), `target_day_label` (`today, Fri Dec 18` in the station's zone), `game_number` (E.164 or `None`), `phone_display`, `sms_uri` (`sms:+1…?&body=PLAY`). Registered as Jinja filters `pct`, `brier`, `signed`, `temp`, `day`, `shortday`, `runlabel`, `clock`, `when`, `targetday`. |
| `app/channels/linq/client.py` | T12 (D-030, D-031): `LinqClient` (async httpx, bearer from `LINQ_API_KEY`, lazy pool, `aclose`): `send_message(chat_id, body)` (`POST /chats/{id}/messages`; body from `messages.send_body`, key inside; retries reuse the same bytes: 5xx/timeouts with 1 s/2 s backoff, 429 after `Retry-After` ≤ 60 s, 409/2009 once after 3 s; local limit 29 sends per chat per rolling 60 s), `start_typing`, `react` (`like`; both retried once on 5xx only), `get_chat`, `list_phone_numbers`, `list_webhook_subscriptions`, `create_webhook_subscription` (never retried). `LinqResult` (`ok`, `status`, `code`, `data`, `retry_after`, `error` without the token, `latency_ms`, `attempts`, `message_id`, `opted_out` = 403/2024, `chat_blocked` = other 403 or 409/2013). |
| `app/channels/linq/webhooks.py` | T12: `POST /webhooks/linq` (raw body → `verify_signature` against `signing_secrets` = `LINQ_WEBHOOK_SECRET` + the `app_kv` secret, ±5 min, any `v1,` entry → 401 otherwise; JSON object or 400; `store_event` = sanitized payload `pending` with `received_at` from `ReceivedAtMiddleware`, unique `webhook_id` (= body `event_id`) and (`event_type`, `message_id`) → duplicates 200 `{duplicate: true}`; then `BackgroundTasks` → `LinqBot.process_event`). `sanitize` (handles/`from`/`to`/whole phone- or email-shaped values → salted `handle_hash`, `display_name` dropped, phone-like digit runs in free text → `<number>`), `ensure_webhook` (list → reuse exact URL, secret source `app_kv`/`env` or `warning: missing_secret` + `missing_events`; else create and store the creation-only secret in `app_kv[linq_webhook]` at once; never returns it; never touches other subscriptions), `check_line`/`line_check_failed` (`LINQ_PHONE_NUMBER` vs `GET /phone_numbers`; verdict + salted number hash in `app_kv[linq_line_check]`). |
| `app/channels/linq/bot.py` | T12 (SPEC §6.2, D-031): `LinqBot.process_event(id)` (per-chat `asyncio.Lock`; atomic claim `pending → working` (+`attempts`); `_handle` by type/version: `message.received` → inbound, `message.failed` → our `message_log` row `failed`, `message.delivered` → done, other versions/types `skipped`; `RetryLater`/exceptions → `error`), `sweep` (`pending` ≥ 30 s, `working` ≥ 5 min, `error` < 5 attempts; oldest first), `plan_inbound` (one transaction: find player by chat id, else salted phone hash (moves the chat id); `_plan_new` (STOP → stopped + one confirmation; over `PUBLIC_PLAYER_CAP` without the judge keyword → `capped` + CAPPED; else CONSENT+Q (+ the WEB link / HELP / RULES / FEEDBACK reply as message 2)); STOP family (first word STOP/STOPALL/UNSUBSCRIBE, whole-message CANCEL/END/QUIT/OPTOUT/OPT OUT) once then silence; stopped → PLAY/START re-joins; capped → PLAY if room or judge, WEB, else CAPPED; PLAY/START [TAG|judge] → next question; HELP/RULES/SCORE/WEB/FEEDBACK; else `_plan_answer`: this text's own lock (same `locked_at`) → same reveal; no active question → next; already locked → "first answer stands" + next for a text that tries an answer (`tries_an_answer`: a number, several, or out of range), just the next step for chatter (T14, D-033); invalid → ASK_NUMBER once per question; answer older than the prompt → re-show it; `play.lock(lock_ts=received_at, prompt_snapshot_id=player.prompt_snapshot_id)` → REVEAL + NEXT with typing (+ tapback on iMessage/RCS); CLOSED/unavailable + next), `message_log` rows (inbound once per Linq message id; outbound `pending` with `in-{id}-{n}` before sending; typing/tapback rows without keys), `_execute` (CRITICAL/BLOCKED chat → nothing but the STOP confirmation; typing → tapback → sends in order, stop at the first failure: 403/2024 → stopped, other 403/409-2013 → `BLOCKED`). `LinqNotifier` (settlement texts: SETTLEMENT copy, stored key in the body, same 403 handling). |
| `app/channels/linq/messages.py` | T12: every word the bot sends (SPEC §6.2 templates) and the rules: `Outgoing` (text xor link, `question_id`, `override_optout`), `check` (≤ 6 lines, plain text, `core.wording` banned words, sizes, override only on STOP), `check_batch` (≤ 3, no link first in a new chat), `send_body` (raises `MessageRuleError`; key charset), builders `consent`, `question_lines`, `next_message`/`next_lines` (round done with the results time moved past quiet hours, plus a `WAITING_LINE` naming any city whose question isn't open yet (T14), or paused), `reveal` (You/Baseline/Raw/AI/Crowd/facts), `ai_line`, `closed`, `with_lead`, `settlement`, `score`, `web_link`, `stop_confirmation`, `fixed`. |
| `app/services/slate.py` | T07 live slate (SPEC §5.1–§5.4, D-021): `choose_daily_target` (today before local noon unless today's NBM max is before noon → tomorrow), `lock_deadline_for` (local noon), `expected_settlement_utc` (01:15 local next day), `open_daily_question` (fail closed: verified station, `usable_inputs(...).usable`, a valid `T` from `pick_threshold` on member/Normal `P_ref`; one question per code and day), `build_snapshot`/`write_snapshot_if_changed` (versioned `forecast_snapshots`, `created_at = now`, `input_hash`), `close_due`, `apply_cold_front_guard` (freshest NBM max; early close moves `lock_deadline` to now), `refresh_open_snapshots`, `roll` → `SlateReport` (opened/closed/new snapshots/kept/paused), `refresh_slate`, `slate_transaction` (process-wide lock + one transaction), `open_questions`, `latest_snapshot(at=)`, `seed_shadow` (S0 with live or threshold-anchored fallback snapshot, D-023). T15 H1 (D-034): `h1_targets_on`, `next_h1_target` (first deadline after now; 19:00 ET → tomorrow 9 AM), `H1Target`, `h1_index`, `find_h1_question`, `open_h1_question` (fail closed: hourly NBM + members at the hour, a usable observation, a valid `T` with `σ_floor` 1.5 and `c` = 0), snapshots with `obs_time_utc`/`obs_temp_f` and the observation in `input_hash` (H1 only), `refresh_open_snapshots` keeps an H1 on its last snapshot without a usable observation, `roll` → `_roll_h1` (one open H1, opened on the roll that closes the previous). |
| `app/services/play.py` | T07 game engine for every channel (SPEC §5.6, D-022): dataclasses `Prompt` (no hidden-number field), `LockResult`, `HiddenNumbers` (`RawSims`, `ModelPick`, `CrowdLine`), `Facts`, `Reveal`, `NextStep`; `open_round` (H1, D1, D2 order), `prompt` (latest snapshot at now; records SMS `active_question_id`/`prompt_snapshot_id`), `lock` (unique pair via savepoint, `lock_ts ≤ lock_deadline` even when closed, refuses settled/void/shadow, binds the snapshot ≤ `lock_ts`, model snapshots ≤ `lock_ts`, crowd at lock), `visible_numbers` (**the single blind gate**: locked → numbers at lock; settled → as of the deadline; else `None`), `reveal` (from the gate + drift note ≥ 1 °F), `next_step` (next prompt, round complete + results ETA + `waiting_cities` (daily-slate cities with no open question, T14/D-033), or paused), `crowd_stats`, `latest_model_snapshots`. No LLM imports (checked). |
| `app/services/settlement.py` | T09 (SPEC §5.7, D-024): `poll_start_utc` (01:00 local next day), `fallback_after_utc` (01:15 local + 6 h), `due_daily_questions`, pure readings `cli_reading` (final CLI only: row for the day, product ≥ next local midnight, integer `high`) and `acis_reading` (labeled `acis`), `settle_question` (unique settlement via savepoint → `scores` for every forecast → status `settled` → `notify.queue_settlement`), `score_forecast_row`/`score_question` (against `forecast.snapshot_id` and the model snapshots bound at lock; fail closed), async `settle_daily(client, factory, now, quiet, clock, sleep)` → `SettleReport` (one CLI fetch per station/year with a 14-min cache, ACIS after the fallback time, `needs_attention`). T15 H1 (D-034): `due_h1_questions` (from target + 10 min), `h1_settle_from_utc`, `h1_void_at_utc` (target + 90 min), pure `h1_reading` (`closest_routine` in `[target − 30, target + 5]`, routine T-group only) and `metar_product_id`, `reading_outcome` (daily vs hourly rule), `void_question` (settlement with `outcome` NULL, status `void`, no scores/texts), async `settle_h1(client, factory, now, user_agent, quiet, clock, sleep)` → `SettleReport` (`voided`, `recent_voids`, `warnings`; voids only when a feed answered). No LLM imports (checked). |
| `app/services/leaderboard.py` | T09 (SPEC §5.8, D-026): `player_standing(player)` (T10: the player's row + cohort size), `player_rows(cohort)` (outside or testers; `origin=player` forecasts on settled non-shadow questions; `core.scoring.aggregate_leaderboard`), `reference_rows` (Baseline, Raw sims, each model with edge vs the baseline at its `model_ts`, Crowd n ≥ 3; snapshot ≤ deadline), `cohort_counts`, `leaderboard`, `player_rank`, `scorecard(forecast)` → `Scorecard` (numbers via the blind gate, rank in cohort, first-settlement flag, source label). T18 (D-035): `board_rows(models, cohort)` → `BoardRow`s (players + Baseline/Raw/models/Crowd ranked together in one aggregation), `joined_counts` (players with ≥ 1 live call per cohort and channel), `board_page` → `BoardPage` (rows, counts, joined, configured models without a scored pick). |
| `app/services/notify.py` | T09 (SPEC §5.7/§6.2, D-025): `Notifier` protocol (`send_settlement(SettlementNotice) -> SendOutcome`), `NullNotifier` (sends nothing, rows `failed` with the reason), `quiet_hours_from`, `settlement_key` (`settle-{q}-{p}[-r{n}]`), `queue_settlement` (eligible SMS players only; `held` in quiet hours else `pending`; unique key = once per player per question), `plan_resend` (reuse keys; `force`: testers, fresh keys), `dispatch_due` (outside quiet hours; process lock; rebuilds each notice from storage). T12: `CHAT_BLOCKED`, `UNHEALTHY_CHAT` (`CRITICAL`, `BLOCKED`): `eligible` skips unhealthy chats; `NullNotifier` only without `LINQ_API_KEY`. |
| `app/services/proof.py` | T12: `linq_craft(session)` → `CraftItem`s for `/proof` (typing, tapback, signed webhooks, keyed sends, blind rule, STOP, group guard) with aggregate counts from `message_log`/`webhook_events`/`app_kv`; nothing personal. T18 (WEB-7, D-035): `text_feed(session, cap)` → `TextFeed` (last 10 `FeedRow` round trips: arrival time, channel from the stored payload, what happened, question code, typing/tapback for locks, reply time, question state; shadow questions and unanswered texts left out; no probability ever) + sender counts (`players.contact_counts`); `feed_json` for `/api/turns`. |
| `app/services/shadow.py` | T09 S0 testers (SPEC §5.1, D-026): `ensure_autopilot_tester` (web, `is_tester`, no cookie token), `add_shadow_forecast` (shadow questions + testers only, `origin=admin_shadow`, latest snapshot at now, scored at once when settled), `attach_testers`, `shadow_questions_on`. |
| `app/services/benchmark.py` | Preliminary benchmark tab (T20, D-029): `load_benchmark(path, audit_path) -> BenchmarkPage` is the single publication gate (results file parses with schema `called-it/benchmark-prelim/1`; point in time passed on every NBS row; ≥ 3 `Verdict: PASS` city-days in `data/reconciliation_audit.md` whose CLI high equals the JSON's), never raises, fails closed to "In progress"; `parse_audit`; `arm_grid` groups arms into the 2 × 2. Reads files only (no DB). |
| `app/services/replay.py` | Blind Replay (SPEC §5.10, D-010): `load_deck`/`parse_deck` validate the JSON (fail closed, `ReplayDataError`); `prompt_for` builds the pre-answer `ReplayPrompt` from `visible_before_answer` only (no date/baseline/high/outcome fields exist on it); `answer(deck, item_id, p, answers)` → `ReplayStep` (reveal + next prompt, or reveal + summary; bad input re-asks, out-of-step history restarts); `reveal_for` scores with `core.scoring.score_forecast` on the stored `p_ref`; `summarize` gives mean Brier/edge. |
| `app/templates/` | `base.html` (nav, `head_extra` + `banner` blocks, footer attribution), `index.html` (Blind Replay landing + text panel), `live.html` (T10), `me.html` (T10), `about.html`, `changelog.html`, `coming_soon.html`, `proof.html`, `leaderboard.html` (T18); partials: `replay_banner` (REPLAY), `replay_body` (one step: reveal, then question or summary, or the paused notice), `replay_question`, `replay_reveal`, `replay_summary`, `building_banner`; T10: `live_banner` (LIVE), `live_body` (note, reveal, then question / round done (+ the waiting-city note, T14) / paused), `live_question` (renders a `Prompt` only), `live_reveal` (a `Reveal`), `scorecard` (a `Scorecard`), `nickname_form`, `text_panel` (WEB-4); T18: `share_block` (WEB-8, after the replay summary and on live "Round done"), `proof_feed`, `proof_models` ("coming" until T08). `app/static/share.js`: Copy (clipboard API, `execCommand` fallback) and native Share where available, by event delegation (works after htmx swaps). |
| `app/static/site.css` | Base styles (18 px root font) that keep pages legible even without the Tailwind CDN; replay cards with large type and ≥ 44 px touch targets. |
| `app/static/replay.js` | Keeps the replay slider, number box and quick picks in sync (event delegation, survives htmx swaps); the live round's form uses the same data attributes. Optional: the number box works alone. |
| `app/core/reference.py` | `p_ref(anchor_f, threshold_f, *, sigma_floor_f, continuity, members=None) -> Reference`: the single baseline entry point (SPEC §5.3). No members → Normal form `1 − Φ((T − c − x̂)/σ_floor)`. Members (`EnsembleMembers`: ECMWF and GEFS float tuples, either may be empty; non-finite or missing values rejected) → per-model demeaning (`demeaned_anomalies`), `σ_a` ddof 0 (`pooled_sigma`), recentering on `x̂` with the floor factor `max(σ_a, σ_floor)/σ_a` (`floor_scale`, `recentered_members`), `P_ref` = share of recentered members ≥ `T − c` (`count_reaching`, 1e-9 °F tie tolerance), untouched `k_raw`/`P_raw`, `inter_model_gap`; `σ_a < 1e-9` → Normal form with the raw count kept (D-016). One family alone works the same (M = 31 or 51). `Reference` mirrors the `forecast_snapshots` columns (`method` = `members`/`normal`). Also `p_ref_normal`, `normal_cdf`, σ priors (`sigma_floor_for`) and `continuity_for`. |
| `app/core/thresholds.py` | `pick_threshold(anchor_f, band, p_of_threshold)` → `ThresholdPick` or `None` (SPEC §5.4): candidates `⌊x̂⌋−2…⌈x̂⌉+3`, valid `[0.15, 0.85]`, closest to the band target, ties → lower `T`. `band_for(date, slot)`, `question_slot(code, h1_index)`. Takes a `p_of_threshold` callable so it works for both reference forms. |
| `app/core/parser.py` | `parse_probability(text) -> Parsed(value, reason)` (SPEC §5.5, D-005). Regex + `Decimal`, no LLM. |
| `app/core/quiet_hours.py` | T09, pure: `QuietHours` (`contains` for `[start, end)` wrapping midnight, `release_at`, `label`), `parse_quiet_hours` (`HH:MM-HH:MM`, America/New_York). |
| `app/core/wording.py` | T12, pure: `BANNED_WORDS` / `has_banned_word` (I5) for the SMS builder (kept out of the scanned copy files). |
| `app/core/benchmark.py` | Benchmark math (T20, pre-registered in `docs/benchmark_preregistration.md`): point in time (`eval_ts_utc` 13Z, `run_init_utc` 00Z, `assert_point_in_time` raises `PointInTimeError` unless run + 6 h ≤ eval; climatology dates < 2026-12-01; observations before the target), `Bins` (K = 20, 2 °F, open tails, center = rounded climatology median; binary event `high ≥ c`), `climatology_sample`/`empirical_bin_probs`, `stat_baseline` (bias-corrected N(x̂+mean e, sd e) and raw N(x̂, rmse e), ≥ 20 pairs, σ ≥ 1 °F), `normal_bin_probs` (half-degree correction), `rps`, `brier`, `model_prompt`/`parse_bin_answer` (Nebius elicitation, strict), `date_clustered_ci` (10,000 date resamples, seeded). |
| `app/core/scoring.py` | `daily_high_outcome(high, T)` (T09: `1[high ≥ T]`, integers only), `hourly_temp_outcome(temp_f, T)` (T15: `1[temp_f ≥ T]` on the decimal METAR reading, no continuity correction), `brier`, `edge`, `score_forecast(p, y, p_ref, p_raw, model_ps) -> ForecastScore` (mirrors `scores`), `aggregate_leaderboard(ScoreEntry...) -> [LeaderboardRow]` (mean edge desc, ties → more settled, provisional < 10; D-006). |
| `app/stations.py` | Station registry (SPEC §5.1, T01): `Station` (id, city, NWS name, time zone, CLI PIL, lat/lon, elevation, short `label` for the facts line, T07) for KNYC, KMDW, KMIA, KLAX, verified against `api.weather.gov/stations/<ID>`; `GAME_STATIONS` (KNYC, KMDW); `get_station` (KeyError on unknown ids). σ priors stay in `core/reference.py`. |
| `app/timeutil.py` | `as_utc` (rejects naive), `local_midnight_utc`, `next_local_midnight_utc(day, tz)` (the CLI "final" boundary, SPEC §5.7), `iso_utc`. |
| `app/data/iem.py` | IEM URLs + pure parsing (T03): CLI JSON rows (`parse_cli_payload`, `cli_product_time`, `is_final_cli`, `settled_high`), raw CLI bulletin (`parse_cli_text`), NBS MOS rows (`parse_nbs_payload`, `nbs_daytime_max` = `txn` at 00Z, D-007) and the replay point-in-time run (`select_replay_run`, D-008). T06: `CliRow.is_final_for(day, tz)` (+ `high`, `product_id`), `NbsRun` (`daytime_max`) via `parse_nbs_runs`, async `fetch_cli_rows` (15-min cache per station, SPEC §5.7) and `fetch_nbs_runs`. |
| `scripts/build_benchmark.py` | T20: `--fetch` (read-only GETs: IEM NBS 00Z runs Nov 1–Dec 16, IEM CLI JSON, ACIS `maxt` 1996–2026 → trimmed `data/benchmark/inputs_g16.json`); default build (stored inputs + optional `model_answers_g16.json` → `data/benchmark/prelim_g16.json`, stops on lookahead or CLI/ACIS disagreement); `--check` (rebuild equals the committed JSON, point in time on every row); `--models --model 'id\|Name\|release'` (Nebius arms via OpenAI-compatible `/chat/completions`, one retry, raw text kept; needs `NEBIUS_API_KEY`). |
| `scripts/build_replay_v1.py` | Builds `data/replay/blind_replay_v1.json` + `docs/replay_v1_handcheck.md` from `tests/fixtures/iem/` (offline); `--fetch` refreshes the fixtures (read-only GETs); `--check` validates the committed JSON offline (schema, recomputed `p_ref`/`T`/band, NBS and CLI agreement, final-CLI rule, exact rebuild) — T03's extra gate. Selection rule: D-009. |
| `scripts/spike_linq.py` | T11 spike (network, **GET only**; `--offline` skips the network): settings and sandbox expiry, then auth (401 without the bearer), webhook event types, the line(s), subscriptions (no listed secret), chats, the newest chat's message shape, the contact card, and whether `LINQ_PHONE_NUMBER` is the line. Prints counts, field names and enum values only. Its pure helpers (`validate_*`, `idempotency_key_ok`, `standard_webhook_signature`, `redact`, `phone_free`) run offline in `tests/test_linq_fixtures.py`; `tests/linq_fakes.py` loads `tests/fixtures/linq/` with fictional phone numbers and signs bodies. Contract: `docs/api-notes/linq.md`, D-030. The client/webhook/bot are T12's. |
| `scripts/spike_weather.py` | T01 spike (network, read-only GETs): checks every SPEC §7 weather source for KNYC/KMDW and refreshes `tests/fixtures/{openmeteo,iem,nws,awc,acis}/`; `--no-write`, `--only`. Its pure validators (`validate_*`, `report_kind`, `tgroup_temp_c`, `member_columns`, `cross_check_nws_awc`) are reused offline by `tests/test_fixtures.py`. Production adapters are T06's. |
| `data/benchmark/` | T20: `inputs_g16.json` (trimmed inputs, the build's only source), `prelim_g16.json` (results: design, point-in-time summary, arms, comparisons, caveats, verified citations, one line per city-day), later `model_answers_g16.json`. `data/reconciliation_audit.md` is the BENCH-5 hand audit the gate reads. |
| `data/replay/blind_replay_v1.json` | 3 Blind Replay items (KNYC Dec 14, KMDW Dec 14, KMDW Dec 15) with `visible_before_answer` (the only fields a page may show before the answer). Loaded once at startup by `app/services/replay.py`. |
| `data/changelog.yaml` | Public changelog (PROG-1), rendered at `/changelog`; its newest entry is `/version`'s `version` (D-001). v1 added in T04. |
| `scripts/check_invariants.py` | SPEC §9 scans (frozen after T00; T22 may only add checks). See D-003. |

## Request flow

```
browser ─► FastAPI router (app/channels/web.py) ─► Jinja template (app/templates) ─► HTML
Railway health check ─► /healthz ─► app.db.ping(engine) ─► SELECT 1 on DATABASE_URL
autopilot deploy check ─► /version ─► sha from RAILWAY_GIT_COMMIT_SHA, version from data/changelog.yaml
anyone ─► /status (page) · /status.json ─► build_status: job_runs, freshness records, model_snapshots, webhook_events,
           players (counts), app_kv (Open-Meteo counter, alert state), S0 progress ─► no error text, ids or numbers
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
every 5 min (leader): alerts_check ─► failing_jobs (registered, latest finished run failed, streak ≥ 2)
                    ─► last delivered alert for that job < 1 h ago? hold ─► no ALERT_WEBHOOK_URL? log only
                    ─► POST (Discord/Slack/ntfy) ─► 2xx: app_kv alert_state:<job> ─► else job fails, retried in 5 min
```

## Live slate and lock/reveal (T07)

```
refresh_forecasts (20 min; 30 s after start) ─► refresh_inputs (T06) ─┐
roll_slate (5 min) ───────────────────────────────────────────────────┼─► slate_transaction (process lock + 1 commit)
                                                                      │
   refresh_slate: open questions ─► usable_inputs(station, target, now) ─► usable? ─► p_ref(T fixed) ─► hash changed?
                                                                          │ no: keep last snapshot   └─► snapshot vN+1
   roll: close_due (now ≥ noon local) ─► cold-front guard ("today" + freshest NBM max < noon → close, deadline = now)
         ─► per code (D1 KNYC, D2 KMDW) without an open question: choose_daily_target ─► usable inputs ─► pick_threshold
            (band by date + slot) ─► Question + snapshot v1 │ else paused (reasons → roll_slate fails → alert)
   new snapshots ─► trigger_refresh_models hook (T08 fills it)

channel (web T10 / SMS T12) ─► play.next_step ─► open_round ─► prompt (latest snapshot ≤ now; no hidden fields)
answer + lock_ts (request time / webhook received_at) ─► play.lock
   ─► already locked? shadow? settled/void? lock_ts > deadline? ─► LockResult(closed | already_locked | unavailable)
   ─► Forecast(snapshot ≤ lock_ts, prompt snapshot checked, model snapshots ≤ lock_ts, crowd of others at lock)
play.reveal(forecast) ─► visible_numbers (THE gate) ─► Baseline · Raw k of M (family note) · AI picks · Crowd (n ≥ 3)
   + Facts (NBM value/run at lock, "(was X°F at prompt)" when moved ≥ 1 °F, station label)
admin ─► POST /admin/seed-shadow (S0: closed, shadow, snapshot from usable inputs or anchored at T) · GET /admin/shadow
```

## Web live round and My calls (T10)

```
request ─► ReceivedAtMiddleware: scope.state.received_at = app clock (the web lock_ts)
GET /live ─► web_player(ci_player cookie)? ─► play.next_step ─► live.html (LIVE banner): Prompt form (question_id,
             prompt_snapshot_id, ref) │ round done + ETA │ paused notice (no open question, OPS-4); no player created
POST /live/answer ─► question exists, not shadow? ─► parse_probability(p) (same parser as SMS) ─► invalid: same prompt
             + note ─► ensure_web_player (mint token on first lock) ─► play.lock(lock_ts=received_at, channel=web)
             ─► locked/already locked: play.reveal │ closed: "closed at …" │ unavailable ─► play.next_step
             ─► partials/live_body (htmx) or live.html; Set-Cookie ci_player (HttpOnly, Lax, Secure in prod, 30 days)
GET /me ─► history.player_history: waiting (play.reveal + ETA) · settled (leaderboard.scorecard) · void ─► me.html
POST /me/nickname ─► core.nickname.clean_nickname ─► store (player created only for a real nickname)
GET /qr.svg ─► segno SVG of sms:<LINQ_PHONE_NUMBER>?&body=PLAY, built once at startup (404 without a number)
```

## Settlement, scoring and texts (T09)

```
settle_daily (15 min) ─► due_daily_questions (daily, open/closed, unsettled, now ≥ 01:00 local next day; S0 too)
   ─► per station/year: iem.fetch_cli_rows (14-min cache, raw payload stored) ─► cli_reading: row for the day?
      product ≥ next local midnight (final, not the preliminary)? integer high? ─► Reading(iem_cli, product id/ts)
   ─► none and now ≥ 01:15 local + 6 h ─► acis.fetch_maxt ─► Reading(acis) │ else waiting (late → job fails)
   ─► slate_transaction: settle_question ─► settlements (unique) ─► y = 1[high ≥ T]
         ─► score_forecast_row for every forecast: snapshot_id (lock time) → BS, BS_ref, BS_raw, BS per model at lock
         ─► status settled ─► queue_settlement: eligible SMS players → message_log settle-{q}-{p} held|pending
   ─► notify.dispatch_due (outside 23:00–07:30 ET) ─► notifier.send_settlement(scorecard) ─► sent | failed | skipped
   ─► job fails if a source failed, a question is late, or an ACIS settlement is < 1 h old (OPS-3 sees 2+ failures)
flush_held_messages (5 min) ─► dispatch_due (held texts go out at 07:30 ET with their stored keys)
leaderboard ─► settled non-shadow questions only ─► players (origin=player, cohort) · Baseline · Raw · models · Crowd
admin ─► seed-shadow&tester_p · shadow/attach-testers (scores at once if settled) · settlements/{id}/resend[?force=1]
```

## Leaderboard, text feed and share block (T18)

```
GET /leaderboard ─► leaderboard.board_page(models, cohort)
                    ├─ board_rows: player scores (cohort, origin=player, settled non-shadow) + reference_entries
                    │              (Baseline, Raw sims, models, Crowd at the lock deadline) ─► one aggregate_leaderboard
                    ├─ cohort_counts (settled) · joined_counts (≥ 1 live call, per cohort/channel)
                    └─ waiting_models (configured, no scored pick: "coming" until T08)
GET /proof, /api/turns ─► proof.text_feed: message_log inbound rows ─► first reply in-{id}-1 sent? ─► channel from
                    webhook_events.payload.data.service · typing/tapback rows (player, question) · question state
                    (no probability, no player, no text; shadow and unanswered texts dropped)
replay summary / live "Round done" ─► share.replay_share | share.live_share ─► share_block.html (+ share.js)
```

## H1 fixed-hour question (T15)

```
refresh_forecasts (20 min) ─► refresh_inputs (NBM + families) ─► observations.refresh_observation(KNYC):
   AWC /api/data/metar (hours back) + NWS /stations/KNYC/observations (start/end) ─► merge (AWC text first, D-014)
   ─► latest routine T-group report ≤ now ─► app_kv latest_obs:KNYC (newer or COR only) ─► refresh_slate
roll (5 min, inside refresh_slate too) ─► close_due (H1 at target − 2 h) ─► _roll_h1: none open?
   ─► next_h1_target (9 AM / 3 PM / 9 PM ET, first deadline > now) ─► usable_inputs(KNYC, target hour)
      + usable_observation (≤ 3 h) ─► pick_threshold (σ_floor 1.5, c = 0, band slot 2 + index)
      ─► questions(H1, hourly_temp) + snapshot v1 (obs_time_utc, obs_temp_f, hash incl. obs) │ else paused[H1]
refresh_open_snapshots ─► H1: new obs or inputs ─► snapshot v(n+1) ─► new_snapshots ─► refresh_models hook (T08)
play.open_round ─► H1, D1, D2 ─► prompt (NBM for that hour + latest obs) ─► the same snapshot feeds the models
settle_h1 (5 min) ─► due_h1_questions (now ≥ target + 10 min, unsettled) ─► fetch_reports(target − 30 … target + 5)
   ─► h1_reading: closest routine T-group report (ties → earlier) ─► settle_question: y = 1[temp_f ≥ T] ─► scores
      ─► texts (Settled: NYC 3 PM EST … = 42.08°F (NWS METAR) -> YES) ─► dispatch_due
   ─► none: now < target + 90 min → wait │ ≥ +90 and a feed answered → void_question (no scores, no texts)
      │ ≥ +90 and both feeds down → wait, late (job fails) ─► job also fails 15 min after a void (one alert)
```

## Text bot (T12)

```
Linq ─► POST /webhooks/linq?version=2026-02-03 (raw body)
   ─► verify Standard Webhooks signature (env or app_kv secret, ±5 min) ─✗─► 401
   ─► JSON object? ─✗─► 400
   ─► webhook_events insert: webhook_id = event_id (unique), (event_type, message_id) unique, payload sanitized
      (handles → salted hashes), received_at = request arrival (= the SMS lock_ts) ─dup─► 200 {duplicate}
   ─► 200 {ok} ─► BackgroundTasks: LinqBot.process_event   (process_webhooks sweep every 60 s for leftovers)
process_event ─► per-chat lock ─► claim pending→working ─► version 2026-02-03? type?
   message.failed ─► message_log row failed │ message.delivered ─► done │ other ─► skipped
   message.received ─► inbound? ─► is_group (null → GET /chats/{id}, failure → error, retried by the sweep)
      group ─► GROUP copy once per chat (app_kv linq_group:<hash>) ─► silence
      1:1 ─► plan_inbound (one transaction): player by chat id | salted phone hash | new
         new: STOP → stopped + STOP │ cap full & no judge keyword → capped + CAPPED │ CONSENT+Q (no link) [+ keyword reply]
         STOP family → stopped + one STOP (override_optout) │ stopped → silence until PLAY/START
         capped → PLAY (room or judge) / WEB / CAPPED │ PLAY [TAG|judge] / HELP / RULES / SCORE / WEB / FEEDBACK
         answer → parse_probability ─✗─► ASK_NUMBER once per question
                ─► play.lock(lock_ts = received_at, prompt snapshot) ─► reveal (lock-time snapshot, models ≤ lock_ts)
                ─► next_step (records the next prompt)        CLOSED/unavailable/already locked → note + next
         ─► message_log: inbound row + outbound rows `in-{message id}-{n}` (pending)
      ─► execute: unhealthy chat? ─► nothing (except STOP) │ typing ─► tapback (iMessage/RCS) ─► Msg 1 ─► Msg 2
         each send: body key in-{id}-{n}; retries reuse it; 403/2024 → stopped; other 403 → BLOCKED; 429 → Retry-After
settlement texts ─► notify.dispatch_due ─► LinqNotifier.send_settlement ─► SETTLEMENT copy, key settle-{q}-{p}
admin ─► POST /admin/linq/ensure-webhook ─► list → reuse exact URL | create → signing_secret → app_kv (never returned)
       ─► line check: LINQ_PHONE_NUMBER in GET /phone_numbers? no → hide panel, sms: link, QR (kept across restarts)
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

## Preliminary benchmark data flow (offline build, T20)

```
IEM NBS 00Z run of D (txn @ 00Z D+1) ─► x̂ ──────────────┐   assert run + 6 h ≤ 13:00Z D (every row and window run)
NBS 00Z of D−30…D−1 + ACIS maxt ─► errors e ─► stat_baseline ─► N(x̂+ē, sd) / N(x̂, rmse) ─► 20 bin probs
ACIS maxt Dec 1996–2025 ± 7 d ─► sample ─► median → c, Bins(c) ─► climatology bin shares        │
IEM CLI final high (= ACIS, else stop) ─► outcome bin, 1[high ≥ c] ─────────────────────────────┤
Nebius answers (optional, raw text re-parsed) ─► model bin probs ──────────────────────────────┘
   ─► RPS + Brier per city-day ─► date-clustered bootstrap CIs (arms, paired comparisons) ─► prelim_g16.json
startup: prelim_g16.json + data/reconciliation_audit.md ─► benchmark.load_benchmark (gate) ─► /benchmark
```

## Tests

`tests/conftest.py` builds `Settings(_env_file=None)` with a temp SQLite file and an empty changelog, so tests never
read the developer's `.env`; an autouse fixture sets `SCHEDULER_ENABLED=false`, so no test starts background jobs
unless it asks. Suites: health/version (incl. refusing to boot without a DB), pages (nav, attribution, banned words), config + DB URL;
T05 backbone (`test_db.py`: `UTCDateTime` UTC-aware on SQLite and Postgres-dialect binds, every §4 table/column/index,
Postgres DDL compiles, migrations twice + a column-adding migration, drift check by dropped/omitted column and at app
boot; `test_lease.py`: one winner, renewals, expiry takeover, release, 8 concurrent claimers; `test_jobs.py`: registry,
`job_runs` rows, failure streaks, async jobs, follower skip, lapsed lease, broken bookkeeping, secret redaction,
scheduler wiring and lifespan start/stop; `test_status_admin.py`: `/status.json` jobs and admin 401/200;
`test_raw_store_privacy.py`: raw payloads, cache lookup, credential refusal, E.164 + salted hash;
`test_db_postgres.py`, `live`, opt-in via `TEST_POSTGRES_URL`),
changelog parsing, deploy files, invariant checker; core math (`test_core_*`: hand-computed
Normal values, threshold tables, the §5.5 parser table + property test, Brier/edge, leaderboard; ensemble members in `test_core_reference_members.py`: bimodal vs one pooled mean, spread floor, `σ_a = 0`, continuity and float-noise ties, GEFS-only/ECMWF-only, raw counts, agreement with the Normal form on large normal samples, random-ensemble properties, the recorded T01 ensembles); IEM parsing
(`test_iem.py`: final-CLI timestamps, bulletin cross-check, NBS `txn`, point-in-time run) and the replay data
(`test_replay_v1.py`: committed JSON = fresh build, hand values, outcome-blind selection, `--check` tamper cases);
Blind Replay service (`test_replay_service.py`: deck validation fails closed, `ReplayPrompt` has no hidden field,
percent input, history round trip and tampering, Brier/edge/summary by hand) and web (`test_replay_web.py`: landing,
blind scan of every pre-answer card for each item's date/baseline/high/outcome/sources, reveal with both Brier scores,
summary after 3, reload resets, no-JS full page, bad input, paused deck); display formatting (`test_formatting.py`); weather adapters (T06: `test_inputs.py` — freshness rules incl. stale ECMWF → GEFS only, both stale → unusable, frozen meta.json → usable with `latest (fetched HH:MMZ)`, per-run/per-cycle caching, fallbacks, call counter, point in time; `test_openmeteo.py` — NBM/ensemble/meta parsing, run-label rule, interpolation, whole-day coverage; `test_metar.py` — T-group forms, exact °F, routine rule, AWC/NWS merge, settlement window; `test_adapters.py` — retries/backoff, raw store cache, CLI final-product rule and 15-min cache, NBS, NWS/AWC/ACIS; `test_weather_live.py`, `live`: one real call per source); live slate and play (T07: `test_slate.py` — target rule table for both zones, rollover at local noon ET/CT, one open question per code across a morning of rolls, cold-front guard at opening, on an open "today" question (deadline moved), from a fresh NBM while ensembles are stale, and never on tomorrow questions, no reopening of a day that ran, band cycling and closest-to-target `T`, snapshot v1 fields, fail closed (no data, stale NBM, no family, no valid `T`, unknown station), single-family labeled snapshot, `gfs_seamless` named GFS, unchanged inputs → no version, new run → v2 with the same `T`, kept snapshot while unusable, the jobs on the fake Open-Meteo incl. the model hook and failure/paused reporting, `start_after`, concurrent rolls; `test_play.py` — prompt fields, SMS prompt recording, unique lock and the savepoint race, probability bounds, queued pre-deadline answer after `roll_slate` closed the question, inclusive deadline, settled/void/shadow refusals, lock-time snapshot alignment with the drift note (float-noise pair), foreign/future prompt snapshots, AI picks at `model_ts ≤ lock_ts`, crowd n ≥ 3/provisional/excluding testers and later locks, the gate, next step order/complete/paused; `test_blind_routes.py` — every GET route (walked from the app, incl. admin without a token, with and without the player cookie and `HX-Request`) scanned for every format of every hidden value, plus scanner self-tests and a deliberately leaky route that must be caught; `test_admin_shadow.py` — S0 auth, fallback and live snapshots, idempotency, listing, never reaching players); settlement and scoring (T09: `test_settlement.py` — preliminary CLI ignored, final settles (incl. exactly at local midnight, both zones), missing high/row waits, outcome table, poll start and fallback times, Brier/edge per forecast against the lock-time snapshot and model picks, idempotence, IEM errors, ACIS fallback only after 6 h, labeled, alerting twice then recovering, late + ACIS missing; `test_notify.py` — quiet-hours window/release/fallback, held at 01:30 ET and released at 07:30 ET, sent at once outside, STOP/web/chat-less never texted, honest `NullNotifier`, failed sends, resend and forced tester resend, once per player per question; `test_leaderboard.py` — ordering, tie-break, provisional, Baseline/Raw/model/Crowd rows, cohorts, shadow excluded everywhere; `test_shadow_testers.py` — `tester_p`, fallback-snapshot S0 scored after settlement, `attach-testers` scoring at once, `admin_shadow` refused on live questions, resend routes; `test_settlement_e2e.py` — `refresh_forecasts` → locks → `settle_daily` → scores → leaderboard → texts held then released); web live round (T10: `test_web_live.py` — cookie identity (no player on GET, minted token, HttpOnly/Lax/Secure in prod, never adopting a made-up token), lock → reveal → next via plain posts and htmx, request-receipt `lock_ts` (an answer arriving 1 s before the deadline locks), parser parity, first answer stands, bad input re-asks, post-deadline refusal with the next question, lock-time snapshot + drift note, paused notice, shadow/unknown questions, `?ref=`, `/me` waiting and settled scorecards after `settle_daily` on the recorded CLI (Brier/edge by hand), web = SMS scores, nickname flows, text panel + `/qr.svg` and hidden without a number; `test_web_live_blind.py` — every GET route rescanned after a web lock; `test_core_nickname.py`); ops (T16: `test_alerts.py` — quiet after one failure, one ≤ 10-line post after the second in a row with job/error/streak/since/last success/`/status` link, recovery, a run in progress, retired jobs, hourly limit per job incl. exactly 1 h, failed post retried, network error without the URL, no URL → logged only, Discord/Slack/ntfy formats, ASCII title, error cleaning, `/admin/alerts/test` 401/409/200/502 and on `/status`; `test_status_page.py` — page without login, footer link, every source per station, Nebius and Linq rows, jobs without error text, labels, Linq expiry parsing and copy, contact count `X / 70` with 25 reserved, usage today, S0 progress without numbers, JSON sections without secrets, 503); recorded weather fixtures (`test_fixtures.py`: every T01 fixture parses with the fields later code uses, station registry = NWS metadata, NWS routine rule = AWC `metarType`, ACIS = CLI highs, real afternoon preliminary CLI rejected by the final-product rule, hourly vs native ensemble maxima); the recorded Linq contract (T11, `test_linq_fixtures.py`: 2026-02-03 webhook fields incl. group, SMS and old-version payloads, Standard Webhooks signing against the published test vector, the idempotency-key rule, send-body part rules, tapbacks, effects, error envelopes, subscriptions without a listed secret, and a spike script that can only GET, checked offline with `respx`). Linq bot (T12: `test_linq_bot.py` — onboarding CONSENT+Q in one link-free message, PLAY tag, WEB as its own link message, paused onboarding, lock → typing → tapback → reveal → next with `lock_ts = received_at`, SMS without tapback, round done with the results time after quiet hours, ≤ 6 lines and ≤ 3 per inbound, ASK_NUMBER once, first answer stands, two quick texts, CLOSED, a queued pre-deadline answer swept after a newer snapshot (reveal = lock-time numbers), STOP once then silence, opt-out words, keywords, #71 capped + WEB, judge keyword (env value, tester, never stored), group once, `is_group: null` lookup and retry, 403/2024 and other 403, CRITICAL, duplicate deliveries, re-run with the same keys, sanitized payloads, other versions/echoes, `message.failed`, settlement texts held to 07:30 ET and sent once, skipped for stopped/blocked, `/proof` counts; `test_linq_webhook.py` — signatures valid/stale/future/tampered/missing/multi/raw bytes, no secret, `app_kv` secret, 200 when processing fails, sanitizing, ensure-webhook create/reuse/warnings/errors/no secret anywhere, line check; `test_linq_client.py` — key in the body, retries reuse it (5xx, timeout, 429 `Retry-After`), 403 kinds, no token in errors, per-chat limit, typing/reaction/lookup, message rules; `test_linq_migration.py` — migration 4 on a T11 database). v2 fixes (T14: `test_v2_fixes.py` — chatter after the last lock vs texts that try an answer, `tries_an_answer` table, ASK_NUMBER unchanged before a lock, `waiting_cities` (one city missing, both open, past deadline before the roll, paused, shadow rows), the waiting line by text (≤ 4 / ≤ 6 lines, PLAY once the city opens) and on `/live`, and the v2 changelog entry on `/changelog`). H1 (T15: `test_h1.py` — next target and lock across the day
boundary, New Year and DST; opening on the hourly anchor with 82 members, `σ_floor` 1.5, `c` = 0 and the observation;
the 9 PM → tomorrow 9 AM roll; H1 first in the round; fail closed without/with a stale observation or forecast inputs;
parity of prompt facts and the snapshot facts models read, a new observation → v2 for the model hook, daily hashes
unchanged; routine vs SPECI (AWC and NWS styles), T-group with/without dew point and negatives, a report without a
T-group, closest report, ties, window edges; outcome without correction; not polled before target + 10 min, waiting
up to +89:59 and void at +90 (no scores), late reports, both feeds down never void, NWS alone, scores and one text with
the H1 settlement line, the job failing after a void; `/me` void and leaderboard; end to end on the recorded METARs
(AWC fills NWS's blank 13:51Z text) and the NWS-only wait; observation refresh and replace rules; text + web copy;
a blind scan of every GET route with an open H1). `FakeMetarFeeds` in `tests/weather_fakes.py` answers both feeds.
Leaderboard, feed and share block (T18: `test_leaderboard_page.py` — players and Baseline/Raw/Llama/Crowd ranked
together with shared ranks for ties, forecaster badges, Provisional only under 10, the testers view, service rows =
T09 player rows, counters checked against independent SQL, empty states; `test_proof_feed.py` — real bot round trips
(iMessage lock with typing + tapback, SMS without tapback, joins), page and `/api/turns` free of numbers, chat ids,
text and probabilities (also after settlement), last 10, STOP silence and failed sends left out, group guard kept,
shadow dropped, reply time from hand-built rows, unknown service, sender counts vs the DB; `test_share_block.py` —
replay and live share text, never mid-round or when paused, no nickname/vote/phone/number in the live text,
`PUBLIC_BASE_URL` and request fallback, `share.js` served; `test_board_proof_blind.py` — `/proof`, `/api/turns`,
`/leaderboard` (both cohorts, htmx, four cookies) scanned with open questions, locks and feed rows present, plus a
deliberately injected baseline that the scan must catch).

## Weather inputs (T06 adapters; sources verified in T01)

```
refresh_inputs (T07's refresh_forecasts job, async, shared client):
  meta.json ×3 (NBM, ECMWF, GEFS domains) ─► per station:
    NBM: new settled run? (else hourly if meta.json down/stalled) ─► /v1/forecast ncep_nbm_conus ─► meta.json again
         ─► label run only if both reads agree + settled (D-011) ─► fails & data ≥ 2 h old? ─► gfs_seamless fallback
    ECMWF / GEFS: new settled cycle or data ≥ 3 h old? ─► /v1/ensemble (one family per call, D-013)
  every response ─► raw_payloads;  every Open-Meteo call ─► app_kv openmeteo_calls:<day>
  success (parses, covers today+tomorrow / ≥ 90 % member columns) ─► app_kv weather_state:<source>:<station>
usable_inputs(session, station, target, now)  [stored data only]
  NBM: fetched ≤ 3 h, covers target ─► x̂ (daily max + argmax, or the H1 hour) ─┐
  each family: fetched ≤ 6 h, cycle ≤ 24 h, ≥ 90 % members for target ────────┴─► UsableInputs ─► core.reference.p_ref
AWC /api/data/metar ┐ metar.merge_reports (AWC text first, D-014) ─► latest_routine (H1 prompt) / closest_routine (T15)
NWS /observations  ─┘ routine = METAR prefix or SLP group (D-012); temperature only from the T-group
IEM CLI JSON (fetch_cli_rows, 15-min cache) ─► CliRow.is_final_for (T09);  ACIS fetch_maxt ─► labeled fallback (T09)
```
