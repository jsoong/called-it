# Backlog

Out-of-scope ideas and leftovers, one line each with the reason. Pick up only when a card asks or there is slack.

- Starlette 1.x warns that `TestClient` on `httpx` is deprecated (suggests `httpx2`); revisit if a release removes
  support. Warning only; tests pass. (T00)
- Friendly 404 page with the site nav, so a mistyped URL is not a bare JSON error (NFR-11 "no empty states"). (T00)
- Self-host the Tailwind build if the CDN slows first paint past 3 s (WEB-1); `site.css` already keeps pages legible
  without it. (T00)
- Parser: a European decimal comma (`"0,65"`) reads as two numbers → `ambiguous` (one re-ask). Accept it only if
  real players send it. (T02)
- Parser: numbers glued to letters on the left (`"Q2: 70"`) count as tokens → `ambiguous`. Fine while prompts never
  show such codes; revisit if SMS copy starts showing `D1`/`H1`. (T02)
- `next_local_midnight_utc` uses wall-clock midnight; the CLI climate day is local *standard* time, so in summer it
  ends at 01:00 daylight time. Irrelevant for a December event; fix before reusing settlement in DST. (T03)
- Blind Replay v1 has no item from Dec 16 (the outcome-blind rule filled all bands by Dec 15). v2 (T19) adds Friday
  rounds anyway. (T03)
- Look at the Blind Replay on a real phone and a projector (T04 ran headless: layout checked in HTML/CSS and tests
  only); tune spacing if anything wraps badly. (T04)
- Weekday/month names in replay dates come from `strftime` (`%a`, `%b`), i.e. the process locale (C/English on
  Railway). Use fixed English names if a host ever sets another locale. (T04)
- Self-host htmx next to the Tailwind item if the CDN is slow; the replay already works without JavaScript (plain form
  posts get the full page). (T04)
- Re-run `python scripts/spike_weather.py --no-write` (network, read-only, ~30 s) on Friday morning before the first
  live round, to catch API drift (field names, ensemble member counts, NWS/AWC changes) while there is still time. (T01)
- Open the NBM text card on vlab.noaa.gov from a normal browser to double-check D-015's 12Z→06Z `txn` window (the
  page answers 403 to fetch tools; the window comes from a search quote). (T01)
- When a snapshot has members but `σ_a < 1e-9` (`method="normal"` with `members_used > 0`), log and alert once: every
  member of a family being identical almost surely means a broken payload. Core only falls back (D-016); T07 logs a
  warning where snapshots are written (`slate.write_snapshot_if_changed`); the alert itself is T16's. (T02B)
- Prune `job_runs`: `lease_heartbeat` adds ~2 rows a minute per process (~23k by Dec 25). Harmless for Postgres and
  `/status`, but a daily job could drop heartbeat rows older than 2 days. (T05)
- Run `tests/test_db_postgres.py` (`-m live`, `TEST_POSTGRES_URL` = a scratch Postgres) once: T05 had no Postgres
  locally, so the Postgres path is covered by DDL compile tests and the deploy's `/healthz` only. (T05)
- Raw payload growth: every IEM CLI poll stores the whole-year file (~440 KB) at most every 15 min per station while
  settlement waits, plus ~50 small Open-Meteo/meta rows an hour. Fine for the event (tens of MB); dedupe identical
  bodies or prune old rows if it runs longer. (T06)
- NWS observations: only the first page is read (windows are a few hours, one page). Follow `pagination.next` if a
  caller ever asks for a day or more. (T06)
- Alert once per `gfs_seamless` or single-family episode (OPS-3): T16's `/status` shows the fallback model per station,
  but only failing jobs page; a degraded-but-working source doesn't. (T06; `/status` part done in T16)
- Show why the live round is paused somewhere friendlier than `/admin/jobs` (today the `roll_slate` error names the
  reasons per code): e.g. a small `GET /admin/slate` with open questions, snapshot ages and `usable_inputs` reasons. (T07)
