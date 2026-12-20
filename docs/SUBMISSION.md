# Called It: submission draft (Platform v2)

Draft for the Merry Shipmas 2026 portal (Linq main challenge, Nebius power-up). Everything in `<ANGLE_BRACKETS>` or
`[square brackets]` is a placeholder for Jason to fill in by hand before pasting; nothing private belongs in this
file. Fill-in steps are under "Before you paste" at the end.

---

## Title

**Called It**: the weather forecasting game you play by text

## Retell line

> The text game where you forecast today's weather against weather models and open-weight AI, and it texts you back
> with who got it right.

## Hook (30 seconds)

> Text our number, or play on the web with no login, to call live US temperatures in 30 seconds. You see the morning
> forecast; the NBM-centered baseline, 82 physics simulations and open-weight AI picks stay hidden until you lock.
> Then you see who's ahead, and you're scored automatically when the official NWS reading comes in.

The Nebius models run since T08 (see "Nebius proof"). If they stop before you submit (e.g. the account runs out of
credits and reveals say "no forecast"), use this version instead, so the hook never promises a number the app
doesn't show:

> Text our number, or play on the web with no login, to call live US temperatures in 30 seconds. You see the morning
> forecast; the NBM-centered baseline and 82 physics simulations stay hidden until you lock. Then you see who's ahead,
> and you're scored automatically when the official NWS reading comes in.

## Links

