# Called It

The text game where you forecast today's weather against weather models and open-weight AI, and it texts you back
with who got it right. Built from scratch during Merry Shipmas 2026 (Linq main challenge, Nebius power-up).

**Status: Platform v3** (internal release v4 plus two rounds of peer-review fixes). The home page is a 45-second Blind Replay of
three settled days; `/live` runs today's real New York and Chicago questions (daily highs, plus a fixed-hour New York
temperature) on the web, and the same round plays by text on our live Linq line (text `PLAY` or `START`; a sandbox
line, live until Dec 26, 2026). Scorecards on `/me`, a leaderboard, a `/proof` feed of anonymized text round trips and
a public `/status` page. Two open-weight AI models on Nebius Token Factory (Qwen3 30B and gpt-oss 120B) answer every
live question in the background and appear in every reveal with their response time, on the leaderboard and on
`/proof` (T08). v4 reads text answers written as ratios or words ("7 out of 10", "seventy"), adds a START button next
to PLAY and a read-only outside-player evidence export. Platform v2 adds what the peer notes asked for: a typed chance
box right beside the presets (PN-1), a °F | °C display switch and an edge that says "(beat baseline)" or
"(behind baseline)" everywhere it appears (PN-2), and a one-line opener on `/` and `/live` (PN-3), plus probability
bars on the reveal cards. Platform v3 widens the chance box so its "0–100" hint shows in full, shows "Your pick"
beside the slider, gives the Lock button a "Locking…" state with an inline error and an "Open full site in new tab"
link for embedded previews, and replaces the red "Missing" badges on `/benchmark` with a neutral "Offline backfill
pending". `/changelog` on the site lists what changed in each version and why.

`SPEC.md` is the design, `docs/` holds progress, decisions and architecture (and `docs/SUBMISSION.md`, the
submission draft), and `autopilot/` is the headless Claude Code build runner (see `autopilot/RUNBOOK.md`).

## Try it

Open the site: the home page starts the **Blind Replay** right away, no login. Three settled daily highs from
Dec 14–16, 2026 (New York Central Park, Chicago Midway). For each one you see the city, the station, the morning NBM
forecast and the threshold; you call the chance (type any whole number 0–100 in the box beside the 10/30/50/70/90
presets, tap a preset, or use the slider) and lock. Then the date, the official NWS high, the NBM-centered baseline,
both Brier scores (each chance also drawn as a bar) and your edge appear, labeled "(beat baseline)" or
"(behind baseline)", followed by the next day. A summary closes the round; a reload starts fresh. It works without
JavaScript too (plain form posts). A °F | °C switch on `/`, `/live` and `/me` converts the temperatures on screen
(`app/static/units.js`; display only: every question is set, stored and settled in °F, and pages are served in °F).

Then open **Live** (`/live`): today's real questions, one per city. You see the city, station, threshold and the
morning NBM forecast with its run; you call the chance and lock (your first answer stands). The reveal shows the
NBM-centered baseline, the raw "k of M sims", each open-weight AI pick ("no forecast" when a model had none) and the
crowd once three or more people locked, all as they stood when your answer arrived; then the next city. **My calls**
(`/me`) lists what you locked and, after the official reading overnight, your scorecard: the official high, YES/NO,
your Brier score next to the baseline's, the sims' and each model's, your edge and your rank (Provisional until 10
settled calls). No login: a random browser ID in a cookie (`ci_player`, 30 days) is all we store about you, plus your
answers and an optional nickname (≤ 24 characters; no phone numbers or emails). When `LINQ_PHONE_NUMBER` is set, a
**Play by text** panel on `/`, `/live` and `/me` shows the number, the `PLAY` keyword, a "Text PLAY now" button and a
`START` button (`sms:` links with the word filled in; both start the game) and a QR code (`/qr.svg`) that opens a
message with `PLAY` filled in.

**By text** (T12): text `PLAY` (or anything) to the game number. The first reply is one message with what we store,
how to quit (`STOP`) and the first question; it has no link. Reply with a chance from 0 to 100 (`65`, `65%`, `.65`,
`coin flip`, and since v4 `7 out of 10`, `1 in 3`, `3/4` or `seventy`). Your first answer locks; the bot shows it's
typing, adds a "like" tapback to your answer, then sends
the reveal (you, the baseline, raw sims, each AI pick, the crowd once 3+ people locked, and the forecast facts) and
the next question. A yes/no or several numbers get one "reply with one chance" nudge per question. Once you've called
everything open, a new number gets "your first answer stands" and a "thanks" gets a reminder of when results come. Keywords (any
case): `PLAY`/`START` [invite tag], `STOP`, `HELP`, `RULES`, `SCORE`, `WEB` (the web link, as its own message),
`FEEDBACK <your idea>`. After the official reading you get one results text (held until 07:30 ET if it would arrive
at night). Typing, tapbacks and effects show on iMessage (blue bubbles) only; on SMS and RCS the game works the same
without them (SMS skips the tapback, which would arrive as an extra text). Group chats get one polite "text us
1-on-1" reply and nothing else, so forecasts stay blind. `/proof` lists these features with live counts.