- An open question can sit on an old snapshot for hours when the ensembles stay down (> 6 h): the numbers are real and
  labeled with their run, but `/live` (T10) could add "forecast from N h ago" when the snapshot is older than ~6 h. (T07)
- ~~Reveal crowd (other players at lock time, D-022) and T09's leaderboard Crowd row (all forecasts on a settled
  question) are different numbers by design; say so on `/about` when the leaderboard ships.~~ Said on `/leaderboard`
  ("How the board works") in T18; `/about` could repeat it. (T07)
- `forecasts.created_at` is the processing time (real clock), `locked_at` the receipt time: useful to measure SMS
  worker lag on `/proof` (T18) if anyone wants it. (T07)
- ~~`GET /admin/export/evidence` (USR-4, SPEC §6.3) isn't built yet; `leaderboard.cohort_counts` already gives the
  outside/tester totals with shadow questions excluded. Add daily new/active players and consented quotes there.~~
  Built in T23 (D-039). (T09)
- An admin way to void a daily question whose official high never arrives (IEM and ACIS both missing): today
  `settle_daily` keeps failing for it, which is the right alarm but has no clean exit. (T09)
- `GET /admin/settlements` listing every settlement with its source and text counts would make Saturday-morning checks
  quicker than reading `/admin/shadow` + `/admin/jobs`. (T09)
- T16: alert text for `SettlementNeedsAttention` could link the affected question; the job error already names it. (T09)

- ~~`/live` says "paused" only when no live question is open at all; when one city is paused and the other open, a
  player sees the open one and then "Round done".~~ Done in T14 (D-033): round done names the waiting city on the web
  and by text. (T10)
- ~~Share block after a live round (WEB-8) is T18's.~~ Done in T18 (after the replay summary and on live "Round
  done"). `/me` could offer a share line for a settled scorecard (settled numbers only). (T10)
- A web player who clears cookies becomes a new player; an optional "move my calls to this device" link (one-time code
  shown on `/me`) would keep streaks across devices without a login. Not needed for the event. (T10)
- Web feedback form (USR-5 mentions one): `/me` could take a short note into `feedback` with an explicit
  consent-to-quote checkbox. (T10)
- Database-down alert: `alerts_check` needs the lease and `job_runs`, so a dead database pages nobody (only `/healthz`
  and `/status` turn 503). An in-process fallback (streaks kept in memory, posted without the lease) would cover it;
  or point an external uptime monitor at `/healthz`. (T16)
- Stale-job alert: a job that stops running (scheduler wedged, lease lost for good) never fails, so it never alerts.
  `alerts_check` could flag registered jobs with no run in 3 intervals. (T16)
- A one-line "recovered" post when a job that alerted turns green again, so the channel shows the episode closed. (T16)
- `/status` shows a "stale" mark per source once real cadences are known (e.g. NBM older than 3 h, an ensemble family
  older than 9 h); today only job states carry red/green (D-028). (T16)
- Run the benchmark's Nebius arms once T08 has picked the models and the key is set:
  `python scripts/build_benchmark.py --models --model "<id>|<Name>|<release date>"` (≈ 128 calls per model), then
  commit `model_answers_g16.json` + the rebuilt `prelim_g16.json`. The design and gate don't change. (T20)
  T08 picked `Qwen/Qwen3-30B-A3B-Instruct-2507|Qwen3 30B|2025-07-30` and `openai/gpt-oss-120b|gpt-oss 120B|2025-08-05`;
  the account needs credits first (HTTP 402 on Dec 19).
- Refit the σ priors with the benchmark's error windows: the 30-day NBS 00Z error SDs ran ~2.2 °F (KNYC), ~1.9
  (KMDW), ~1.3 (KMIA), ~1.5 (KLAX) in early December, vs priors 2.5 / 2.5 / 1.6 / 2.0. Use it as evidence only after
  the event, as SPEC §5.1 says. (T20)
- Benchmark extras not in BENCH-4: per-station tables, a reliability diagram for `high ≥ c`, and a second evaluation
  time (06Z run → 13Z) as a labeled sensitivity check. (T20)
