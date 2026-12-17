# Architecture

Kept current by every task. Target layout and rules: SPEC §2.1 and §3. This file says what exists **now**.

## Module map (as of T02)

| Module | What it does |
|---|---|
| `app/main.py` | `create_app(settings, now, changelog_path)`: engine + session factory, version info, Jinja templates, `/static`, routers. Module-level `app` for `uvicorn app.main:app`. Lifespan disposes the engine (T05 adds `init_db()` and the scheduler). OpenAPI/docs routes are off. |
| `app/config.py` | `Settings` (pydantic-settings) with every SPEC §8.5 variable; secrets are `SecretStr`; blank env values fall back to defaults; `get_settings()` caches. `nebius_model_list` parses `NEBIUS_MODELS`. |
| `app/db.py` | `normalize_database_url` (`postgres://` → `postgresql+psycopg://`), `make_engine`, `make_session_factory`, `ping` (`SELECT 1`). T05 adds `UTCDateTime`, models, migrations, drift check. |
| `app/version.py` | `resolve_sha(env)` (Railway → Render → `SOURCE_VERSION` → `GIT_SHA` → `"unknown"`), `resolve_version()` (newest changelog entry, else `"dev"`; see D-001). |
| `app/changelog.py` | Parses `data/changelog.yaml` into `ChangelogEntry`/`Change`, newest first; fills `<GITHUB_REPO_URL>` in tag links. |
| `app/ops/health.py` | `GET /healthz` (DB `SELECT 1` → 200, else 503; never external APIs), `GET /version`. |
| `app/channels/web.py` | Page routes and `render()`. Placeholders: `/`, `/live`, `/leaderboard`, `/proof`, `/about`, `/changelog` (real). |
| `app/templates/` | `base.html` (nav, `banner` block, footer attribution), page templates, `partials/building_banner.html`. |
| `app/static/site.css` | Base styles (18 px root font) that keep pages legible even without the Tailwind CDN. |
| `app/core/reference.py` | `p_ref(anchor_f, threshold_f, *, sigma_floor_f, continuity, members=None) -> Reference`: the single baseline entry point (SPEC §5.3). No members → Normal form `1 − Φ((T − c − x̂)/σ_floor)`; members → T02B (raises `NotImplementedError` until then). `Reference` mirrors the `forecast_snapshots` columns. Also `p_ref_normal`, `normal_cdf`, `EnsembleMembers` (family label/count), σ priors (`sigma_floor_for`) and `continuity_for`. |
| `app/core/thresholds.py` | `pick_threshold(anchor_f, band, p_of_threshold)` → `ThresholdPick` or `None` (SPEC §5.4): candidates `⌊x̂⌋−2…⌈x̂⌉+3`, valid `[0.15, 0.85]`, closest to the band target, ties → lower `T`. `band_for(date, slot)`, `question_slot(code, h1_index)`. Takes a `p_of_threshold` callable so it works for both reference forms. |
| `app/core/parser.py` | `parse_probability(text) -> Parsed(value, reason)` (SPEC §5.5, D-005). Regex + `Decimal`, no LLM. |
| `app/core/scoring.py` | `brier`, `edge`, `score_forecast(p, y, p_ref, p_raw, model_ps) -> ForecastScore` (mirrors `scores`), `aggregate_leaderboard(ScoreEntry...) -> [LeaderboardRow]` (mean edge desc, ties → more settled, provisional < 10; D-006). |
| `scripts/check_invariants.py` | SPEC §9 scans (frozen after T00; T22 may only add checks). See D-003. |

## Request flow

```
browser ─► FastAPI router (app/channels/web.py) ─► Jinja template (app/templates) ─► HTML
Railway health check ─► /healthz ─► app.db.ping(engine) ─► SELECT 1 on DATABASE_URL
autopilot deploy check ─► /version ─► sha from RAILWAY_GIT_COMMIT_SHA, version from data/changelog.yaml
```

## Core math flow (pure, `app/core`)

```
NBM anchor x̂, σ_floor, c ──► reference.p_ref(T) ──► thresholds.pick_threshold ──► T, P_ref(T)   (question opens)
player text ──► parser.parse_probability ──► p                                              (lock)
p, y, P_ref, P_raw, model p's ──► scoring.score_forecast ──► scores row ──► aggregate_leaderboard
```

## Tests

`tests/conftest.py` builds `Settings(_env_file=None)` with a temp SQLite file and an empty changelog, so tests never
read the developer's `.env`. Suites: health/version, pages (nav, attribution, banned words), config + DB URL,
changelog parsing, deploy files, invariant checker; core math (`test_core_*`: hand-computed
Normal values, threshold tables, the §5.5 parser table + property test, Brier/edge, leaderboard).
