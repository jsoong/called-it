# Decisions

Deviations from SPEC/REQUIREMENTS and choices with consequences. Format: `## D-### <title> (T0x)` with Context /
Decision / Consequence.

## D-001 `/version` reads the release from the changelog (T00)
**Context:** SPEC §2 says `version` is "last tag or `dev`". Railway builds don't ship `.git`, so tags can't be read at
runtime, and adding a build-time variable would need a manual Railway setting per release.
**Decision:** `version` = newest entry in `data/changelog.yaml` (by date), else `"dev"`. Milestone cards add their
changelog entry in the same merge that the autopilot tags, so the two match.
**Consequence:** between milestones `/version` shows the last released version (correct). If a milestone merges without
its changelog entry, `/version` lags; the `sha` field (what the autopilot checks) is unaffected.

## D-002 Local interpreter is Python 3.14; deploy stays on 3.12 (T00)
**Context:** SPEC §2 targets Python 3.12 (local 3.12 or 3.13). The shared autopilot interpreter is 3.14, which pulls
newer library majors (Starlette 1.x, SQLAlchemy 2.1).
**Decision:** keep `.python-version` = `3.12` for Railway and ruff `target-version = "py312"`. Write code that runs on
both: use `TemplateResponse(request, name, context)` (the only form Starlette 1.x accepts) and avoid 3.13+ syntax.
**Consequence:** requirements use lower bounds only; Railway resolves the newest versions that support 3.12. If a
library drops 3.12, pin it.

## D-003 Invariant checker scope at freeze (T00)
**Context:** `scripts/check_invariants.py` is frozen after T00 (T22 may only add checks), so its scope must be right
now. SPEC §9 lists three scans.
**Decision:** all three scans as specified (same patterns, skip list and boundaries), plus:
- banned words also in `app/static/**`, all of `app/channels/**` (web and SMS copy lives there), all of `data/**`
  (replay and benchmark text is shown to players) and `docs/SUBMISSION.md`; case-insensitive;
- phone scan also covers `app/static/**`;
- extra boundary-anchored secret shapes: GitHub tokens, AWS key ids, Slack tokens, Discord/Slack webhook URLs;
- `env-secret`: literal values (≥ 8 chars, not equal to the `.env.example` value) of secret-named `.env` keys
  (`KEY|TOKEN|SECRET|SALT|PASSWORD|WEBHOOK_URL|NOTIFY_URL`, and `DATABASE_URL` with credentials) must not appear in
  any scanned file, including `.env.example`; findings name the key, never the value;
- `core-purity` (SPEC §3, AST-based): `app/core/**` must not import I/O, DB, network or non-core app modules
  (`app.db`, `app.models`, `app.config`, `app.data`, `app.services`, `app.channels`, `app.jobs`, `app.ops`, …),
  read the clock (`datetime.now/utcnow/today`, `date.today`, `time.time`) or call `open()`;
- `no-llm` (I3): `app/core/parser.py`, `app/core/scoring.py`, `app/services/settlement.py`, `app/services/play.py`
  must not import `openai`, `anthropic`, `litellm`, `langchain` or `app.services.models_llm`.
Files come from `git ls-files --cached --others --exclude-standard` (filesystem walk as fallback); `autopilot/`,
`.claude/` and `.autopilot/` are never scanned. Output never contains a secret value or a phone number.
**Consequence:** later tasks must keep model display names out of `models_llm` imports in `play.py` (use
`Settings.nebius_model_list` or a small shared module), keep user copy free of the banned words in all of
`app/channels/**`, and keep `app/core` free of clock reads (pass `now`).

## D-004 Placeholder `/live` and `/leaderboard` pages (T00)
**Context:** the T00 card lists placeholders for `/`, `/about`, `/changelog`, `/proof`, but SPEC §6.1 puts `/live` and
`/leaderboard` in the nav on every page, and NFR-11 rules out empty states.
**Decision:** both routes render a short "what you'll see here" page until T10/T18 replace them.
**Consequence:** no dead nav links from v1 on; T10 and T18 replace the route functions in `app/channels/web.py`.