- Linq challenge proof checks from `docs/briefs/linq.md` ("MUST satisfy in T11/T12"; routes and page features, so
  not a spike's job): `GET /api/health` (alias of `/healthz`), `GET /api/turns` (redacted recent turns: no phone
  numbers, raw chat ids or open-question hidden numbers) and 5 redacted messages on the public page, `POST /api/brain`
  wired to a public browser tester (through `services/play.py`, so blind until lock), a visible START button
  (`sms:<LINQ_PHONE_NUMBER>&body=START`), and persisted counts of unique Linq senders and web page visits. Full list
  in `docs/api-notes/linq.md`. (T11 → T12/T18; T12 did the craft list on `/proof` and keeps accepting `START`.
  **T18 did** `/api/health`, `/api/turns` (the anonymized feed as JSON), the redacted round trips on `/proof` (last
  10) and the unique-sender count (outside / testers / capped). **T23 did** the START button next to PLAY in the text
  panel (D-039). **Still open:** `POST /api/brain` + a public browser tester (through `services/play.py`, a new
  visitor POST route that the blind scan must cover) and a persisted web page-visit counter (D-035, D-039).)
- Contact card: the line's card exists but is inactive with no name or image; T17 must `PATCH /v3/contact_card` (a
  `POST` returns 409 / 2014) and confirm `is_active: true` before sharing. (T11 → T17)
- Line health on `/status`: show the line's `reputation.state` (`GET /v3/phone_numbers`) and alert on the
  `phone_number.status_updated` webhook; respect chat `AT_RISK`/`CRITICAL` in the LINQ-7 nudge. (T11)
- Text bot: a player who texts several numbers in one burst gets each handled in order; a "you sent two numbers, the
  first one locked" note could replace today's re-shown question. Only if real players do it. (T12)
- Text bot: `message.delivered` events are stored and marked done but not used; `/proof` (T18) could show delivery
  latency for iMessage from them. (T12)
- Text bot: `webhook_events` keeps every sanitized payload (text bodies with digit runs scrubbed). Prune rows older
  than 30 days after the sandbox ends, with the other phone-linked records (NFR-4 sunset). (T12)
- Text bot: the per-chat send limit and the chat locks live in process memory; with one replica that is enough. A
  second replica would need them in the database. (T12)
- Text bot: an admin view of recent webhook events (status, error, attempts; no payloads) would make text issues
  quicker to see than `/admin/jobs`. (T12)
- Run labels read `run 11Z` on the web and by text (SPEC §6.2 copy, D-011). Players outside weather may not read `Z`
  times; `run 6 AM ET` (station-local) would be plainer. A copy change across prompt, reveal and replay, so it waits
  for a peer note or player feedback that asks for it. (T14)
- The waiting-city note shows only once a player's round is done; `/live` could also show it under the open question
  ("Chicago opens once its data is fresh") so nobody assumes the round is one city. (T14)
- Peer notes (`feedback/peer-notes.md`) hadn't arrived when T14 ran: when they do, ship one fix per note and add it to
  the next changelog entry with `source: "peer note PN-n"` (PROG-3 needs 2). (T14)
- ~~H1 parity test: once T08 merges, build the real model prompt in `tests/test_h1.py`
  (`model_prompt.build_prompt(models_llm.facts_for(question, snapshot))`) and assert it contains the same observation
  line and NBM value the player saw (today it checks the snapshot fields `facts_for` reads, D-034).~~ Done in the T08
  merge (the test also checks the model input hash moves with the observation). (T15)
- H1 observation cadence: the latest routine METAR refreshes with `refresh_forecasts` (20 min). A 5-min refresh (e.g.
  inside `settle_h1`, plus an H1-only snapshot refresh) would show each new hourly report within minutes. (T15)
- H1 void text: a voided H1 sends nothing (no SPEC copy); a one-line "No result for NYC 3 PM: no official reading
  arrived, so nobody is scored" text would close the loop for text players. (T15)
- H1 outage cap: if both METAR feeds stay down, an H1 waits (and alerts) forever; an admin void route, or a void after
  ~24 h with a clear reason, would let it end. Same need as the daily "never-arriving high" item. (T15)
