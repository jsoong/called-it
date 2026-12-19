# Test fixtures

Recorded API payloads live in `tests/fixtures/<source>/` (added by the spike tasks T01, T03, T08, T11).
Keep each file trimmed (< 300 KB), with no secrets and nothing phone-shaped: `scripts/check_invariants.py` scans
this folder.

- `linq/` (T11, copied from Linq's docs on 2026-12-19): webhook events (`message.received` 1:1 iMessage, plus SMS,
  group and old-version variants; `message.failed`), our send bodies (reveal with `message.idempotency_key`,
  confetti settlement, `WEB` link alone, STOP confirmation with `override_optout`), send/reaction responses, error
  envelopes (401, 403/2024, 403/2008, 409, 429), subscription create/list and a chat. Each has a `_fixture` block
  (doc source, date, what changed). Phone numbers are `<PHONE_SENDER>` / `<PHONE_LINE>`: load them with
  `tests/linq_fakes.py: load_linq()`, which fills in fictional numbers at runtime. Notes: `docs/api-notes/linq.md`.
- `nebius/` (T08, 2026-12-19 ~19:00 UTC): **recorded** `models.json` (`GET /v1/models`, 24 models),
  `models_verbose_picked.json` (`?verbose=true`, trimmed to the two picks + Gemma) and `error_402_credit_exhausted.json`
  (what every completion returned while the account had no credits). **Constructed** (not recorded, labeled in their
  `_fixture` block): `chat_completion_qwen.json` and `chat_completion_gpt_oss.json`, in the OpenAI-compatible shape;
  replace them with recorded bodies after the first live run (`tests/test_nebius_live.py`). Used through
  `tests/nebius_fakes.py`. Notes: `docs/api-notes/nebius.md`.
- `iem/` (T03, fetched 2026-12-17): CLI JSON for KNYC/KMDW (Dec 10–16 rows), six Dec 14–16 CLI bulletins
  (header + temperature block) and NBS MOS runs 00/06/12Z for Dec 14–16 (both stations per file). Refresh with
  `python scripts/build_replay_v1.py --fetch`. Field notes: `docs/api-notes/iem.md`.
- T01 (fetched 2026-12-17 ~14:38 UTC by `python scripts/spike_weather.py`; checked offline by `tests/test_fixtures.py`).
  JSON fixtures are the unchanged (or field-trimmed) response plus a `_fixture` block with URL, fetch time and, for
  Open-Meteo, `x_ratelimit_cost`. Notes per source in `docs/api-notes/`, summary in `docs/SPIKE_REPORT.md`.
  - `openmeteo/`: `nbm_{KNYC,KMDW}.json` (NBM hourly °F, local time), `fallback_gfs_seamless_{KNYC,KMDW}.json`,
    `meta_{ncep_nbm_conus,ecmwf_ifs025_ensemble,ncep_gefs025}.json` (run/cycle times),
    `ensemble_{ecmwf_ifs025,gfs025}_{KNYC,KMDW}.json` (one family per call: 51 / 31 members, hourly, local time),
    `ensemble_combined_KNYC.json` + `ensemble_combined_native_KNYC.json` (both families in one call, GMT; hourly vs
    native 3-hourly, same run).
  - `nws/`: `station_{KNYC,KMDW,KMIA,KLAX}.json`; `observations_{KNYC,KMDW}.json` (26 h, trimmed properties; routine,
    special and text-less reports).
  - `awc/metar_KNYC_KMDW.json`: 30 h of METAR/SPECI JSON; the API returns a bare list, so it sits under `response`.
  - `acis/stndata_{KNYC,KMDW}_2026-12.json`: `maxt` Dec 1–17 (`"M"` for today).
  - `iem/cli_prelim_<product>.txt` (afternoon preliminary CLI bulletins for Dec 16, same trim as `cli_text_*`) and
    `iem/afos_list_{CLINYC,CLIMDW}_2026-12-16.json` (every CLI product issued that day). Named so the replay build's
    `cli_K*.json` / `cli_text_*.txt` globs don't pick them up.
