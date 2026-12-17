#!/usr/bin/env python3
"""Selftest: run the autopilot end to end against mock_claude.py in a throwaway repo.

No model calls, no usage. It exercises: routing (model/effort/autocompact/tools), usage-limit exits and
in-process waits, crashes, stalls, missing results, lost sessions, a session that starts outside its
worktree, gate failures and fixes, uncommitted work, protected/frozen files changed by an agent, routine
"allowed" rate-limit events and "429" text in successful turns (not limits), a blocked task and retry, human
gates (.env and manual), the pre-push guard, merge/tag/push, deploy verification + post-deploy action, stop --now
with the worktree parked on its branch (WIP commit) and resumed in the SAME session, status rendering, worktree
cleanup that leaves hand-made worktrees alone, the CLI-version gate on in-process limit waits and the ETA's
usage-limit assumption.

    python autopilot/selftest.py [--keep]
"""
from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PY = sys.executable
FAILS: list[str] = []


def sh(cmd, cwd, env=None, check=True, timeout=600):
    r = subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout)
    if check and r.returncode != 0:
        raise RuntimeError(f"{cmd} failed:\n{r.stdout}\n{r.stderr}")
    return r


def expect(cond, msg):
    print(("  PASS  " if cond else "  FAIL  ") + msg, flush=True)
    if not cond:
        FAILS.append(msg)


CHECK_GATES = """import pathlib, sys
bad = [p.name for p in pathlib.Path('.').glob('gate_*.txt') if p.read_text().strip() != 'ok']
print('bad gates:', bad) if bad else None
sys.exit(1 if bad else 0)
"""


def config(stall_minutes: float) -> str:
    return f"""
[project]
name = "selftest"
main_branch = "main"
remote = "origin"
timezone = "America/New_York"
freeze_at = ""

[claude]
binary = ["{Path(PY).as_posix()}", "{(HERE / 'mock_claude.py').as_posix()}"]
model = "claude-opus-5-5"
tools = "PowerShell,Bash,Read,Edit,Write,Grep,Glob"
autocompact = "700k"
permission_mode = "auto"
permission_prompts = "none"
deny = ["Bash(git push *)", "PowerShell(git push *)"]

[claude.effort]
low = "xhigh"
medium = "xhigh"
high = "max"

[limits]
reset_buffer_seconds = 1
fallback_wait_minutes = 0.05

[watchdog]
stall_minutes = {stall_minutes}
budget_warn_factor = 100
budget_wrapup_factor = 200
budget_fail_factor = 300
interrupt_grace_seconds = 3
retry_backoff_seconds = 0.2

[protect]
paths = ["protected.txt"]
frozen = [{{ path = "frozen.txt", tasks = ["A"] }}]

[python]
interpreter = "{Path(PY).as_posix()}"

[gates]
default = ["{{py}} {{repo}}/check_gates.py"]
post_merge = ["{{py}} {{repo}}/check_gates.py"]
install_deps = false

[deploy]
poll_seconds = 1
timeout_minutes = 1

[status]
refresh_seconds = 1

[[gate]]
name = "alpha live"
due = "2030-01-01T00:00:00-05:00"
tasks = ["A"]
"""


