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