- `/status`: show the stored H1 observation (time, age) next to the NWS/AWC rows. (T15)
- ~~After T08 merges: show each model's release date and cost per call from its catalog in
  `partials/proof_models.html` (T08's own section can replace the partial) and beside the model's name on
  `/leaderboard` (today both say "coming", D-035).~~ Done in the T08 merge (`proof_models.html` is T08's section;
  `leaderboard.model_facts`). (T18)
- `/proof` feed: a "worker lag" column (`forecasts.created_at − locked_at`) and iMessage delivery time from
  `message.delivered` events would show more of the round trip; both are stored already. (T18)
- `/leaderboard` could show the player's own row highlighted (cookie) and a per-question breakdown on a settled day;
  not needed for WEB-6. (T18)
- Rotate Friday into the replay: after T19 deploys, run `python scripts/build_replay_v2.py` (reads `ADMIN_TOKEN` and
  `PUBLIC_BASE_URL` from `.env`; exit 2 = nothing settled), commit `data/replay/blind_replay_v2.json`, deploy. The
  admin endpoint wasn't live while T19 ran, so the card's fallback kept v1 (D-036). (T19)
- Replay of live rounds: the crowd line (n ≥ 3 at the lock) could join the v2 reveal; and H1 rounds would need
  their own replay wording ("temperature at 3 PM") before they can be exported. (T19)
- A runtime option to read the v2 items straight from the database (no commit step) would rotate rounds without a
  deploy, at the cost of the "static, checked JSON" rule in SPEC §5.10. (T19)
- Run `python scripts/acceptance.py --base-url <live url>` once after this deploys (read-only, no secrets):
  `PUBLIC_BASE_URL` was empty in the T22 worktree, so it ran only against the in-process app. (T22)
- `replay_all.py` re-derives readings, bindings and scores but not `p_ref` itself; a refit from the stored Open-Meteo
  raw payloads (NBM + members through `core.reference`) would close NFR-7 end to end. (T22)
- ~~`GET /admin/export/evidence` (USR-4) is still unbuilt~~ (built in T23); when `/help` answers the proof format
  (H03, `docs/briefs/help-answers.md`), reshape `scripts/evidence_summary.py`'s lines exactly as they say (USR-6).
  (T22)
- The offline suite now takes ~2 min 7 s on this laptop (SPEC §10 asks < 2 min): the slowest files are the route
  scans; a session-scoped app fixture for read-only scans would cut it. (T22)
- `secret-log` is strict: even `log.info("key set: %s", bool(settings.linq_api_key))` fails. Loosen to ignore
  boolean tests only if a real need appears. (T22)
- **Jason / autopilot after T21 deploys:** `python scripts/usage_metrics.py --change-at <T21 deploy time, ISO with Z>`
  (reads `ADMIN_TOKEN` + `PUBLIC_BASE_URL` from `.env`; exit 2 = no text answers logged yet). Then quote the measured
  outside-player rates (v3 → v4 unread, asks before → after) in the v4 changelog evidence (T23 or by hand); until then
  the line says no outside text answers had arrived. (T21)
- Outside-user feedback (H12, `feedback/user-feedback.md`) didn't arrive before T21: PROG-3's "≥ 1 change tied to an
  outside user" is still open. When a `UF-n` arrives, ship its fix with `source: "outside user UF-n"` (quote only if
  consented). (T21)
- Web answers: `/live` posts the number field, so a typed word can't reach the parser there; if a free-text field is
  ever added, rule 6 already covers it. Web parse failures aren't logged (no player is created for a typo), so the
  usage metric covers texts only. (T21)
- Parser ideas not shipped (each could mis-lock a permanent answer or needs a product call): ranges like `60-70` (the
  midpoint is a guess), words like "likely"/"no chance" (no number), and fractions with other `/` denominators
  (dates). (T21)
