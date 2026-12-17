# Called It autopilot: runbook

The autopilot builds Called It with Claude Code running headless, one task at a time from `autopilot/tasks.toml`.
Each task runs `claude -p` in its own git worktree. The runner checks the work itself, merges it into `main`, tags
milestones, pushes (Railway deploys `main`), confirms the deploy, and removes the worktree. It waits out usage limits
and resumes the same session. It also writes a status page with an ETA and sends updates to your phone.

You start it once and re-run the same command after anything goes wrong. All state lives in `.autopilot/`.

---

## 1. One-time setup (about 20 minutes, Windows / PowerShell)

1. **Claude Code**
   - `claude update`, then `claude --version`. You need **2.1.259+**. On **2.1.348+** Claude Code waits out a
     5-hour limit inside the session; on older versions it exits and the runner waits, then resumes the same session.
   - In the repo folder, run `claude` once: check you're signed in with your Max subscription (`/status`) and look at
     `/usage`. Note your **weekly** headroom and reset time. The build is roughly 20–25 hours of Opus work, and chats
     on the same account draw on the same limits. If the weekly cap looks tight, decide now: buy extra usage when
     needed (`/usage-credits`), or cut the optional benchmark up front (`autopilot cut T20`).
   - Make sure `ANTHROPIC_API_KEY` is **not** set. The runner strips it from agent runs anyway, so headless runs
     never bill an API key.
   - Git for Windows (Git Bash) must be installed. Claude Code's Bash tool uses it.
2. **Repo**
   - Create an empty **public** GitHub repo `called-it` and clone it, e.g. to `C:\dev\called-it`.
   - Unzip the kit into the clone, so that `SPEC.md`, `CLAUDE.md` and `autopilot\` are at the top level.
3. **Initialize** (from the repo root):
   ```powershell
   py autopilot\autopilot.py init
   ```
   This creates `.venv` (the agents and gates use it), creates `.env` with a random `ADMIN_TOKEN`,
   `PHONE_HASH_SALT` and an ntfy topic, installs a git **pre-push guard** (agent sessions can't push; only the runner
   can), and checks `.gitignore`.
4. **Commit the kit** (the spec-before-code commit):
   ```powershell
   git add -A; git commit -m "chore: requirements, spec and autopilot kit"; git push -u origin main
   ```
5. **Phone updates**
   - Install **ntfy** on Android and subscribe to the topic in `.env` (`AUTOPILOT_NOTIFY_URL=https://ntfy.sh/called-it-…`).
   - Then run `.venv\Scripts\python autopilot\autopilot.py notify-test`.
   - A Discord or Slack webhook URL also works in that variable.
6. **Keep the laptop awake.** Plug it in, run `powercfg /change standby-timeout-ac 0`, and set "When I close the lid"
   to **Do nothing** on AC. The runner also blocks sleep while it runs.
7. **Check everything:**
   ```powershell
   .venv\Scripts\python autopilot\autopilot.py doctor --probe  # setup + one tiny real request with the routed flags
   .venv\Scripts\python autopilot\autopilot.py selftest        # ~1 min, fake claude, no usage: proves the runner on Windows
   ```

## 2. Kick off