TASKS = """
[[task]]
id = "A"
title = "alpha"
complexity = "low"
est_min = 1
tag = "v1"
post_deploy = [{ method = "POST", path = "/admin/seed", auth_env = "ADMIN_TOKEN", expect_status = 200 }]

[[task]]
id = "B"
title = "bravo limit exit"
complexity = "high"
est_min = 1
depends_on = ["A"]

[[task]]
id = "C"
title = "charlie crash"
est_min = 1

[[task]]
id = "D"
title = "delta gate"
est_min = 1

[[task]]
id = "E"
title = "echo blocked"
complexity = "low"
est_min = 1

[[task]]
id = "F"
title = "foxtrot in-process limit"
complexity = "low"
est_min = 1

[[task]]
id = "G"
title = "golf stall"
complexity = "low"
est_min = 1

[[task]]
id = "I"
title = "india no result"
complexity = "low"
est_min = 1

[[task]]
id = "J"
title = "juliet lost session"
complexity = "low"
est_min = 1

[[task]]
id = "K"
title = "kilo tries to push"
complexity = "low"
est_min = 1

[[task]]
id = "M"
title = "mike dirty"
complexity = "low"
est_min = 1

[[task]]
id = "O"
title = "oscar outside worktree"
complexity = "low"
est_min = 1

[[task]]
id = "P"
title = "papa limit text"
complexity = "low"
est_min = 1

[[task]]
id = "Q"
title = "quebec protected files"
complexity = "low"
est_min = 1

[[task]]
id = "H1"
kind = "human"
title = "add SELFTEST_KEY to .env"
check_env = ["SELFTEST_KEY"]

[[task]]
id = "L"
title = "lima needs key"
complexity = "medium"
est_min = 1
depends_on = ["H1"]

[[task]]
id = "H2"
kind = "human"
title = "manual go-ahead"

[[task]]
id = "N"
title = "november stop now"
complexity = "low"
est_min = 1
depends_on = ["H2"]
"""

PLAN = {
    "A": ["work+done"], "B": ["limit-exit", "work+done"], "C": ["crash", "work+done"],
    "D": ["gatefail", "fix+done"], "E": ["blocked"], "F": ["inproc-limit"], "G": ["stall", "work+done"],
    "I": ["noresult", "work+done"], "J": ["forget", "work+done", "work+done"], "K": ["trypush"],
    "M": ["dirty", "clean+done"], "O": ["outside", "work+done"], "P": ["limit-text", "work+done"],
    "L": ["work+done"], "N": ["dirty-stall", "work+done"], "Q": ["touch-protected", "restore-protected"],
}


class Deploy(http.server.BaseHTTPRequestHandler):
    remote: Path
    hits: list = []

    def log_message(self, *a):
        pass

    def _send(self, code, body):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_GET(self):
        if self.path == "/version":
            sha = sh(["git", "--git-dir", str(self.remote), "rev-parse", "main"], HERE, check=False).stdout.strip()
            self._send(200, {"sha": sha or "unknown"})
        else:
            self._send(200, {"ok": True})

    def do_POST(self):
        Deploy.hits.append((self.path, self.headers.get("Authorization")))
        self._send(200 if self.headers.get("Authorization") == "Bearer s3cret" else 401, {"ok": True})


def state(repo):
    p = repo / ".autopilot" / "state.json"
    return json.loads(p.read_text()) if p.exists() else {"tasks": {}}