**Leaderboard** (`/leaderboard`, T18): players, the NBM-centered baseline (the 0.000 line), the raw 82 sims, each
open-weight AI and the crowd (questions with 3+ outside calls) ranked together by mean edge over the baseline, mean
Brier in column 2, Provisional under 10 settled calls. Counters above it say who is counted: outside players and
their settled calls, testers excluded (with their own view at `/leaderboard?cohort=testers`), settled questions,
and how many people have played on the web and by text. **Proof feed** (`/proof`, T18): the last 10 text round
trips, anonymized (time, iMessage/SMS/RCS, what happened, question code, typing and tapback, reply time, whether the
question has settled), with no phone numbers, chat ids, names, message text or probabilities; the same data as JSON
at `/api/turns`. **Share block** (T18): after the replay summary and when a live round is done, a one-tap Copy (and
Share on phones) with a short text and the link; no personal data, and after a live round no numbers at all, since
the reader can still play those questions.

## Architecture

One FastAPI process (web pages, the Linq webhook, background jobs under a database lease) and one Postgres database.

```
             jobs (leader only): refresh_forecasts · roll_slate · refresh_models · settle_daily · settle_h1 ·
                                 flush_held_messages · process_webhooks · alerts_check
                    │                          │                           │
     Open-Meteo NBM + ECMWF/GEFS        Nebius (open-weight         IEM CLI · NOAA ACIS ·
     (raw payloads stored)              models, logged calls)       AWC/NWS METAR (raw stored)
                    ▼                          ▼                           ▼
     forecast_snapshots ──► questions ◄── model_snapshots        settlements ──► scores
                               ▲
         services/play.py: open round, lock, reveal (one blind gate for every channel)
               ▲                                   ▲
        web (/live, /me, replay)        Linq bot ◄── POST /webhooks/linq (verify, dedupe, store, 200)
```

Channels only render what `services/play.py` returns; the math in `app/core/` is pure (no I/O, no clock); every
number on a page or in a text comes from a stored snapshot, settlement or raw payload. Module map and flows:
`docs/ARCHITECTURE.md`.

**Stations** (coordinates from `api.weather.gov/stations/<ID>`, checked Dec 17, 2026):

| Station | Where | Lat, lon | Time zone | Used for |
|---|---|---|---|---|
| `KNYC` | New York, Central Park | 40.783, −73.967 | America/New_York | daily high (D1), fixed-hour temperature (H1) |
| `KMDW` | Chicago, Midway Airport | 41.784, −87.755 | America/Chicago | daily high (D2) |
| `KMIA`, `KLAX` | Miami Intl, Los Angeles Intl | | | preliminary benchmark only |

## How it works (live rounds)

1. See a question: will the official high at a US weather station (New York Central Park `KNYC`, Chicago Midway
   `KMDW`) reach a threshold today? You see the morning forecast.
2. Call the chance from 0 to 100%, on the web (no login) or by text. Your first answer locks.
3. Then see the weather-model baseline, 82 physics simulations, open-weight AI picks and the crowd.
4. The official NWS reading settles it; everyone gets a Brier score (lower is better).