First a real smoke test: one task, watched (about 30–45 minutes, and it's work you need anyway).

```powershell
.venv\Scripts\python autopilot\autopilot.py run --once --only T00
```

In a second window run `autopilot watch`. You want tool calls, `RESULT: DONE`, gates passing, a merge and a push, and,
once Railway is connected, `live at <sha>`. Then start the loop and leave it:

```powershell
pwsh -File autopilot\run.ps1        # restarts the runner if it crashes
# or simply:
.venv\Scripts\python autopilot\autopilot.py run
```

Order: **v1 first** (T00 → T02 → T03 → T04, about 2½–3 h of agent work), then the weather spike and the live game,
with the **Linq bot (T12) ahead of the web round (T10) and Nebius (T08)** so Wave 1 can play by text before Friday
noon. Do these in parallel; the runner detects each one by itself:

| When | You do | Detected by |
|---|---|---|
| Now | **Railway (H05).** New Project → Deploy from GitHub repo → `called-it`. Add **PostgreSQL**. On the app service, set Variables `DATABASE_URL=${{Postgres.DATABASE_URL}}`, `APP_ENV=prod`, `ADMIN_TOKEN` and `PHONE_HASH_SALT` (copy from `.env`), and `NWS_USER_AGENT`. Generate a domain and put it in `.env` **and** Railway as `PUBLIC_BASE_URL`. Use the **Hobby** plan (the Trial plan restricts outbound network). Keep 1 replica. | `/healthz` answers |
| By 9 AM | Paste the **Linq** and **Nebius** challenge briefs into `docs\briefs\linq.md` and `nebius.md` (H01/H02) | files appear |
| By noon | **Linq sandbox** at dashboard.linqapp.com/sandbox-signup. Put `LINQ_API_KEY`, `LINQ_PHONE_NUMBER` and `LINQ_SANDBOX_EXPIRES_AT` (must be ≥ Dec 23 23:59 UTC) in `.env` and Railway (H06). The Linq tasks can't start without it | `.env` |
| By noon | **Nebius** key → `NEBIUS_API_KEY` in `.env` and Railway (H04) | `.env` |
| By 2 PM | Ask `/help` the 4 questions → `docs\briefs\help-answers.md` (H03) | 4 bullets |
| After v1 is live | Give 2 peer reviews (≥ 45 s each) and post v1 in `#show-your-v1`, then `autopilot done H07` | you |
| Fri 8:30 AM | Text **PLAY** from your phone, check the typing indicator, tapback and reveal, then `autopilot done H08`. No reply? See README → "Linq setup" (webhook URL + signing secret) | you |
| Fri 9 AM | Paste ≥ 2 peer notes into `feedback\peer-notes.md` (format in `feedback\README.md`) (H09) | 2 entries |
| Fri 10 AM | Gate B: S0 settled on `/status` (its tester forecast scored), and web + text work end to end, then `autopilot done H11`. Optional: the S0 text check below | you |
| Before Fri noon | Wave 1: 5–10 friends/family text `PLAY <TAG>`, then `autopilot done H10` | you |
| Sat 1 PM | Outside-user feedback → `feedback\user-feedback.md` (H12) | 1 entry |
| Sat 8–10 PM | Feature freeze at 8 PM. Record the 60 s video (script in `docs\SUBMISSION.md`). **Submit by hand**, save the receipt | you |

The runner re-reads `.env` every loop and copies it (plus `feedback\` and `docs\briefs\`) into kept worktrees, so
new keys take effect without a restart. The deployed app reads **Railway's** variables, so add each key there too.

**S0 text check (optional, Friday after 7:30 AM ET).** S0 settles from the official report around 1–6 AM with the
built-in tester's forecast scored. To also see its settlement text on your phone once the Linq bot is live: text
`PLAY JUDGE` to the number (marks you as a tester), then, with `ADMIN_TOKEN` and `PUBLIC_BASE_URL` from `.env`:

```powershell
curl.exe -X POST -H "Authorization: Bearer <ADMIN_TOKEN>" "<PUBLIC_BASE_URL>/admin/shadow/attach-testers?date=2026-12-17&p=0.6"
curl.exe -H "Authorization: Bearer <ADMIN_TOKEN>" "<PUBLIC_BASE_URL>/admin/shadow"        # note S0's id
curl.exe -X POST -H "Authorization: Bearer <ADMIN_TOKEN>" "<PUBLIC_BASE_URL>/admin/settlements/<id>/resend?force=1"
```

Settlement texts are held between 11 PM and 7:30 AM ET, so a resend before 7:30 arrives at 7:30.

`autopilot` below means `.venv\Scripts\python autopilot\autopilot.py`.

## 3. Watching it headless

- **Phone (ntfy).** Quiet updates when a task finishes or the runner starts. Loud ones for usage-limit pauses
  (with the resume time), BLOCKED/FAILED tasks, "waiting on you", due and overdue human steps, failed deploys,
  milestone tags, freeze and finish.
- `autopilot status` prints `.autopilot\STATUS.md`. It shows the current task, effort, last tool call, progress
  weighted by estimate, the ETA, each gate's projected time vs due time (on track / AT RISK), what's waiting on you,
  and a table of every task.
- `autopilot watch` refreshes the dashboard every 10 s and shows the live tool calls.
- Files: `.autopilot\runner.log` (runner), `.autopilot\events.ndjson`, `.autopilot\logs\T07-r01.jsonl` (raw
  stream-json per run), `docs\BUILD_LOG.md` on `main` (one row per merged task).

**ETA.** Each task has `est_min`. After two tasks finish, the runner scales the remaining estimates by your
actual/estimate ratio. Usage limits: until the first real one, the projection **assumes** about 2.5 h of work per
5-hour window followed by about 2.5 h of waiting (`[status]` in `config.toml`), and says so. After a real limit it
switches to what it measured. It also models `not_before` times and the soft inputs (peer notes, user feedback) at
their due times. The optional benchmark (T20) only starts if the projection leaves ≥ 4 h of slack before the freeze.

## 4. Routing and flags

| Complexity | Runs as | Tasks |
|---|---|---|
| low | `--model claude-opus-5-5 --effort xhigh` | T00, T16, T23 |
| medium | `--model claude-opus-5-5 --effort xhigh` | T01, T02, T03, T04, T05, T08, T10, T11, T14, T17, T18, T19, T20, T21, T22 |
| high | `--model claude-opus-5-5 --effort max` | T02B, T06, T07, T09, T12, T13, T15 |

Max is kept for the ensemble math (T02B), the weather adapters (T06: member aggregation, local-day maxima, the
final-report rule), the game engine (T07), settlement and scoring (T09), the Linq bot (T12), the independent review
(T13) and H1 (T15).

To move a task, edit its `complexity` in `tasks.toml`. To change a tier, edit `[claude.effort]` in `config.toml`.
The level is also set as `CLAUDE_CODE_EFFORT_LEVEL` for each run. That variable outranks `--effort`, so a stray
global setting can't override the routing, and it's how `max` applies to headless sessions.

Every agent run is your command plus what the runner needs (see it with `autopilot print-cmd T07`):

```
claude -p --worktree t07-live-slate-… --session-id <uuid> | --resume <uuid>
  --name "Called It T07 …" --model claude-opus-5-5 --effort max
  --permission-mode auto --permission-prompts none
  --tools "PowerShell,Bash,Read,Edit,Write,Grep,Glob"      (+ WebFetch,WebSearch for spike tasks)
  --strict-mcp-config --autocompact 700k
  --settings .autopilot\settings\T07.json --output-format stream-json --verbose     (prompt on stdin)
```

| Flag | Why |
|---|---|
| `--worktree` | Isolated checkout at `.claude\worktrees\<name>` on branch `worktree-<name>`, so a broken task never touches `main`, which is what Railway deploys. |
| `--permission-mode auto` + `--permission-prompts none` | The classifier approves routine actions. Anything that would still prompt is denied instead of hanging the run. Denials are counted in the log. |
| `--tools` | Your list. Tasks that read vendor docs also get `WebFetch` (T03) or `WebFetch,WebSearch` (T01, T08, T11, T20). |
| `--strict-mcp-config` | No MCP servers at all, which keeps the context smaller. |
| `--autocompact 700k` | Opus 5.5 has a 1M window and compacts near 400K by default. 700K gives one task plenty of room. Each task is a fresh session, so compaction should rarely fire. The same value goes in `CLAUDE_CODE_AUTO_COMPACT_WINDOW`, because that variable outranks the flag. |
| `--session-id` / `--resume` | The runner picks the session ID up front, so it can always resume the exact conversation. |
| `--settings` | `worktree.baseRef: "head"` makes each worktree branch from local `main` (also committed in `.claude\settings.json`), deny rules cover both Bash **and** PowerShell (`git push`, tags, rebase, `reset --hard`, editing `autopilot/`, `SPEC.md`, `.env`, and `scripts/check_invariants.py` after T00), and the env sets the effort, the usage-limit watchdog, the PowerShell tool and `AUTOPILOT_PYTHON`. Deny rules only cover the Edit/Write tools, so the runner also diffs each branch against `main` (see §5). |
| `--output-format stream-json --verbose` | The runner reads the session ID, tool calls, `rate_limit_event`, `api_retry` (usage-limit waits) and the result. |

## 5. What happens when…

| Event | What the runner does |
|---|---|
| **5-hour usage limit** | On Claude Code 2.1.348+, Claude waits inside the session and continues; the runner shows the pause and pauses its stall timer and time budget. On older versions Claude exits (the in-process wait is capped at 1 minute there, because those versions don't announce it). Either way, if Claude exits, the runner reads the reset time (`rate_limit_event` → "resets 3:45pm" text → else probes after 20/40/60 min), waits, and **resumes the same session** with "you were paused by a usage limit". This doesn't count as an attempt. Routine "allowed" rate-limit events and agent text that mentions 429 are never treated as limits. |
| **Weekly limit** (reset days away) | Urgent push. It waits. To continue sooner, buy extra usage (`claude`, then `/usage-credits`) and run `autopilot resume-now`. |
| **Opus-only limit** | It waits, unless you set `opus_limit_fallback_model` in `config.toml` (e.g. `claude-sonnet-5-5`). |
| Crash / exit without a result | Resumes the same session after a short backoff. After 4 attempts the task is marked FAILED. |
| No output for 20 min | Interrupts, then resumes with "no background servers, use commands that finish". |
| Task runs long | At 1.5× its estimate: notification. At 2.5×: interrupts and resumes with "finish now". At 4×: FAILED. |
| Session can't be found | Starts a fresh session in the same worktree that rebuilds context from git + PROGRESS.md. |
| Session starts outside its worktree | Stops it at once and starts a fresh session inside the worktree. |
| Agent says `RESULT: DONE` | The runner checks: no uncommitted work, commits exist, branch includes `main` (it merges `main` in if not), and the branch doesn't change protected files (`[protect]` in `config.toml`: `autopilot/`, `SPEC.md`, `CLAUDE.md`, `docs/REQUIREMENTS.md`, `.claude/`, your notes, and the frozen invariant checker; any hit goes back to the agent to undo). Then it runs the gates (pytest, ruff, invariants + task gates). Failures go back to the same session, up to 2 fix rounds. Then the merge: post-merge pytest **before** committing the merge, merge commit + BUILD_LOG row, tag, push, deploy check, post-deploy calls, worktree and branch removed. |
| Agent says `RESULT: BLOCKED …` | Urgent push with the reason. Dependents wait, other tasks continue. Fix it, then `autopilot retry T12`. |
| You edit `tasks.toml` / `config.toml` | Task edits apply at the next loop (config at the next start). Uncommitted edits under `autopilot\` are stashed around merges and restored. |
| You edit other tracked files in the main checkout | Merges pause until you commit or stash them (urgent push). |
| Ctrl+C, `stop`, closed window | The current run is interrupted. On exit the runner saves any uncommitted work in a `wip(T07): …` commit on the task's branch, removes the worktree folder and keeps the branch. Run `run` again: it re-creates the folder from the branch and resumes the same session. (`--keep-worktrees` leaves the folders instead.) |
| Crash, reboot, power loss | The folders are still there. On the next `run`: leftover `claude` processes are killed (only if they really are claude/node), interrupted tasks resume in place, finished worktrees are cleaned. |
| Feature freeze (Sat 8 PM) | No new tasks start (a task can set `hotfix = true`). It waits for the last deploy, cleans up and exits. |
| Deploy not live in 15 min | Urgent push. Check Railway's deploy logs. Later pushes continue. |

## 6. Commands

```
autopilot run [--once] [--only T07] [--keep-worktrees] [--clean-all-on-exit] [--after-freeze]
autopilot status | watch
autopilot done H07          # mark a human step done (most are auto-detected)
autopilot retry T12 [--note "key added"] [--fresh]
autopilot cut T20 | uncut T20
autopilot stop [--now]      # after the current task / interrupt now (resumable)
autopilot resume-now        # end a usage-limit wait early (after buying extra usage)
autopilot cleanup [--all]   # finished: removed; unfinished: saved on their branch, folder removed;
                            # --all also deletes unfinished branches that hold no work (runner must be stopped)
autopilot print-cmd T07 [--prompt] | print-cmd all
autopilot doctor [--probe] | selftest | notify-test | init
```
While the runner is running, `done`, `retry`, `cut` and `uncut` are queued and applied within seconds.

## 7. Worktrees and cleanup

- **After each merge** the runner unlocks the worktree (headless runs leave Claude Code's lock in place), removes it
  with `git worktree remove --force`, deletes `worktree-<name>`, and prunes.
- **On exit** (done, stop, Ctrl+C, freeze) it removes finished worktrees, and for unfinished ones it saves any
  uncommitted work in a `wip(...)` commit, removes the folder and **keeps the branch**. Nothing unmerged is ever
  deleted; the task resumes from that branch in the same session. `--clean-all-on-exit` / `cleanup --all` also delete
  unfinished branches that hold no work. Worktrees the autopilot didn't create (your own `claude --worktree` sessions)
  are never touched.
- Running one task by hand (your original one-liner) with the same cleanup trap, in PowerShell 7:
  ```powershell
  $name = "fix-login"; $wt = ".claude\worktrees\$name"; $br = "worktree-$name"
  try {
    claude -p "Fix the login bug, run tests, and commit your work" --worktree $name --model claude-opus-5-5 `
      --effort xhigh --permission-mode auto --permission-prompts none `
      --tools "PowerShell,Bash,Read,Edit,Write,Grep,Glob" --strict-mcp-config --autocompact 700k
  } finally {
    git worktree unlock $wt 2>$null
    $merged = git branch --merged main --format "%(refname:short)"
    if ($merged -contains $br -or -not (git log --oneline "main..$br" 2>$null)) {
      git worktree remove --force $wt; git branch -D $br
    } else { Write-Host "Kept $wt (unmerged commits). Merge it, then remove it." }
    git worktree prune
  }
  ```

## 8. Optional: restart after a reboot

```powershell
schtasks /Create /SC ONLOGON /TN "CalledItAutopilot" /TR "pwsh -NoExit -File C:\dev\called-it\autopilot\run.ps1"
schtasks /Delete /TN "CalledItAutopilot" /F     # when you're done
```

## 9. Before you walk away (first-run checks)

- `doctor --probe` passes (it sends one tiny real request with `--model claude-opus-5-5`, `--effort`,
  `--permission-prompts none` and the other routed flags).
- `selftest` passes on your laptop (it proves the Windows process handling, git, worktrees, parking and cleanup
  with a fake claude).
- The `run --once --only T00` smoke test merged, pushed and (once Railway is connected) deployed.
- If T00's run shows permission denials, `print-cmd T00 --prompt` and `.autopilot\logs\T00-r01.jsonl` show what was
  refused. Adjust the `allow` list in `config.toml` if a routine command keeps being denied.
- Try one stop and resume while you watch: `autopilot stop --now`, then `run` again. The task should come back in
  the same session.
