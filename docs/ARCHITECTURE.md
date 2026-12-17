# Architecture

Kept current by every task. Target layout and rules: SPEC §2.1 and §3. This file says what exists **now**.

## Module map (as of T00)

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
| `scripts/check_invariants.py` | SPEC §9 scans (frozen after T00; T22 may only add checks). See D-003. |

## Request flow

```
browser ─► FastAPI router (app/channels/web.py) ─► Jinja template (app/templates) ─► HTML
Railway health check ─► /healthz ─► app.db.ping(engine) ─► SELECT 1 on DATABASE_URL
autopilot deploy check ─► /version ─► sha from RAILWAY_GIT_COMMIT_SHA, version from data/changelog.yaml
```

## Tests

`tests/conftest.py` builds `Settings(_env_file=None)` with a temp SQLite file and an empty changelog, so tests never
read the developer's `.env`. Suites: health/version, pages (nav, attribution, banned words), config + DB URL,
changelog parsing, deploy files, invariant checker.