- Live site: `<PUBLIC_BASE_URL>` (the Railway URL; the home page is the Blind Replay)
- Source code: `<GITHUB_REPO_URL>` (public repo; README explains what's real, precomputed or mocked)
- Changelog: `<PUBLIC_BASE_URL>/changelog` (v1–v4 and Platform v2, each change with its source and evidence)
- Proof: `<PUBLIC_BASE_URL>/proof` (texting features with live counts, anonymized text round trips, AI models)
- Status: `<PUBLIC_BASE_URL>/status` (each data source and job's last success, text line expiry)
- Health and redacted turns (no sign-in): `<PUBLIC_BASE_URL>/api/health`, `<PUBLIC_BASE_URL>/api/turns`

## What changed in Platform v2

Platform v2 is internal release v4 plus one shipped change for each peer note (all on the web; scoring, settlement
and the text bot are unchanged):

- **PN-1 (@valentin), "Let me type 35":** the number box now sits right beside the 10/30/50/70/90 presets on the
  Blind Replay and the live round, so any whole chance from 0 to 100 goes straight in.
- **PN-2 (@eliot), °C and the edge sign:** a °F | °C switch converts temperatures on screen (questions are still set
  and settled in °F), and every edge reads "+0.019 (beat baseline)" or "−0.019 (behind baseline)" with "Edge =
  Baseline Brier − Yours; positive is better" beside it.
- **PN-3 (@ilya-fayerman), "say what I'm competing against":** the first line of the replay and the live round is
  "Beat the forecast: call the temperature against weather models and open-weight AI, and we score your Brier edge
  automatically." Streaks are left for later.
- Also: reveal cards draw each chance as a bar, and no text on the site is smaller than 16 px.

## How judges play

No phone and no login needed on the web:

1. **Blind Replay** (`/`, about 45 seconds): three settled days. See the city, station, morning NBM forecast and the
   threshold, call the chance (type any whole number or tap a preset), lock, then see the official high, the
   baseline and both Brier scores. The °F | °C switch above the card converts the temperatures on screen.
2. **Live round** (`/live`): today's real New York and Chicago questions (daily highs, plus Central Park's temperature
   at 9 AM, 3 PM or 9 PM ET). Lock a chance and the reveal shows the baseline, the raw "k of 82 sims", the AI line and
   the crowd (once 3+ people locked), all as they stood when your answer arrived.
3. **My calls** (`/me`): your scorecard once the official reading arrives (overnight for daily highs, about 10
   minutes after the hour for the fixed-hour question).
4. **Leaderboard** (`/leaderboard`), **Proof** (`/proof`), **Changelog** (`/changelog`).

By text (iMessage or SMS): text **`PLAY <JUDGE_KEYWORD>`** to **`<LINQ_PHONE_NUMBER>`**. That private keyword skips the
public player cap and marks you as a tester, so your calls never count in the outside-player totals. Reply with a
chance like `65`, `65%`, `7 out of 10` or `seventy`; your first answer locks. `HELP`, `SCORE`, `WEB` and
`STOP` work any time. The home page also has a Play by text panel with the number, a QR code and PLAY/START buttons.
The text line is a live Linq sandbox line until Dec 26, 2026 (`/status` shows the exact expiry); after that the web
round keeps working.

## Linq proof

What the Linq brief asks for and where it is (checked against the code at Platform v2):

- **Live line:** a real Linq number, live now on the Linq sandbox (100 contacts, expires Dec 26, 2026; `/status`
  shows the expiry and the contact count). A peer reviewer played on it by text (PN-3: "Sending and receiving
  through Linq worked smoothly, with no app or login needed").
- **Real number, inbound first, task done in the chat:** text PLAY (or START) and the whole game runs in the thread:
  one question per message, the reveal right after your answer, the next question, and a results text after the
  official reading (held overnight until 07:30 ET). The first message has no link; STOP silences the thread until
  PLAY.
- **Hosted on our own server:** FastAPI on Railway, Linq V3 webhooks to `POST /webhooks/linq`, every webhook
  signature-checked (Standard Webhooks HMAC-SHA256, 5-minute window, unsigned or tampered → 401), deduplicated and
  stored with phone numbers replaced by salted hashes.
- **iMessage craft:** typing indicator from the moment an answer locks, a "like" tapback on the text that locked it,
  idempotency keys on every send (a retry can't double-text), a group-chat guard (one "text us 1-on-1" reply), and
  a fallback that keeps SMS/RCS working without the iMessage-only features. `/proof` lists each, with live counts
  from the message log.
- **Public page with a START button:** the Play by text panel on `/`, `/live` and `/me` shows the number, a
  `Text PLAY now` button, a `START` button (`sms:` link with START filled in) and a QR code. PLAY and START both
  start the game.
- **Redacted messages on a public page:** `/proof` lists the last 10 text round trips (time, iMessage/SMS/RCS, what
  happened, question code, typing and tapback, reply time) with no phone numbers, chat ids, names, message text or
  probabilities; the same feed as JSON at `/api/turns`.
- **Open without sign-in:** `GET /api/health` (= `/healthz`, database check) and `GET /api/turns`.
- **Counts:** unique Linq senders (outside players, testers excluded, people pointed to the web at the cap) on
  `/proof`; players on the web and by text on `/leaderboard`.
- **Not built (be upfront if asked):** the brief's `POST /api/brain` browser tester (the web live round at `/live` is
  the way to try the same game online, through the same game code) and a persisted page-visit counter. The contact
  card and confetti effect were cut for time.

## Nebius proof

Since T08, two open-weight models from different families answer every live question through Nebius Token Factory:
**Qwen3 30B** (`Qwen/Qwen3-30B-A3B-Instruct-2507`, Alibaba, released Jul 30, 2025) and **gpt-oss 120B**
(`openai/gpt-oss-120b`, OpenAI, released Aug 5, 2025). A background job asks them, at temperature 0 with JSON mode,
for a probability given exactly the facts players see before locking, and only when those facts change (an input
hash), so no AI call ever runs on a player's request. Every call is logged (model ID, prompt hash, request, raw
response, response time, tokens, cost estimate, UTC time). Code: `app/data/nebius.py` (OpenAI-compatible
`/chat/completions`), `app/core/model_prompt.py` (model IDs, prompt, strict parser), `app/services/models_llm.py`
(the input-hash gate); the key is read from `NEBIUS_API_KEY` and never committed.

- Model name **and actual response time** beside each pick: every reveal ("gpt-oss 120B 37% in 748 ms" by text;
  "answered in 748 ms" on the web), `/proof` (median response per model and one real logged request and response)
  and the server response `/proof.json` (`median_response_ms`, `sample.response_ms`).
- Fill in before submitting: `[N]` logged calls and median response `[ms]` per model from `/proof.json`, and a
  screenshot of Token Factory's usage page showing the recorded tokens.
- If the models stop running before you submit, say so here and don't claim the power-up proof checks.

## AI tools used

- **Building:** Claude Code with Claude Opus 5.5 wrote the application code, one task card at a time, driven by a
  headless runner (`autopilot/`) that merges, tags and deploys only after the tests, lint and invariant checks pass.
  `SPEC.md` is the design it built from; `docs/PROGRESS.md` and `docs/DECISIONS.md` record each task.
- **Runtime:** two open-weight models on Nebius Token Factory (Qwen3 30B, gpt-oss 120B) forecast alongside players
  from a background job (see above). No AI reads answers, settles questions or scores anyone: parsing, settlement and scoring are plain
  rules, enforced by a check that fails the build if a model client is imported on those paths.

## Built from scratch

All application code in this repository was written from Dec 17, 2026. The initial commit (Dec 17, 08:15 ET)
contained only the spec and the autopilot runner; no code was copied from earlier projects. Public libraries used:
FastAPI, Starlette, Uvicorn, Jinja2, SQLAlchemy, psycopg, httpx, pydantic-settings, APScheduler, python-multipart,
PyYAML, segno, tzdata; Tailwind CSS and htmx from a CDN; for development pytest, pytest-timeout, respx, ruff and
time-machine. Data: Open-Meteo (CC BY 4.0), NOAA / National Weather Service via the Iowa Environmental Mesonet,
AviationWeather.gov and NOAA RCC ACIS (public domain).

## Outside-user evidence

Fill in from the live database (no phone numbers anywhere; testers excluded from every outside total and counted
beside it):

- Outside players: **[N]** ([W] web, [T] by text); testers excluded: [X]
- Answers: **[A]**; settled against an official NWS reading: **[S]**; testers excluded: [XA] answers
- Outside players with at least one settled answer: **[NS]**; active on 2+ days: **[N2]**
- Text contacts: [C] outside ([STOP] texted STOP); testers excluded: [XC]
- Daily new / active outside players: [paste the table from the script]
- Invite tags: [paste the line from the script]
- Feedback: [F] messages from outside players; quotes only from people who agreed to be quoted: [quote 1], [quote 2],
  [quote 3]
- v4 change measured on real texts: text answers that couldn't be read, outside players, [n] answer texts:
  v3 rules **[a]%** → v4 rules **[b]%**; "reply with one chance" nudges before vs after the v4 deploy: [c]% → [d]%

How to get the numbers (read-only; prints totals only and never the admin token):

```bash
python scripts/evidence_summary.py     # GET /admin/export/evidence from PUBLIC_BASE_URL with ADMIN_TOKEN (.env)
python scripts/usage_metrics.py --change-at <v4 deploy time, ISO with Z>   # the v4 before/after measure
```

`evidence_summary.py` prints these numbers as Markdown lines (plus the daily table and invite tags), ready to paste
over the placeholders. If `/help` specified a format for outside-user proof, reshape the lines to match it.

## 60-second video script

Record on the live site and a real iPhone; keep an offline copy.

1. **0–5 s:** the live landing page; say the retell line: "The text game where you forecast today's weather against
   weather models and open-weight AI, and it texts you back with who got it right."
2. **5–35 s:** iPhone screen recording. Text `PLAY` to the game number → one message with what we store, how to
   STOP and the first question with the NBM forecast. Reply `65` → typing indicator and a like on your answer → the
   reveal: you vs the NBM-centered baseline vs the raw "k of 82 sims" (and the AI line), then the next question.
   Voice-over: "The baseline and 82 simulations were hidden until I locked."
3. **35–50 s:** web Blind Replay: lock a call, flip to the settled NWS high, the Brier scores and your edge; then
   `/proof` with the anonymized text feed.
4. **50–60 s:** the automatic results text after an official reading (the shadow S0, an hourly H1 or a daily high),
   the leaderboard, and `/changelog` showing v1–v4 and Platform v2. End on the URL and the number.

Notes: point at the AI line (each model's pick with its response time) only if the reveal shows numbers, not "no
forecast"; there's no confetti or contact card (cut), so don't promise them.

## Q&A cheat sheet

1. **Real vs mocked?** Live Open-Meteo NBM and 82-member ECMWF + GEFS ensembles, live official NWS readings (IEM CLI,
   METAR), live Linq texts. The Blind Replay (and the preliminary benchmark) replays verified, settled, stored
   snapshots and says so. Nothing on the live path is mocked; the Nebius picks are real background calls, logged on
   `/proof`.
2. **Under the hood?** FastAPI opens rolling questions (D1 New York, D2 Chicago, fixed-hour H1) anchored on
   `ncep_nbm_conus`, with per-model demeaned, spread-floored ensemble members; jobs refresh models only when their
   inputs change; answers lock blind; a poller settles only from the official final CLI or a routine METAR T-group and
   ranks by mean Brier edge.
3. **Why an NBM-centered baseline and raw 82 sims?** Raw 25 km ensembles carry station bias, too little spread and
   51-vs-31 clumping between the two models, so each model's members are demeaned and recentered on the 2.5 km NBM
   with a per-station spread floor: an honest zero line. The raw "k of 82 sims" count still shows in every reveal and
   has its own leaderboard row.
4. **Built this week?** Every line of application code started Dec 17, 2026 in this new repo; nothing was copied
   from earlier projects. Claude Code built it; the runtime models are disclosed in the README.
5. **What breaks first at scale?** The Linq sandbox's 100-contact cap and the per-chat send rate, then Open-Meteo's
   free tier. Mitigated by per-cycle ensemble caching, 15-minute IEM caching, input-hash model caching and contacts
   reserved for judges; next would be paid Linq lines and a self-hosted Open-Meteo.
6. **Who is it for?** Anyone who checks the weather every morning: today you never learn whether your hunch beats the
   weather models or AI. Called It scores you automatically, by text, in 30 seconds.
7. **Hardest technical problem?** Point-in-time fairness: the reveal and the score use exactly what existed when your
   answer arrived (snapshot, raw sims, model picks), settlement uses only the final official report or the routine
   METAR's 0.1 °C T-group, and inter-model clumping is removed before the baseline is drawn.

## Before you paste

- [ ] Replace `<PUBLIC_BASE_URL>`, `<GITHUB_REPO_URL>` and `<LINQ_PHONE_NUMBER>`, and `<JUDGE_KEYWORD>` with the
      live private keyword (only in the portal text, never in this repo).
- [ ] Run `python scripts/acceptance.py --base-url <PUBLIC_BASE_URL>` (read-only; exit 0 expected, checks
      `/changelog` lists v1–v4).
- [ ] Run the two evidence commands above and replace every `[bracket]` in "Outside-user evidence".
- [ ] Pick the hook and the Nebius paragraph that match what's live.
- [ ] Text `PLAY <JUDGE_KEYWORD>` from a phone once and check the reply, the reveal and `/proof`.
