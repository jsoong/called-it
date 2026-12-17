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
