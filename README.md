# Called It

The text game where you forecast today's weather against weather models and open-weight AI, and it texts you back
with who got it right. Built from scratch during Merry Shipmas 2026 (Linq main challenge, Nebius power-up).

**Status: building.** The deployable skeleton is in place (pages, health and version endpoints, test and invariant
harness). The games ship version by version; `/changelog` on the site lists what changed and why.

`SPEC.md` is the design, `docs/` holds progress, decisions and architecture, and `autopilot/` is the headless
Claude Code build runner (see `autopilot/RUNBOOK.md`).

## How it works (planned)

1. See a question: will the official high at a US weather station (New York Central Park `KNYC`, Chicago Midway
   `KMDW`) reach a threshold today? You see the morning forecast.
2. Call the chance from 0 to 100%, on the web (no login) or by text. Your first answer locks.
3. Then see the weather-model baseline, 82 physics simulations, open-weight AI picks and the crowd.
4. The official NWS reading settles it; everyone gets a Brier score (lower is better).

The default web page will be a 45-second **Blind Replay** of days that already settled.

## What's real, precomputed or mocked

- **Today:** placeholder pages only; no live questions, no text messages, no AI calls yet.
- **Real (as features ship):** official NWS readings settle every live question; forecasts are stored as shown.
- **Precomputed:** Blind Replay days are settled history prepared in advance and labeled on screen.
- **Mocked:** only inside automated tests (recorded payloads); never on a player-facing path.

## Data sources and attribution

- Forecasts and ensembles: [Open-Meteo](https://open-meteo.com/), licensed
  [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
- Official observations and daily climate reports: [NOAA / National Weather Service](https://www.weather.gov/)
  (public domain), via the [Iowa Environmental Mesonet](https://mesonet.agron.iastate.edu/).

## Run it locally

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt -r requirements-dev.txt   # .venv/bin/python on Linux/macOS
cp .env.example .env                                                              # optional; defaults work
.venv/Scripts/python -m uvicorn app.main:app                                      # http://127.0.0.1:8000
```

Local runs use SQLite (`sqlite:///./local.db`). `GET /healthz` checks the database; `GET /version` reports the
deployed commit (`RAILWAY_GIT_COMMIT_SHA`), the latest released version and the start time.

## Checks

```bash
python -m pytest -q -m "not live"      # offline tests (network tests are marked `live`)
python -m ruff check .                 # syntax + pyflakes
python scripts/check_invariants.py     # banned words, secrets, phone numbers, pure core, no LLM on scoring paths
```

## Deploy

Railway, one service, one replica, one worker (`Procfile`, `railway.json`), health check `/healthz`, Python 3.12
(`.python-version`), Postgres via `DATABASE_URL`. Every setting is listed in `.env.example`; set the same values as
Railway variables.

## AI tools

The application code is written by Claude Code (Claude Opus 5.5), one task card at a time, driven by the
`autopilot/` runner, with tests at each step. At runtime, open-weight models on Nebius Token Factory will forecast
alongside players; they never parse answers, settle questions or score anyone.

All application code was written from Dec 17, 2026 in this repo (the initial commit was the spec and the autopilot
runner only).

## Libraries

FastAPI, Starlette, Uvicorn, Jinja2, SQLAlchemy, psycopg, httpx, pydantic-settings, APScheduler, python-multipart,
PyYAML, segno, tzdata; Tailwind CSS and htmx from a CDN. Development: pytest, pytest-timeout, respx, ruff,
time-machine.

## Known limits

- Work in progress: most pages are placeholders until their version ships.