- **Jason after the v4 deploy (fills `docs/SUBMISSION.md`):** `python scripts/evidence_summary.py` (reads
  `ADMIN_TOKEN` + `PUBLIC_BASE_URL` from `.env`; exit 2 = no outside answers yet) and paste its lines over the
  `[brackets]` in "Outside-user evidence"; `python scripts/usage_metrics.py --change-at <v4 deploy time>Z` for the v4
  measure; `python scripts/acceptance.py --base-url <live url>` (now expects v1–v4); replace `<PUBLIC_BASE_URL>`,
  `<GITHUB_REPO_URL>`, `<LINQ_PHONE_NUMBER>` and `<JUDGE_KEYWORD>` only in the portal text. (T23)
- ~~If the Nebius models (T08) ever run: update `/about` ("Open-weight AI (Nebius)" bullet and the AI tools paragraph),
  README status and known limits, and SUBMISSION's hook and "Nebius proof" (model IDs, call counts, response times,
  the Token Factory usage screenshot); today all of them say "not running yet".~~ Done in the T08 merge; Jason still
  fills SUBMISSION's `[N]` calls / `[ms]` and the usage screenshot. (T23)
- The evidence export's daily table uses Eastern dates for both cities; a Chicago-only player's late-evening answers
  fall on the next Eastern day. Fine for totals; a per-station zone would only matter for a per-city table. (T23)
- ~~Nebius: replace the constructed completion fixtures with recorded bodies; confirm `reasoning_effort` and JSON
  mode~~ Done on the T08 retry (Dec 20: both accepted; thinking arrives in `message.reasoning`). (T08)
- Nebius: the cost estimate ignores Token Factory's cheaper cached-input price (`prompt_tokens_details.cached_tokens`,
  64 of 183 on a gpt-oss call), so it slightly overstates spend; fine for a cap. (T08)
- Nebius: read the `x-ratelimit-*` headers and `Retry-After` on 429 to space calls; today a 429 waits for the next
  20-min run, which is fine at ~100 calls/day. (T08)
- Nebius: `structured_outputs` (a JSON schema with `minimum`/`maximum`) is listed for both models and would make
  malformed answers rarer than `json_object`; worth a live comparison. (T08)
- Nebius: prices and release dates live in `core/model_prompt.MODEL_CATALOG`; a weekly check against
  `GET /v1/models?verbose=true` could flag a price change on `/status`. (T08)
- SMS results and SCORE texts: add "(beat baseline)" / "(behind baseline)" after "Edge +0.019" within the 6-line
  limit (PN-2); Platform v2 changed the web only, as asked. (Platform v2)
- The replay share text says "mean edge +0.041" without the label; add it the next time share copy changes. (Platform v2)
- °C by text (say a `UNITS C` keyword) if international players text the line; the web switch is display only and
  stores nothing server side. (Platform v2)
- Streaks (PN-3): need a per-player record of days with a settled call; show them on `/me` and in the SCORE text.
  Skipped in Platform v2 to avoid new stored data. (Platform v2)
- Once Platform v2 is deployed: add "Platform v2" to `scripts/acceptance.py` `DEFAULT_VERSIONS` (and its test).
  (Platform v2)
- Look at the probability bars, the edge labels and the °C switch on a real phone and a projector (built without a
  browser: HTML tests plus a Node run of `units.js` against a stub DOM). (Platform v2)
- `scripts/build_benchmark.py --models`: add a spend cap (token usage × `MODEL_CATALOG` prices against
  `NEBIUS_DAILY_SPEND_LIMIT_USD`), write answers as they arrive so a stopped run resumes, and take the model list from
  `NEBIUS_MODELS`; then run the two Nebius arms (256 calls) and replace "Offline backfill pending". (Platform v3, D-041)
- Look at the wider chance box, the "Your pick" readout and the Lock button's "Locking…" / error line in a real
  browser and inside a real embedded preview (built with HTML tests plus a Node run of `replay.js`). (Platform v3)
- Once Platform v3 is deployed: add "Platform v2" and "Platform v3" to `scripts/acceptance.py` `DEFAULT_VERSIONS`.
  (Platform v3)
