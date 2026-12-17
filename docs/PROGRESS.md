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