## D-005 Parser details SPEC §5.5 leaves open (T02)
**Context:** answers lock permanently (no edits), so a wrong read can't be undone. §5.5 fixes the 30-case table and
the main rules but not a few common shapes: a special phrase next to another number, dashes between numbers,
temperatures written with a space or in words, and yes/no variants.
**Decision:** `app/core/parser.py` keeps every §5.5 rule and adds:
- a special phrase still wins first, but if the rest of the message names a *different* probability
  (`"not a coin flip, 70"`) the result is `ambiguous`; `"coin flip so 50%"` stays 0.50;
- a minus sign counts only at the start of a token (`(?<![\w.])-`), so `"65-70%"` is 65 and 70% (unique % → 0.70)
  rather than 65 and −70; `"-5"` and `"it's -10"` are still rejected as `out_of_range`;
- temperature exclusion also covers `°` after a space (`"41 °F"`), `º`, and `deg`/`degrees` (`"45 degrees? 70"` →
  0.70); `[FC]\b` stays "immediately after the number" as specified;
- `yeah`/`yep`/`yup`/`nope`/`nah` (and trailing `.!?`) count as bare yes/no; empty or blank text has reason `empty`;
- ASCII digits only; `％` counts as `%`; values are converted with `Decimal` so `"99.9"` stores exactly 0.999.
Reasons are `phrase`/`percent`/`fraction` on success and `empty`/`yes_no`/`no_number`/`ambiguous`/`out_of_range`.
**Consequence:** more replies get one polite re-ask instead of a wrong permanent lock. Channels pick their re-ask
copy from `Parsed.reason`.

## D-006 Leaderboard ties and fail-closed scoring inputs (T02)
**Context:** SPEC §5.8 ranks by mean edge, ties → more settled forecasts, but doesn't say what happens when both
match, and float sums (`(0.1 + 0.2) / 2`) can split a real tie.
**Decision:** `aggregate_leaderboard` compares means rounded to 9 decimals; rows equal on mean edge *and* settled
count share a rank (1, 2, 2, 4) and are listed by lower mean Brier, then participant id. Threshold picks use the same
9-decimal tie rule. `brier()` rejects probabilities outside [0, 1] or non-finite and outcomes other than 0/1
(`ValueError`); a model with no forecast gets `None`, never a score.
**Consequence:** leaderboard order is deterministic; a bad stored value stops scoring loudly instead of producing a
number (T09 must catch and alert, not skip silently).

## D-007 NBS daytime max comes from IEM's `txn` field, not `n_x` (T03)
**Context:** SPEC §5.10/§7 and WEB-2 say the Blind Replay anchor is the NBS "daytime max `n_x`". In IEM's MOS JSON
for `model=NBS`, `n_x` is null on every row; the max/min is in `txn` (00Z row = daytime max, 12Z row = overnight
min), with its NBM spread in `xnd`. Verified on all nine Dec 14–16 00/06/12Z runs for KNYC and KMDW.
**Decision:** `x̂` = `txn` on the row whose `ftime_utc` is 00Z the day after the target date
(`app/data/iem.py:nbs_daytime_max`). Same quantity the requirement means (NBM MOS daytime max), different field name.
**Consequence:** `docs/api-notes/iem.md` records the field. The window (~7 AM–7 PM local standard time) is the MOS
convention plus the data; the NBM text card page returned 403, so T01 should confirm it if it can reach the card.

