# Architecture

Kept current by every task. Target layout and rules: SPEC §2.1 and §3. This file says what exists **now**.

## Module map (as of T03)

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
| `app/timeutil.py` | `as_utc` (rejects naive), `local_midnight_utc`, `next_local_midnight_utc(day, tz)` (the CLI "final" boundary, SPEC §5.7), `iso_utc`. |
| `app/data/iem.py` | IEM URLs + pure parsing (T03): CLI JSON rows (`parse_cli_payload`, `cli_product_time`, `is_final_cli`, `settled_high`), raw CLI bulletin (`parse_cli_text`), NBS MOS rows (`parse_nbs_payload`, `nbs_daytime_max` = `txn` at 00Z, D-007) and the replay point-in-time run (`select_replay_run`, D-008). Async fetchers arrive in T06/T09. |
| `scripts/build_replay_v1.py` | Builds `data/replay/blind_replay_v1.json` + `docs/replay_v1_handcheck.md` from `tests/fixtures/iem/` (offline); `--fetch` refreshes the fixtures (read-only GETs); `--check` validates the committed JSON offline (schema, recomputed `p_ref`/`T`/band, NBS and CLI agreement, final-CLI rule, exact rebuild) — T03's extra gate. Selection rule: D-009. |
| `data/replay/blind_replay_v1.json` | 3 Blind Replay items (KNYC Dec 14, KMDW Dec 14, KMDW Dec 15) with `visible_before_answer` (the only fields a page may show before the answer). Served by T04. |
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

## Blind Replay v1 data flow (offline build, T03)

```
IEM NBS MOS 06Z run (txn @ 00Z) ─► x̂ ─┐
SPEC §5.4 band by date + slot ────────┼─► reference.p_ref / thresholds.pick_threshold ─► T, P_ref
IEM CLI JSON (final product) + bulletin MAXIMUM ─► official high ─► outcome
6 city-days ─► first combination covering low/mid/high + both stations (outcome-blind) ─► 3 items ─► JSON + hand-check doc
```

## Tests

`tests/conftest.py` builds `Settings(_env_file=None)` with a temp SQLite file and an empty changelog, so tests never
read the developer's `.env`. Suites: health/version, pages (nav, attribution, banned words), config + DB URL,
changelog parsing, deploy files, invariant checker; core math (`test_core_*`: hand-computed
Normal values, threshold tables, the §5.5 parser table + property test, Brier/edge, leaderboard); IEM parsing
(`test_iem.py`: final-CLI timestamps, bulletin cross-check, NBS `txn`, point-in-time run) and the replay data
(`test_replay_v1.py`: committed JSON = fresh build, hand values, outcome-blind selection, `--check` tamper cases).