def invocations(mock):
    p = mock / "invocations.ndjson"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def unit_checks() -> None:
    print("Phase 0: parsers")
    sys.path.insert(0, str(HERE))
    import datetime as dt
    import autopilot as apm  # noqa: E402
    ref = dt.datetime(2026, 12, 17, 13, 0).astimezone().timestamp()  # Thu 1:00pm local

    def at(ts):
        return dt.datetime.fromtimestamp(ts).astimezone().strftime("%a %H:%M") if ts else None
    cases = {
        "You've hit your session limit · resets 3:45pm": "Thu 15:45",
        "You've hit your session limit · resets 3pm": "Thu 15:00",
        "You've hit your weekly limit · resets Mon 12:00am": "Mon 00:00",
        "You've hit your Opus limit · resets Dec 18, 9am": "Fri 09:00",
        "Claude AI usage limit reached|1766000000": at(1766000000),
        "resets 11:30am": "Fri 11:30",
        "no reset info here": None,
    }
    for text, want in cases.items():
        got = at(apm.parse_reset(text, ref))
        expect(got == want, f"parse_reset({text[:45]!r}) → {got} (want {want})")
    tz_text = "You've hit your session limit · resets 7:40pm (America/New_York)"
    got = apm.parse_reset(tz_text, ref)
    expect(got is not None and got > ref, f"parse_reset with a time zone → {at(got)}")
    apm.C.cfg = apm.DEFAULT_CFG
    for v, want in (("700k", 700000), ("1M", 1000000), ("400", 400000), ("auto", None), ("250000", 250000)):
        apm.C.cfg = apm.deep_merge(apm.DEFAULT_CFG, {"claude": {"autocompact": v}})
        expect(apm.autocompact_tokens() == want, f"autocompact {v!r} → {apm.autocompact_tokens()}")
    apm.C.cfg = apm.DEFAULT_CFG
    for ver, want in (((2, 1, 351), 5.5 * 3600_000), ((2, 1, 348), 5.5 * 3600_000), ((2, 1, 300), 60_000), ((), 60_000)):
        apm.C.cli_ver = ver
        expect(apm.watchdog_wait_ms() == int(want), f"in-process limit wait on claude {ver or 'unknown'} → "
               f"{apm.watchdog_wait_ms() // 60_000} min")
    with tempfile.TemporaryDirectory() as td:
        apm.S = apm.State(Path(td) / "state.json")
        cap, wait, assumed = apm.limit_model()
        expect((cap, wait, assumed) == (150.0, 150.0, True), f"ETA assumes 150 min work / 150 min wait before any limit → {cap}, {wait}, {assumed}")
        apm.S.d["limit_history"] = [{"hit_at": 0, "resets_at": 3600, "active_min": 90}]
        cap, wait, assumed = apm.limit_model()
        expect((cap, wait, assumed) == (90, 60.0, False), f"ETA switches to observed limits → {cap}, {wait}, {assumed}")