## D-008 Point-in-time NBS run = latest cycle ≤ 07:00 UTC, which is the 06Z run (T03)
**Context:** SPEC §5.10: "the latest NBS run issued ≥ 6 h before 13:00 UTC on the target date". IEM only has the
00/06/12/18Z NBS runs for Dec 13–16 (its docs say hourly, then 1/7/13/19Z after 7 days; reality differs).
**Decision:** "issued" = the run's cycle time (`runtime_utc`), the only time IEM provides. Pick the latest run with
cycle ≤ 07:00 UTC on the target date → 06Z for all six city-days; fail closed if that run is more than 12 h older
than the cutoff (a stale run is not what a player saw that morning). Later runs (12Z) are kept in the fixtures to
prove they are never used.
**Consequence:** the 06Z text goes out about an hour after its cycle time, still before 7 AM local and the daytime
max window. Labels read "run 06Z" (SPEC §5.2 style).

## D-009 Blind Replay v1 item selection and JSON shape (T03)
**Context:** the card says "keep 3 items valid in [0.15, 0.85], cover low/mid/high bands, include both cities" but
not which 3 when more qualify; picking by outcome would bias the replay. SPEC §5.10 lists the item fields.
**Decision:** outcome-blind rule: list the 6 city-days by date, then KNYC (D1, slot 0) before KMDW (D2, slot 1);
keep the first 3-item combination (itertools order) that covers low, mid and high and both stations → KNYC Dec 14
(low), KMDW Dec 14 (mid), KMDW Dec 15 (high). Three distinct dates are impossible with both cities and all bands
(each date's two slots get two different bands), so dates may repeat. Items keep every §5.10 field plus audit fields
(`station_name`, `continuity`, `band`, `observed_high_time`, `nbm_run_utc`, `nbs_xnd_f`, `cli_product_utc`);
`sources` is an object `{nbm_mos, cli_json, cli_text}`; ids are opaque (`v1-1`…) so they reveal no date. The
document lists `visible_before_answer` (the only fields a page may show before the answer). The build also requires
the raw CLI bulletin's `MAXIMUM` to equal the JSON `high`.
**Consequence:** T04 renders pre-answer HTML from `visible_before_answer` only. `--check` fails if the JSON is not
exactly what the fixtures build, so hand-picked or edited items can't slip in.

## D-010 Blind Replay web flow: stateless history, whole-percent input, fail-closed deck (T04)
**Context:** SPEC §5.10 wants a stateless replay ("fresh state on reload; served from the static JSON") with a reveal
after each answer and a summary after 3, and §6.1 has `POST /replay/answer` return "reveal + next item / summary".
The summary needs the earlier answers, the card says nothing about bad input, and htmx comes from a CDN that a
projector network might block.
**Decision:**
- The page carries the player's own answers so far in a hidden field (`v1-1:30,v1-2:60`: opaque ids and whole
  percents, nothing secret). The server re-scores everything from the deck on each answer. A history that isn't the
  deck's first items in order, or an item id out of step, restarts at question 1 with a short note.
- The web input is a whole percent 0–100 (slider, number box, 10/30/50/70/90 quick picks that only set the value,
  then Lock). It is not run through the SMS parser: the form can only send a number. Empty or invalid input re-shows
  the same question with a hint and locks nothing; responses stay 200 so htmx swaps them in.
- One response holds the reveal and, below it, the next question (or the summary), so a stranger needs 4 page
  loads from landing to summary and no extra "Next" click.
- Plain form posts (no `HX-Request` header) get the full page, so the replay works without JavaScript;
  `GET /replay/answer` redirects to `/`.
- `create_app` loads the deck once; if it is missing or fails validation (including a `visible_before_answer` that
  names a hidden field), `/` shows "Blind Replay is paused" with no numbers and the rest of the site keeps serving,
  instead of refusing to boot.
- Pre-answer cards render a `ReplayPrompt`, a dataclass that has no date, baseline, observed-high or outcome field,
  built only from the document's `visible_before_answer` list.
**Consequence:** a reload always restarts (the history lives only in the page). The history is client-held, but it
only affects that browser's own summary; nothing is stored server-side in v1. T19's v2 deck reuses the same flow and
adds its raw-sims and AI lines to the reveal.
