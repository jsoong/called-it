# CLAUDE.md — operating rules for coding agents in this repo

You are building **Called It** (iMessage + web weather forecasting game; Merry Shipmas 2026, Linq + Nebius).
`SPEC.md` is the design and holds your task card (§12). `docs/REQUIREMENTS.md` is Jason's product spec (read-only).
You usually run **headless under the autopilot** (`autopilot/`): one task per session, in your own git worktree,
with nobody watching. Work like a careful senior engineer who must leave the repo better documented than they found it.

## Your environment

- Windows laptop (also works on Linux/macOS). Shells: Bash (Git Bash) and PowerShell. Prefer Bash for git and
  POSIX-style commands; use PowerShell only for Windows-specific things.
- **Python: always use the shared interpreter in `$AUTOPILOT_PYTHON`** (absolute path, forward slashes):
  - Bash: `"$AUTOPILOT_PYTHON" -m pytest -q` · PowerShell: `& $env:AUTOPILOT_PYTHON -m pytest -q`
  - Install deps after editing requirements: `"$AUTOPILOT_PYTHON" -m pip install -r requirements.txt -r requirements-dev.txt`
  - If `$AUTOPILOT_PYTHON` is empty (interactive use), use `.venv/Scripts/python.exe` (Windows) or `.venv/bin/python`.
- You are in a worktree under `.claude/worktrees/<name>` on branch `worktree-<name>`. The main checkout is off-limits.
- `.env` is copied into your worktree (gitignored). Read secrets through `app.config`; never print them.
- Commands must finish on their own within 5 minutes. **Never** start servers, watchers or anything in the
  background (a headless run waits for background work and stalls). Test HTTP with FastAPI `TestClient`.
- No interactive commands (no editors, no prompts, no `git add -p`).
- Web access (when your task allows it): read-only GETs to public docs and the weather APIs in SPEC §7.

## How to work a task

1. Read SPEC §0–§3, your card in §12 and every section it references; newest `docs/PROGRESS.md` entries;
   `docs/DECISIONS.md`; relevant `docs/api-notes/*.md`; `git log --oneline -15`.
2. Make a short plan (in your head or a scratch note you delete). Then build in small, tested steps.
3. **Commit early and often on your branch** (`git add -A && git commit -m "feat(T07): …"`), at every green step.
   If a usage limit or crash interrupts you, those commits are what survives. (When the autopilot stops, it saves
   anything uncommitted in a `wip(...)` commit; on resume, check it and tidy up in your next commit.)
4. Tests first-class: every behavior in the card's "Done when" has a test. Offline by default; anything that needs
   the network gets `@pytest.mark.live`. Use fixtures from `tests/fixtures/`. Inject clocks; never sleep for real.
5. When reality differs from SPEC (an API field, an endpoint, a limit): follow reality, keep the requirement's
   behavior, write a `D-###` entry in `docs/DECISIONS.md`, and update `docs/api-notes/`.
6. Stay in scope. Out-of-scope ideas go to `docs/BACKLOG.md` with a one-line rationale.

## Finish a task (Definition of Done)

1. All "Done when" items of your card are true.
2. These pass in your worktree (the autopilot reruns them; they must pass):
   `"$AUTOPILOT_PYTHON" -m pytest -q -m "not live"` · `"$AUTOPILOT_PYTHON" -m ruff check .` ·
   `"$AUTOPILOT_PYTHON" scripts/check_invariants.py` (once it exists)
3. Docs updated (only what changed):
   - `docs/PROGRESS.md`: append your entry (format in SPEC §11) — what you built, decisions, how you verified, follow-ups.
   - `docs/ARCHITECTURE.md` if modules or flows changed; `docs/DECISIONS.md` for deviations;
     `docs/api-notes/` for verified external facts; `README.md` if setup or user-visible behavior changed;
     `.env.example` for new settings; `docs/BACKLOG.md` for leftovers; `data/changelog.yaml` only if your card says so.
4. `git status` is clean and everything is committed with a conventional message naming the task id.
5. Your final message: ≤ 10 lines of summary, then **exactly one** final line:
   - `RESULT: DONE`
   - `RESULT: BLOCKED <what is missing, and exactly what Jason must do>` — only when you truly can't proceed
     (missing key/input with no fallback in the card). Finish everything else first.
   - `RESULT: FAILED <why the card can't be done as written>`

## Never

- Push, tag, merge into `main`, switch branches, rebase, `reset --hard`, delete branches, or touch worktrees.
  The autopilot merges, tags, pushes and deploys after checking your work.
- Edit `autopilot/**`, `SPEC.md`, `CLAUDE.md`, `docs/REQUIREMENTS.md`, `docs/BUILD_LOG.md`, `.claude/**`,
  `.worktreeinclude`, `.env`, `feedback/**`, `docs/briefs/**` (they belong to Jason or the autopilot), or
  `scripts/check_invariants.py` after T00 (T22 may only add checks). This includes edits through the shell: the
  autopilot diffs your branch against `main` and sends any change to these files back to you to undo.
- Send real iMessages/SMS, create Linq webhook subscriptions, or call external endpoints with side effects from
  tests or scripts. Run Railway/GitHub CLIs or deploy anything.
- Print, log or commit secrets; put phone numbers in fixtures, logs, docs or commits.
- Copy code from other projects (this repo must be all-new work from Dec 17, 2026; public libraries are fine and
  get listed in README).
- Weaken, skip, `xfail` or delete tests or gates to get green. Fix the cause.
- Use `bet`, `odds` or `wager` in anything a user can see. Say "chance", "probability", "forecast".
- Invent numbers on a live path. If data is missing, fail closed and show an honest paused/"no forecast" state.
- Ask questions or wait for answers — nobody is there. Decide, record the decision, keep going.

## Product guard rails (from REQUIREMENTS; tests enforce them)

- **Blind until lock:** baseline %, raw-sims count, AI %s and crowd % for an open question are invisible to anyone
  who hasn't locked it — on every page, API, SMS and the `/proof` feed. One function in `services/play.py` decides.
- **Point in time:** reveals use the snapshot the player was shown and model snapshots with `model_ts ≤ lock_ts`.
- **Settle only from official readings** with the exact timestamp rules in SPEC §5.7. No LLM in parse/settle/score.
- **SMS:** inbound-first, STOP is permanent, plain text, ≤ 6 lines, ≤ 3 messages per inbound, first outbound has no link.
- **Privacy:** store Linq chat id + salted phone hash only; nothing phone-shaped on public pages or exports.
- **Honesty:** `LIVE`/`REPLAY` banners; precomputed items labeled; README says what's real, precomputed, mocked.

## Style

- Python 3.12, type hints, small modules, pure functions in `app/core/`, services own DB logic, channels only render.
- All times UTC in storage (`datetime` with `tzinfo`); convert with `zoneinfo` for display.
- Clear names over comments; a docstring on every public function in `core/` and `services/`.
- Copy that users read: short, concrete, friendly, no hype. Projector-legible (≥ 16 px body).