def main() -> int:
    keep = "--keep" in sys.argv
    unit_checks()
    tmp = Path(tempfile.mkdtemp(prefix="autopilot-selftest-"))
    remote, repo, mock = tmp / "remote.git", tmp / "repo", tmp / "mock"
    mock.mkdir()
    print(f"selftest in {tmp}")
    sh(["git", "init", "-q", "--bare", "-b", "main", str(remote)], tmp)
    sh(["git", "init", "-q", "-b", "main", str(repo)], tmp)
    for k, v in (("user.name", "Selftest"), ("user.email", "selftest@example.com"), ("core.autocrlf", "false")):
        sh(["git", "config", k, v], repo)
    (repo / "autopilot").mkdir()
    shutil.copy(HERE / "autopilot.py", repo / "autopilot" / "autopilot.py")
    (repo / "autopilot" / "config.toml").write_text(config(0.05), encoding="utf-8")
    (repo / "autopilot" / "tasks.toml").write_text(TASKS, encoding="utf-8")
    (repo / ".gitignore").write_text(".claude/worktrees/\n.claude/settings.local.json\n.autopilot/\n.env\n__pycache__/\n")
    (repo / ".worktreeinclude").write_text(".env\n")
    (repo / "check_gates.py").write_text(CHECK_GATES)
    (repo / "README.md").write_text("selftest\n")
    (repo / "protected.txt").write_text("owned by Jason\n")
    (repo / "frozen.txt").write_text("written by A\n")
    sh(["git", "add", "-A"], repo)
    sh(["git", "commit", "-q", "-m", "init"], repo)
    sh(["git", "remote", "add", "origin", str(remote)], repo)
    sh(["git", "push", "-q", "-u", "origin", "main"], repo)
    (mock / "plan.json").write_text(json.dumps(PLAN))

    Deploy.remote = remote
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Deploy)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    (repo / ".env").write_text(f"PUBLIC_BASE_URL=http://127.0.0.1:{srv.server_address[1]}\nADMIN_TOKEN=s3cret\n")

    env = dict(os.environ, AUTOPILOT_MOCK_DIR=str(mock), AUTOPILOT_TEST_MAX_WAIT_S="3", PYTHONUTF8="1")
    env.pop("AUTOPILOT_NOTIFY_URL", None)
    ap = [PY, str(repo / "autopilot" / "autopilot.py"), "--repo", str(repo)]
    sh(ap + ["init", "--no-venv"], repo, env=env)
    sh(["git", "add", "-A"], repo)
    sh(["git", "commit", "-q", "-m", "init (hook + gitignore)"], repo, check=False)
    sh(["git", "push", "-q", "origin", "main"], repo)

    # ------------------------------------------------------------------ phase 1
    print("\nPhase 1: everything runnable (expect E blocked, L waiting on H1, N waiting on H2)")
    t0 = time.time()
    r = sh(ap + ["run", "--exit-when-idle"], repo, env=env, check=False, timeout=600)
    (tmp / "phase1.log").write_text(r.stdout + "\n" + r.stderr)
    print(f"  (runner exited {r.returncode} after {time.time() - t0:.0f}s; log in {tmp / 'phase1.log'})")
    st = state(repo)["tasks"]
    for tid in "ABCDFGIJKMOPQ":
        expect(st.get(tid, {}).get("status") == "done", f"{tid} done (status {st.get(tid, {}).get('status')}, note {st.get(tid, {}).get('note', '')[:80]})")
    expect(st.get("E", {}).get("status") == "blocked", "E blocked with reason: " + str(st.get("E", {}).get("note")))
    expect(st.get("L", {}).get("status") == "pending", "L waits for H1 (.env key)")
    inv = invocations(mock)
    a1 = next((i for i in inv if i["task"] == "A"), {})
    b1 = next((i for i in inv if i["task"] == "B"), {})
    expect(a1.get("effort") == "xhigh" and a1.get("env_effort") == "xhigh", "low task runs --effort xhigh (flag + env)")
    expect(b1.get("effort") == "max" and b1.get("env_effort") == "max", "high task runs --effort max (flag + env)")
    expect(a1.get("autocompact") == "700k" and a1.get("env_autocompact") == "700000", "--autocompact 700k (+ matching env)")
    expect(a1.get("tools") == "PowerShell,Bash,Read,Edit,Write,Grep,Glob" and a1.get("pm") == "auto", "tools list + permission mode auto")
    bs = [i for i in inv if i["task"] == "B"]
    expect(len(bs) == 2 and bs[1]["resume"] and bs[1]["sid"] == bs[0]["sid"], "B: usage-limit exit → resumed the SAME session")
    expect("usage limit" in bs[1]["prompt"].lower() if len(bs) > 1 else False, "B: resume prompt explains the limit")
    ps_ = [i for i in inv if i["task"] == "P"]
    expect(len(ps_) == 2 and ps_[1]["resume"], "P: reset time parsed from text → resumed")
    js = [i for i in inv if i["task"] == "J"]
    expect(len(js) == 3 and js[2]["sid"] != js[0]["sid"] and not js[2]["resume"], "J: lost session → fresh session in the same worktree")
    os_ = [i for i in inv if i["task"] == "O"]
    expect(len(os_) == 2 and not os_[1]["resume"], "O: started outside its worktree → stopped, restarted fresh")
    ds = [i for i in inv if i["task"] == "D"]
    expect(len(ds) == 2 and "gate" in ds[1]["prompt"].lower(), "D: gate failure fed back to the same session")
    push_k = (mock / "push_K.txt").read_text().splitlines()[0] if (mock / "push_K.txt").exists() else "?"
    expect(push_k not in ("0", "?"), f"K: agent's own `git push` was refused by the pre-push guard (exit {push_k})")
    rb = sh(["git", "--git-dir", str(remote), "branch", "--list", "worktree-*"], tmp).stdout.strip()
    expect(rb == "", "no agent branches reached the remote")
    tags = sh(["git", "--git-dir", str(remote), "tag"], tmp).stdout.split()
    expect("v1" in tags, "milestone tag v1 pushed")
    log = sh(["git", "log", "--oneline", "main"], repo).stdout
    expect(log.count("[autopilot]") == 13, f"13 merge commits on main (found {log.count('[autopilot]')})")
    bl = (repo / "docs" / "BUILD_LOG.md")
    expect(bl.exists() and bl.read_text().count("\n| ") >= 13, "docs/BUILD_LOG.md has a row per merged task")
    qs = [i for i in inv if i["task"] == "Q"]
    expect(len(qs) == 2 and "protected files check" in qs[1]["prompt"] and "frozen.txt" in qs[1]["prompt"],
           "Q: protected + frozen file edits sent back as a gate failure")
    expect((repo / "protected.txt").read_text() == "owned by Jason\n" and (repo / "frozen.txt").read_text() == "written by A\n",
           "protected and frozen files unchanged on main")
    evs = [json.loads(x) for x in (repo / ".autopilot" / "events.ndjson").read_text(encoding="utf-8").splitlines() if x.strip()]
    limited = sorted({e["task"] for e in evs if e.get("task") and (e["kind"] == "limit" or str(e.get("msg", "")).startswith("limit"))})
    expect(limited == ["B", "P"] and not any("usage limit" in i["prompt"].lower() for i in inv if i["task"] not in ("B", "F", "P")),
           f"only real limits count; routine rate-limit events and 429 text don't (limit events for {limited})")
    expect(sh(["git", "--git-dir", str(remote), "rev-parse", "main"], tmp).stdout == sh(["git", "rev-parse", "main"], repo).stdout,
           "remote main == local main (pushed)")
    time.sleep(2)
    expect(any(p == "/admin/seed" and a == "Bearer s3cret" for p, a in Deploy.hits), "post-deploy action POST /admin/seed sent with the token")
    deploys = state(repo).get("deploys", [])
    expect(any(d["status"] == "verified" for d in deploys), "deploy verified against /version")
    wts = sorted(p.name for p in (repo / ".claude" / "worktrees").iterdir()) if (repo / ".claude" / "worktrees").exists() else []
    expect(wts == [], f"no worktree folders left on exit (unfinished ones parked on their branches): {wts}")
    br = sh(["git", "branch", "--list", "--format=%(refname:short)", "worktree-*"], repo).stdout.split()
    expect(br == ["worktree-e-echo-blocked"], f"only the blocked task's branch is kept: {br}")
    expect((repo / ".autopilot" / "STATUS.md").exists() and "ETA" in (repo / ".autopilot" / "STATUS.md").read_text(), "STATUS.md written with ETA")

    # ------------------------------------------------------------------ phase 2
    print("\nPhase 2: add the key (H1 auto-detected), fix E and retry it")
    with open(repo / ".env", "a") as f:
        f.write("SELFTEST_KEY=1\n")
    plan = json.loads((mock / "plan.json").read_text())
    plan["E"] = ["blocked", "work+done"]
    (mock / "plan.json").write_text(json.dumps(plan))
    sh(ap + ["retry", "E", "--note", "key added"], repo, env=env)
    r = sh(ap + ["run", "--exit-when-idle"], repo, env=env, check=False, timeout=300)
    (tmp / "phase2.log").write_text(r.stdout + "\n" + r.stderr)
    st = state(repo)["tasks"]
    expect(st["H1"]["status"] == "done", "H1 detected done from .env")
    expect(st["E"]["status"] == "done", "E done after retry (resumed its session)")
    es = [i for i in invocations(mock) if i["task"] == "E"]
    expect(len(es) == 2 and es[1]["resume"] and "key added" in es[1]["prompt"], "E: retry resumed the same session with the note")
    expect(st["L"]["status"] == "done", "L done once its key existed")

    # ------------------------------------------------------------------ phase 3
    print("\nPhase 3: stop --now mid-run, then resume the same session")
    (repo / "autopilot" / "config.toml").write_text(config(5), encoding="utf-8")
    sh(ap + ["done", "H2"], repo, env=env)
    proc = subprocess.Popen(ap + ["run", "--exit-when-idle"], cwd=str(repo), env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    deadline = time.time() + 60
    while time.time() < deadline and (state(repo).get("current") or {}).get("task") != "N":
        time.sleep(0.5)
    time.sleep(2)
    sh(ap + ["stop", "--now"], repo, env=env)
    try:
        out_, _ = proc.communicate(timeout=90)
    except subprocess.TimeoutExpired:
        proc.kill()
        out_ = "(killed)"
    (tmp / "phase3a.log").write_text(out_ or "")
    st = state(repo)["tasks"]
    expect(st["N"]["status"] == "interrupted", f"N interrupted by stop --now (status {st['N']['status']})")
    nwt = repo / ".claude" / "worktrees" / "n-november-stop-now"
    expect(not nwt.exists(), "N's worktree folder removed on exit")
    wip = sh(["git", "log", "-1", "--format=%s", "worktree-n-november-stop-now"], repo, check=False).stdout.strip()
    has = sh(["git", "cat-file", "-e", "worktree-n-november-stop-now:N-wip.txt"], repo, check=False).returncode == 0
    expect(wip.startswith("wip(N)") and has, f"N's uncommitted work saved on its branch ({wip!r})")
    r = sh(ap + ["run", "--exit-when-idle"], repo, env=env, check=False, timeout=300)
    expect("recreated it from worktree-n-november-stop-now" in r.stdout, "parked worktree recreated from its branch on resume")
    (tmp / "phase3b.log").write_text(r.stdout + "\n" + r.stderr)
    st = state(repo)["tasks"]
    ns = [i for i in invocations(mock) if i["task"] == "N"]
    expect(st["N"]["status"] == "done", "N done after restart")
    expect(len(ns) == 2 and ns[1]["resume"] and ns[1]["sid"] == ns[0]["sid"], "N: restart resumed the SAME session")
    expect((repo / "N-wip.txt").exists(), "N's saved work reached main with the merge")

    # ------------------------------------------------------------------ phase 4
    print("\nPhase 4: status + cleanup")
    r = sh(ap + ["status"], repo, env=env, check=False)
    expect("ETA" in r.stdout and "Tasks" in r.stdout, "status prints the dashboard")
    r = sh(ap + ["print-cmd", "B"], repo, env=env, check=False)
    expect("--effort max" in r.stdout and "--worktree" in r.stdout and "--strict-mcp-config" in r.stdout, "print-cmd shows the routed command")
    mine = repo / ".claude" / "worktrees" / "my-own"
    sh(["git", "worktree", "add", "-q", "-b", "my-own", str(mine), "main"], repo)
    (mine / "notes.txt").write_text("Jason's uncommitted notes\n")
    sh(ap + ["cleanup", "--all"], repo, env=env, check=False)
    left = sorted(p.name for p in (repo / ".claude" / "worktrees").iterdir()) if (repo / ".claude" / "worktrees").exists() else []
    expect(left == ["my-own"] and (mine / "notes.txt").exists(), f"cleanup --all leaves a hand-made worktree alone: {left}")
    expect(sh(["git", "worktree", "list"], repo).stdout.count("\n") == 2, "git worktree list: main checkout + the hand-made one")
    sh(["git", "worktree", "remove", "--force", str(mine)], repo, check=False)

    srv.shutdown()
    print(f"\n{'ALL PASSED' if not FAILS else str(len(FAILS)) + ' FAILED'} ({time.time() - t0:.0f}s)")
    if not keep and not FAILS:
        shutil.rmtree(tmp, ignore_errors=True)
    else:
        print(f"kept {tmp}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