The live slate (server side since T07, on the web since T10, by text since T12): each city always has exactly one
open daily-high question. Before local noon it asks about today's high, unless the NBM forecast puts today's high
before noon (a cold front: the morning's observations would give the answer away), in which case it asks about
tomorrow; it locks at local noon on that day, and the next one opens. The threshold `T` is picked so the baseline sits
between 15% and 85%, aiming low/mid/high in turn, and stays fixed; the baseline is refreshed whenever a new NBM run or
ensemble cycle arrives. Your lock is scored against the snapshot that was current when your answer reached us, and
the reveal says so when the NBM moved by 1 °F or more since you saw the question. If fresh forecast data is missing,
no new question opens and the live round says it's paused; nothing is ever made up. If only one city is paused, you
can call the other, and "Round done" names the city that isn't open yet (web and text) so you know to come back.

The fixed-hour question `H1` (T15; first in the round whenever it is open): will Central Park's temperature be at
least `T` °F at 9 AM, 3 PM or 9 PM Eastern? It locks 2 hours before the hour and the next one opens on the same
5-minute roll (from 7 PM it asks about tomorrow's 9 AM). Before locking you see the NBM forecast for that hour and the
latest routine observation (`NBM: 40°F for that hour (run 12Z) · Latest obs: 38.5°F at 1:51 PM EST`); the
open-weight AI models get exactly the same facts, because both read the same stored snapshot, and a new routine
observation makes a new snapshot (and new AI answers). H1 opens only with a routine observation at most 3 hours old.
Its baseline uses the NBM value at that hour, every ensemble member's value at that hour and a 1.5 °F minimum spread.
It settles every 5 minutes from 10 minutes after the hour on the **routine** METAR (not a special, `SPECI`) closest to
the hour within 30 minutes before to 5 minutes after it, temperature from the report's T-group (0.1 °C → decimal °F),
outcome "temperature ≥ T". AviationWeather.gov and the NWS API are read together (AWC text first, NWS fills gaps). No
valid report yet → it waits; only once 90 minutes have passed with none does it void the question for everyone (no
scores). If both feeds are down it keeps waiting and the job alerts.

Settlement (server side since T09): from 01:00 local the next morning the app checks the official NWS daily climate
report (CLI, via the Iowa Environmental Mesonet) every 15 minutes and settles only from the **final** overnight report,
never the afternoon preliminary one; the outcome is "high ≥ T". If that report is still missing 6 hours after it
usually arrives (~01:15 local), NOAA ACIS is used instead and labeled as a fallback. Every locked forecast is then
scored against the baseline, raw sims and AI picks that were current when it locked, and the leaderboard ranks
players by mean edge over the baseline (Provisional until 10 settled forecasts; testers are ranked separately and
never counted in outside totals). Settlement texts that come due between 23:00 and 07:30 ET wait until 07:30 ET.


## The math (`app/core/`, pure Python, tested against hand-computed values)

- **Baseline** (the leaderboard zero): the chance the official reading reaches `T`, centered on the NBM forecast
  `x̂`; `c` = 0.5 °F for daily highs (official highs are whole degrees) and 0 for hourly readings.
  - *Why H1 has no continuity correction:* daily highs are whole °F, so "high ≥ `T`" is scored as "≥ `T − 0.5`" on the
    continuous forecast; H1 settles on the 0.1 °C METAR reading converted to decimal °F (2.2 °C = 35.96 °F) and
    compares "≥ `T`" directly, so `c` = 0.
  - *Live rounds (from v2), ensemble-shaped:* take the 51 ECMWF and 31 GEFS members and subtract **each model's own
    mean**, so the usual ~2 °F gap between the two models can neither pass for spread nor drag the center. Pool the
    82 anomalies `a` (`σ_a` = their standard deviation), stretch them to at least the spread floor and center them
    on NBM: `x̃ = x̂ + max(σ_a, σ_floor) / σ_a · a`. The baseline is the share of `x̃` at or above `T − c`. Real
    members are under-dispersed (`σ_a` 0.4–1.4 °F in the Dec 17 forecasts against a 2.5 °F floor), so the floor
    usually sets the width. With only one model available, the same math runs on its 31 or 51 members.
  - *Without members* (Blind Replay v1, or members with no spread at all): a Normal curve
    `P = 1 − Φ((T − c − x̂) / σ_floor)`.
  - `σ_floor` is a per-station prior (2.5 °F for New York and Chicago daily highs, 1.5 °F hourly), to be refit after
    the event.
- **Raw sims:** the untouched members that reach `T − c`, shown as "61 of 82 sims (74%)" and scored as their own
  leaderboard row. They can read very differently from the baseline: in the Dec 17 forecasts for Dec 18 at Central
  Park the members ran ~2 °F colder than NBM, so "high ≥ 46 °F" was 14 of 82 sims (17%) against a 51% baseline.
- **Thresholds:** whole degrees from `⌊x̂⌋ − 2` to `⌈x̂⌉ + 3` whose baseline sits between 15% and 85%; each question
  aims at 30%, 50% or 70% in a rotating order, so a flat "50%" can't keep pace with the baseline.
- **Reading your answer:** plain rules, no AI. `65`, `65%`, `.65`, `65 percent`, `coin flip` all work; a quoted
  temperature like `45F` is ignored; two different numbers get one friendly re-ask instead of a guess. Since v4 a
  single ratio (`7 out of 10`, `1 in 3`, `3/4`) or a number in words (`seventy`, `sixty-five percent`) works too,
  tried only when the rules above find no usable number, so nothing they read changes; a date like `12/19` and
  "no one knows" still don't lock.
- **Scoring:** Brier score `(p − outcome)²` (lower is better); your **edge** is the baseline's Brier minus yours
  (positive means you beat it). Every edge on the web says so next to the number, "+0.019 (beat baseline)" or
  "−0.019 (behind baseline)", with the caption "Edge = Baseline Brier − Yours; positive is better". The leaderboard
  ranks by mean edge and marks anyone with fewer than 10 settled forecasts as provisional.
- **Units:** everything is set, stored, compared and settled in °F. The web's °C view is `(°F − 32) × 5/9` on screen
  only, to 0.1 °C, with more decimals only when two different readings on a card would otherwise look equal (35.96 °F
  vs a 36 °F threshold are both 2.2 °C at one decimal).

## What's real, precomputed or mocked

- **Today:** the Blind Replay is playable at `/` and the live round at `/live` (scorecards on `/me`) and by text
  on the live Linq line (T12; real iMessage/SMS replies; a sandbox line that expires Dec 26, 2026, see Known limits).
  `/leaderboard` ranks settled live
  calls (T18); `/proof` lists the texting features with live counts, the anonymized text feed (T18; also
  `/api/turns`, and `/api/health` = `/healthz`) and the open-weight AI models with their logged calls (T08; also
  `/proof.json`). A model joins the board once one of its picks settles. The replay data is built and hand-checked
  (`data/replay/blind_replay_v1.json`, `docs/replay_v1_handcheck.md`) and loaded as is: the page never recomputes the
  baseline or the outcome, and if the file fails validation the replay shows a paused notice instead of numbers.
  **Replay of live rounds (T19, v3):** when `data/replay/blind_replay_v2.json` exists, its items (settled live
  rounds, frozen at the lock) play first and the v1 items fill up to three; their reveal adds the raw sims and each
  model's last pick before the lock ("no forecast" without one). The file is exported from the production database
  (see "Replay of live rounds" below); it isn't committed yet, so today the replay is the v1 days.
- **Real (as features ship):** official NWS readings settle every live question; forecasts are stored as shown.
  Text answers lock at the moment Linq's webhook reached us (`webhook_events.received_at`), and the reveal and the
  results text read the same stored snapshots as the web.
  Since T07 the server opens the live questions from real Open-Meteo NBM and ECMWF/GEFS ensemble data and stores
  every snapshot it shows; since T10 `/live` shows them, locks answers at the moment the request arrived, and the
  reveal and the `/me` scorecard read only those stored snapshots, model picks and settlements. The live site runs
  both Nebius models (next item); only a server with no Nebius model configured shows "not running yet" on the AI line.
- **Real (AI forecasters, T08):** two open-weight models on Nebius Token Factory, Qwen3 30B
  (`Qwen/Qwen3-30B-A3B-Instruct-2507`, Alibaba, Jul 30 2025) and gpt-oss 120B (`openai/gpt-oss-120b`, OpenAI, Aug 5
  2025), are asked in the background, at temperature 0, for a probability on each live question, given exactly the
  facts players see before locking (never the simulations). They're asked again only when those facts change (an
  input hash), never while you play; your reveal shows each model's answer from before your lock with its time and
  its actual response time ("Qwen3 30B 35% · answered in 420 ms"). A reply that isn't a clean probability is retried
  once, then shown as "no forecast" (never a made-up number). Every call is logged (model, prompt hash, request, raw
  response, response time, tokens, cost estimate, UTC time); `/proof` shows the counts, median response times and one
  real call. A daily spend limit (`NEBIUS_DAILY_SPEND_LIMIT_USD`) pauses the calls if reached.
- **Precomputed:** Blind Replay days are settled history prepared in advance and labeled on screen. v1 uses three
  settled Dec 14–16, 2026 daily highs (New York Central Park, Chicago Midway): the morning NBM MOS forecast (IEM
  `NBS` 06Z run, daytime max), the official NWS high from the final daily climate report, and a Normal baseline
  around the forecast (no "N of 82 sims" line in v1). Items are chosen by a fixed rule that never looks at outcomes.
- **Precomputed (benchmark):** `/benchmark` shows a preliminary benchmark built offline from stored NOAA data (see
  below). It's labeled "Precomputed offline from stored NOAA data". The Nebius model cells say "Offline backfill
  pending" until the models are run on it.
- **Mocked:** only inside automated tests (recorded payloads); never on a player-facing path.

## Preliminary benchmark (`/benchmark`, T20)

*Preliminary benchmark (G = 16 dates, Dec 1–16, 2026).* How do open-weight models compare with simple NOAA baselines
at forecasting the official daily high at Central Park, Chicago Midway, Miami and Los Angeles (64 city-days)?

- **Design, written down before any score:** `docs/benchmark_preregistration.md`. 2 × 2: No-Info (station, date and
  20 ranges of 2 °F) vs Info-Parity (plus the NBM 00Z daily-high forecast) × Nebius models vs NOAA baselines. The
  baselines are ACIS station climatology (Dec 1996–2025) and a statistical NWP baseline: the NBS 00Z max plus its
  30-day trailing error, bias-corrected (primary) and raw.
- **Point in time, enforced in code:** each forecast uses the 00Z run of its date and counts as made at 13:00 UTC;
  the build stops unless `run start + 6 h ≤ 13:00 UTC` (64 of 64 rows pass).
- **Scores:** RPS over the 20 ranges and Brier for "high ≥ the usual high", with 95% intervals from 10,000 resamples
  of whole dates. With only 16 dates those intervals are optimistic (the page says so first), and an edge is claimed
  only when an interval excludes zero.
- **Published only after a hand audit** (BENCH-5): `data/reconciliation_audit.md` checks 4 city-days against the raw
  NWS climate bulletins, NBM runs and ACIS. Without ≥ 3 matching audited days, the page says "In progress".
- **Today:** the baseline arms are filled in. The NBM-based baseline beats climatology clearly. The Nebius arms are
  still pending (the page says "Offline backfill pending" and links to `/live` and `/proof`): the two models answer every live question since T08, but they haven't been run on these 64
  benchmark city-days yet. To fill them:
  `python scripts/build_benchmark.py --models --model "<id>|<Name>|<release YYYY-MM-DD>"` (needs `NEBIUS_API_KEY`).
- **Rebuild:** `python scripts/build_benchmark.py` reads only `data/benchmark/inputs_g16.json` (trimmed inputs);
  `--fetch` refreshes them with read-only GETs; `--check` verifies the committed JSON.

## Data sources and attribution

- Forecasts and ensembles: [Open-Meteo](https://open-meteo.com/), licensed
  [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
- Official observations and daily climate reports: [NOAA / National Weather Service](https://www.weather.gov/)
  (public domain), via the [Iowa Environmental Mesonet](https://mesonet.agron.iastate.edu/).
- Blind Replay forecasts: NOAA National Blend of Models MOS text guidance (`NBS`), via the Iowa Environmental
  Mesonet's MOS archive.
- Live rounds also read routine METARs for the fixed-hour question (from v3) from
  [AviationWeather.gov](https://aviationweather.gov/) and the [NWS API](https://www.weather.gov/documentation/services-web-api)
  (`User-Agent` from `NWS_USER_AGENT`) and, as a labeled
  fallback for daily highs, NOAA RCC [ACIS](https://www.rcc-acis.org/) (both public domain). Every endpoint and field
  we rely on was checked against the live APIs on Dec 17, 2026: `docs/SPIKE_REPORT.md`, `docs/api-notes/`.

## Run it locally

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt -r requirements-dev.txt   # .venv/bin/python on Linux/macOS
cp .env.example .env                                                              # optional; defaults work
.venv/Scripts/python -m uvicorn app.main:app                                      # http://127.0.0.1:8000
```

Local runs use SQLite (`sqlite:///./local.db`). At startup the app creates its tables, applies pending schema
migrations and refuses to start if the database is missing a column the code expects. `GET /healthz` checks the
database; `GET /version` reports the deployed commit (`RAILWAY_GIT_COMMIT_SHA`), the latest released version and the
start time; `GET /status` is the public status page (each data source's and job's last success, the text line's
expiry and contact count, today's API usage; `GET /status.json` has the same facts as JSON). Background jobs run in the web
process; with several processes, one leader (a database lease) runs them. Set `SCHEDULER_ENABLED=false` to serve
pages without jobs.

## Checks

```bash
python -m pytest -q -m "not live"      # offline tests (network tests are marked `live`)
python -m ruff check .                 # syntax + pyflakes
python scripts/check_invariants.py     # banned words, secrets, phone numbers, pure core, no LLM on scoring paths,
                                       # secrets/phones in log calls, PII columns, env files, and every public page
                                       # rendered in-process and scanned (banners, attribution, privacy canary)
python scripts/replay_all.py           # rebuild every score from stored data (readings from raw payloads,
                                       # lock-time bindings, Brier); read-only; --database-url for a Postgres copy
python scripts/smoke_concurrency.py    # 25 concurrent replay + signed webhook requests, in-process, fake Linq client
python scripts/acceptance.py --base-url https://<site>   # read-only check of a running site (pages < 3 s, /version,
                                       # banners, blind, no phone numbers, unsigned webhook → 401, changelog v1–v4)
python scripts/build_replay_v1.py --check   # Blind Replay data vs the recorded IEM payloads (offline)
python scripts/build_replay_v2.py --check   # live-round replay file, if present (absent = the replay serves v1)
python scripts/usage_metrics.py             # PROG-4: share of text answers that couldn't be read, re-read by the v3 and
                                       # v4 parsers, outside players and testers apart; --change-at 2026-12-20T02:00:00Z
                                       # adds asks-for-a-number before/after; GET /admin/export/usage (bearer ADMIN_TOKEN)
                                       # or --database-url (SELECTs only); aggregates only
python scripts/evidence_summary.py          # USR-4: outside players, answers, settled answers, testers excluded beside
                                       # each total, daily new/active, invite tags, consented quotes (Markdown for
                                       # docs/SUBMISSION.md); GET /admin/export/evidence (bearer ADMIN_TOKEN) or
                                       # --database-url (SELECTs only) or --from-json; aggregates only
python scripts/build_benchmark.py --check    # benchmark JSON rebuilds exactly from stored inputs; point in time on every row
python scripts/spike_weather.py --no-write  # network, read-only: re-verify every weather API (T01)
python scripts/spike_linq.py               # network, GET only: Linq auth, line, subscriptions, chats (T11); --offline
python -m pytest -m live tests/test_weather_live.py  # network, read-only: one call per source through the production adapters
TEST_POSTGRES_URL=postgresql://user:pw@localhost:5432/scratch python -m pytest -m live tests/test_db_postgres.py
                                            # optional: schema, UTC timestamps, lease on a scratch Postgres
```

## Deploy

Railway, one service, one replica, one worker (`Procfile`, `railway.json`), health check `/healthz`, Python 3.12
(`.python-version`), Postgres via `DATABASE_URL`. Every setting is listed in `.env.example`; set the same values as
Railway variables.

Background jobs run in the web process on the lease holder: `refresh_forecasts` (every 20 min, first run 30 s after
boot; also stores Central Park's latest routine METAR for H1), `roll_slate` (every 5 min), `settle_daily` (every 15
min), `settle_h1` (every 5 min: fails while both METAR feeds are down or for 15 min after an H1 void, so an alert
fires), `flush_held_messages` (every 5 min),
`alerts_check` (every 5 min) and `process_webhooks` (every minute: texts left unhandled by a restart). `/status` shows their last success; while the live round is paused `roll_slate` fails on
purpose, and `settle_daily` fails while a source is down, a question is 6 h late, or for an hour after an ACIS-fallback
settlement, so alerts fire; `GET /admin/jobs` (bearer `ADMIN_TOKEN`) shows why.

Failure alerts (OPS-3): when any job fails twice in a row, `alerts_check` posts a message of at most 10 lines (job,
error, consecutive failures, since when, last success, `/status` link) to `ALERT_WEBHOOK_URL`, at most once per job
per hour while it keeps failing. Discord and Slack webhook URLs get their JSON format; any other URL gets an
ntfy-style plain-text post (e.g. `https://ntfy.sh/<your-topic>`). `POST /admin/alerts/test` (bearer `ADMIN_TOKEN`)
sends a test alert now; `/status` shows whether alerts are on and when the last alert and test went out. Without the
URL, alerts are only logged.

### Linq setup (text play)

1. Set on Railway: `LINQ_API_KEY`, `LINQ_PHONE_NUMBER` (the **Linq line** from the dashboard, = `GET
   /v3/phone_numbers`; never your own phone), `PUBLIC_BASE_URL` (the public `https://` address), `PHONE_HASH_SALT`,
   `ADMIN_TOKEN`, and a private `JUDGE_KEYWORD` (judges text `PLAY <keyword>`: bypasses the 70-player cap, marked as
   tester). `LINQ_WEBHOOK_SECRET` is optional (see 2).
2. After the deploy: `POST /admin/linq/ensure-webhook` (bearer `ADMIN_TOKEN`). It subscribes
   `{PUBLIC_BASE_URL}/webhooks/linq?version=2026-02-03` to `message.received`, `message.failed` and
   `message.delivered` and stores the signing secret (Linq shows it only once, at creation) in the database; calling
   it again reuses the subscription. If it answers `"warning": "missing_secret"`, a subscription for that URL already
   exists without a known secret: put its secret in `LINQ_WEBHOOK_SECRET`, or delete it in the Linq dashboard and
   call again. It never touches other subscriptions (the sandbox comes with a Linq-owned one).
3. The same call checks that `LINQ_PHONE_NUMBER` is the Linq line (`"line_check": "ok"`). On `"mismatch"` the
   play-by-text panel, `sms:` link and QR are hidden (also after restarts) until the setting is fixed.
4. Text `PLAY` to the line from a phone. `/status` shows the last handled text; `webhook_events` keeps each event
   (phone numbers replaced by salted hashes). Unsigned, stale (more than 5 minutes) or tampered webhooks get 401.

The shadow question S0 proves the settlement path before the first live settlement:
`POST /admin/seed-shadow?station=KNYC&date=YYYY-MM-DD&tester_p=0.6` (idempotent) seeds it with a snapshot and a
forecast for the built-in `autopilot-tester` player; `POST /admin/shadow/attach-testers?date=YYYY-MM-DD&p=0.6` gives
every tester player one (scored at once if S0 already settled); `GET /admin/shadow` shows the settlement, scores and
settlement texts. `POST /admin/settlements/{question_id}/resend` re-queues settlement texts for players who never got
them (`force=1`: testers only, fresh idempotency key); quiet hours still apply. S0 never appears on any player page,
leaderboard, crowd number or count; `/status` shows only its progress (waiting or settled, from which source, how many
tester forecasts were scored), never its numbers.

### Outside-player evidence (T23)

`GET /admin/export/evidence` (bearer `ADMIN_TOKEN`, read-only) is the one source for outside-player numbers (USR-1…4).
An *answer* is a locked forecast on a live question (the shadow S0 and admin test forecasts never count); a *player*
has at least one; a *settled answer* has a score. Every total is split into outside players and testers (the team,
reviewers, judges via the private keyword), with the tester count beside it. It adds a daily table (Eastern dates:
new and active outside players, answers, settled), invite tags for outside players (`PLAY <TAG>`, `?ref=`), text
contacts (incl. STOP and people pointed to the web at the cap), feedback counts with at most 3 quotes from people who
agreed to be quoted (digit runs and emails scrubbed again), and de-identified player records (channel, first answer
date, answers, settled, active days, tag, tester; no id, nickname, chat id, hash or phone number).
`python scripts/evidence_summary.py` turns it into Markdown lines for `docs/SUBMISSION.md`.

### Replay of live rounds (T19)

Once a day's D1/D2 live questions have settled, `GET /admin/export/replay?date=YYYY-MM-DD` (bearer `ADMIN_TOKEN`,
read-only) returns them as a Blind Replay document: the snapshot each was scored against at the lock (baseline, raw
sims `k of M` with the family label, NBM value and run), every configured model's last pick before the lock with its
time (`null` = "no forecast"), the official reading and public source links. No player data. `ready` says whether it
passes the checks the site runs before serving it; `skipped` lists questions left out and why (e.g. not settled).

```bash
python scripts/build_replay_v2.py                     # GET the export from PUBLIC_BASE_URL (default date 2026-12-18)
python scripts/build_replay_v2.py --database-url URL  # or read a database directly (SELECTs only)
python scripts/build_replay_v2.py --from-json FILE    # or an export saved by hand
python scripts/build_replay_v2.py --check             # validate data/replay/blind_replay_v2.json
```

The script writes `data/replay/blind_replay_v2.json` only when the document passes (exit 0); nothing settled yet →
exit 2, nothing written. Commit the file and deploy: the live-round items play first, the v1 days fill up to three.
A broken or missing v2 file leaves the replay on v1.

## AI tools

The application code is written by Claude Code (Claude Opus 5.5), one task card at a time, driven by the
`autopilot/` runner, with tests at each step. At runtime, two open-weight models on Nebius Token Factory (Qwen3 30B
and gpt-oss 120B, see above and `docs/api-notes/nebius.md`) forecast alongside players from a background job; they
never parse answers, settle questions, score anyone or run on a player's request.

Runtime models: the open-weight models come from `NEBIUS_MODELS` (`id|Display Name`, chosen from Nebius Token
Factory's `GET /v1/models`; unset with a key set = Qwen3 30B + gpt-oss 120B). Their calls, response times, release
dates and prices are on `/proof` and `/proof.json`.

All application code was written from Dec 17, 2026 in this repo (the initial commit was the spec and the autopilot
runner only).

## Libraries

FastAPI, Starlette, Uvicorn, Jinja2, SQLAlchemy, psycopg, httpx, pydantic-settings, APScheduler, python-multipart,
PyYAML, segno, tzdata; Tailwind CSS and htmx from a CDN. Development: pytest, pytest-timeout, respx, ruff,
time-machine.

External assets: two typefaces from Google Fonts, Plus Jakarta Sans (headings and text) and JetBrains Mono (numbers,
temperatures, times), both under the SIL Open Font License 1.1. A visitor's browser fetches them from
`fonts.googleapis.com` and `fonts.gstatic.com`; if that is blocked, every page falls back to system fonts and stays
fully usable. Nothing else about the site depends on them.

## Privacy

For text players the app stores the Linq chat id and a salted SHA-256 hash of the phone number, never the number
itself; stored webhook payloads have phone numbers replaced by hashes and digit runs scrubbed from message text. No
page, JSON route, export or log line shows a phone number, a chat id or a hash: `scripts/check_invariants.py` renders
every public page with a canary text player in the database, and the tests scan every GET route (admin included)
after texters have played. Web players are a random cookie id plus their answers and an optional nickname.

## Q&A cheat sheet

1. **Real vs mocked?** Live Open-Meteo NBM and 82-member ECMWF + GEFS ensembles, live official NWS readings (IEM
   CLI, METAR), live Linq texts. The Blind Replay (and the preliminary benchmark) replays verified, settled, stored
   snapshots and says so. Nothing on the live path is mocked; the Nebius picks are real background calls (logged on
   `/proof`), and a model with no valid answer says "no forecast".
2. **Under the hood?** FastAPI opens rolling questions (D1 New York, D2 Chicago, fixed-hour H1) anchored on
   `ncep_nbm_conus`, with per-model demeaned, spread-floored ensemble members; jobs refresh models only when their
   inputs change; answers lock blind; a poller settles only from the official final CLI or a routine METAR T-group and
   ranks by mean Brier edge.
3. **Why an NBM-centered baseline and raw 82 sims?** Raw 25 km ensembles carry station bias, too little spread and
   51-vs-31 clumping between the two models, so each model's members are demeaned and recentered on the 2.5 km NBM
   with a per-station spread floor: an honest zero line. The raw "k of 82 sims" count still shows in every reveal
   and has its own leaderboard row.
4. **Built this week?** Every line of application code started Dec 17, 2026 in this new repo; nothing was copied
   from earlier projects. Claude Code built it; the runtime models are disclosed above.
5. **What breaks first at scale?** The Linq sandbox's 100-contact cap and the per-chat send rate, then Open-Meteo's
   free tier. Mitigated by per-cycle ensemble caching, 15-minute IEM caching, input-hash model caching and contacts
   reserved for judges; next would be paid Linq lines and a self-hosted Open-Meteo.
6. **Who is it for?** Anyone who checks the weather every morning: today you never learn whether your hunch beats
   the weather models or AI. Called It scores you automatically, by text, in 30 seconds.
7. **Hardest technical problem?** Point-in-time fairness: the reveal and the score use exactly what existed when
   your answer arrived (snapshot, raw sims, model picks), settlement uses only the final official report or the
   routine METAR's 0.1 °C T-group, and inter-model clumping is removed before the baseline is drawn.

## Known limits

- The AI forecasters run on the Nebius account's credits: if they run out, every call returns HTTP 402, each reveal
  shows "no forecast" for both models, and `refresh_models` fails so an alert goes out. Prices and release dates on
  `/proof` and `/leaderboard` come from a table in the code (checked Dec 19, 2026), not fetched live.
- The leaderboard's position mixes people with the baseline, sims, AI and crowd; the rank in the SMS `SCORE` and
  results texts counts players only ("Rank 2 of 5").
- Web identity is one cookie per browser: clearing cookies or switching devices starts a new player (no login, by
  design). The play-by-text panel appears as soon as `LINQ_PHONE_NUMBER` is set (and hides itself if the Linq line
  check says it isn't the line).
- Text play needs `LINQ_API_KEY` and the webhook subscription (see "Linq setup"); without the key nothing is texted
  and each due text is recorded as not sent. The live text line is a Linq sandbox line: 100 contacts (70 public
  players, the rest for judges and testers, `PLAY <JUDGE_KEYWORD>`; #71 and later are pointed to the web), and it
  expires on Dec 26, 2026 (`LINQ_SANDBOX_EXPIRES_AT`; `/status` shows the exact time). After that, texts stop until a
  paid line replaces it; the web round keeps working.
- The °F | °C switch and the probability bars are web only: text messages stay in °F, and the SMS results and SCORE
  texts keep their "Edge +0.019" line without the "(beat baseline)" label (SMS copy wasn't part of Platform v2).
- Text replies run in the web process right after the webhook's 200; if the process restarts in between, the
  every-minute sweep answers instead (up to a minute late; the lock time is still the arrival time).
- Failure alerts need the database: if it goes down, jobs (and so alerts) stop, and `/healthz` and `/status` answer
  503 instead. Alerts cover jobs that fail; a job that silently stops running isn't detected yet.
- H1's latest observation refreshes with `refresh_forecasts` (every 20 min), so the prompt can show the previous
  hour's report for up to ~20 minutes after a new one is out (always labeled with its time). A voided H1 gets no text
  (the web `/me` page lists it under "Not scored").
- The benchmark is preliminary: 16 dates, one month, four stations, and no Nebius answers yet. Its bootstrap
  intervals under-cover with so few dates.
- The Blind Replay has three items. The v1 days have no "N of 82 sims" or AI lines (Normal baseline only); the frozen
  Friday live rounds that carry them join only once `blind_replay_v2.json` is exported and committed (T19 fallback).
- No outside-player feedback had arrived when v4's answer fix shipped, so it comes from own testing; its measure
  (`scripts/usage_metrics.py`, the share of text answers that couldn't be read) needs the live database and is run
  after deploy. The same goes for the outside-player evidence (`scripts/evidence_summary.py`): the numbers in
  `docs/SUBMISSION.md` are placeholders until it runs against the live site.
- Not built from the Linq brief's checklist: a `POST /api/brain` browser tester (the web live round at `/live` is the
  way to try the same game online) and a persisted page-visit counter (`/proof` counts unique text senders and
  `/leaderboard` counts players per channel instead). The iMessage contact card and confetti effect were cut (T17).
