#!/usr/bin/env python3
"""A fake `claude` CLI for the autopilot selftest. It never calls a model.

It mimics what the runner relies on: `--worktree <name>` creates .claude/worktrees/<name> on branch
worktree-<name> from HEAD (worktree.baseRef "head") and locks it, sessions persist by id, `--resume` of an
unknown id fails like the real CLI, and stream-json events (init, tool_use, rate_limit_event, api_retry,
result) are printed. Behaviour per task and invocation comes from $AUTOPILOT_MOCK_DIR/plan.json.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

args = sys.argv[1:]


def opt(name, default=None):
    return args[args.index(name) + 1] if name in args else default


def out(obj):
    print(json.dumps(obj), flush=True)


def git(*a, cwd):
    return subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True)


if "--version" in args:
    print("2.1.350 (Claude Code) [mock]")
    sys.exit(0)
if "--help" in args:
    print("--worktree --permission-mode --permission-prompts --autocompact --effort --strict-mcp-config --tools "
          "--session-id --settings")
    sys.exit(0)

mock = Path(os.environ["AUTOPILOT_MOCK_DIR"])
task = os.environ.get("AUTOPILOT_TASK", "?")
prompt = sys.stdin.read()
repo = Path.cwd()
name = opt("--worktree")
fresh_sid, resume_sid = opt("--session-id"), opt("--resume")
sid = fresh_sid or resume_sid
sessions = mock / "sessions"
sessions.mkdir(parents=True, exist_ok=True)

counts_f = mock / "counts.json"
counts = json.loads(counts_f.read_text()) if counts_f.exists() else {}
n = counts[task] = counts.get(task, 0) + 1
counts_f.write_text(json.dumps(counts))
with open(mock / "invocations.ndjson", "a") as f:
    f.write(json.dumps({"task": task, "n": n, "sid": sid, "resume": bool(resume_sid), "worktree": name,
                        "model": opt("--model"), "effort": opt("--effort"), "env_effort": os.environ.get("CLAUDE_CODE_EFFORT_LEVEL"),
                        "autocompact": opt("--autocompact"), "env_autocompact": os.environ.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW"),
                        "tools": opt("--tools"), "pm": opt("--permission-mode"), "prompt": prompt[:400]}) + "\n")

if resume_sid and not (sessions / f"{resume_sid}.json").exists():
    out({"type": "result", "subtype": "error_during_execution", "is_error": True,
         "result": f"No conversation found with session ID: {resume_sid}", "session_id": resume_sid})
    sys.exit(1)

wt = repo / ".claude" / "worktrees" / name
if not wt.exists():
    r = git("worktree", "add", "-B", f"worktree-{name}", str(wt), "HEAD", cwd=repo)
    if r.returncode:
        print("mock: worktree add failed: " + r.stderr, file=sys.stderr)
        sys.exit(3)
    git("worktree", "lock", "--reason", "claude (mock)", str(wt), cwd=repo)
    inc = repo / ".worktreeinclude"
    if inc.exists():
        for pat in inc.read_text().split():
            for src in repo.glob(pat):
                if src.is_file():
                    dst = wt / src.relative_to(repo)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(src.read_bytes())
(sessions / f"{sid}.json").write_text(json.dumps({"task": task, "wt": str(wt)}))

plan = json.loads((mock / "plan.json").read_text())
seq = plan.get(task) or ["work+done"]
behaviour = seq[min(n, len(seq)) - 1]

out({"type": "system", "subtype": "init", "session_id": sid, "cwd": str(wt if "outside" not in behaviour else repo),
     "model": opt("--model"), "tools": (opt("--tools") or "").split(",")})


def tool(cmd):
    out({"type": "assistant", "session_id": sid, "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": cmd}}]}})


def commit(fname, content, msg):
    (wt / fname).write_text(content + "\n")
    git("add", "-A", cwd=wt)
    git("commit", "-q", "-m", msg, cwd=wt)


def result(text, is_error=False, code=0, subtype="success"):
    # Real Claude Code emits routine rate-limit status events (status "allowed") on ordinary turns; a runner
    # must not mistake them, or a summary that mentions "429" / "rate limit", for a usage limit.
    if not is_error:
        out({"type": "rate_limit_event", "session_id": sid,
             "rate_limit_info": {"status": "allowed", "resetsAt": int(time.time()) + 9000, "rateLimitType": "five_hour"}})
        text = "Handled HTTP 429 Retry-After and the 30 msg/60s rate limit (duration_ms 1429113).\n" + text
    out({"type": "result", "subtype": subtype, "is_error": is_error, "result": text, "session_id": sid,
         "total_cost_usd": 0.5 * n, "num_turns": 7})
    sys.exit(code)


def work(gate="ok"):
    tool("python -m pytest -q")
    commit(f"{task}.txt", f"{task} run {n}", f"feat({task}): part 1 (run {n})")
    commit(f"gate_{task}.txt", gate, f"test({task}): gate {gate}")


b = behaviour
if b == "work+done":
    work()
    result("Did the work.\nRESULT: DONE")
if b == "gatefail":
    work(gate="bad")
    result("Done.\nRESULT: DONE")
if b == "fix+done":
    assert "gates" in prompt.lower() or "gate" in prompt.lower(), "expected a gate-failure prompt"
    commit(f"gate_{task}.txt", "ok", f"fix({task}): gate ok")
    result("Fixed.\n**RESULT: DONE**")
if b == "limit-exit":
    tool("echo working")
    commit(f"{task}-partial.txt", "partial", f"wip({task}): partial")
    out({"type": "rate_limit_event", "session_id": sid,
         "rate_limit_info": {"status": "rejected", "resetsAt": int(time.time()) + 2, "rateLimitType": "five_hour"}})
    result("You've hit your session limit · resets 3:45pm", is_error=True, code=1, subtype="error_during_execution")
if b == "limit-text":
    t = time.localtime(time.time() + 120)
    hh = t.tm_hour % 12 or 12
    result(f"You've hit your session limit · resets {hh}:{t.tm_min:02d}{'pm' if t.tm_hour >= 12 else 'am'}",
           is_error=True, code=1, subtype="error_during_execution")
if b == "inproc-limit":
    tool("echo before limit")
    out({"type": "system", "subtype": "api_retry", "attempt": 1, "max_retries": 300, "retry_delay_ms": 2000,
         "error_status": 429, "error": "rate_limit", "session_id": sid,
         "usage_limit": {"resets_at": int(time.time()) + 3, "rate_limit_type": "five_hour"}})
    time.sleep(4)
    work()
    result("Done after waiting.\nRESULT: DONE")
if b == "crash":
    tool("echo about to crash")
    sys.exit(1)
if b == "dirty-stall":
    (wt / f"{task}-wip.txt").write_text("uncommitted work in progress\n")
    tool("sleep 600")
    time.sleep(600)
    sys.exit(0)
if b == "touch-protected":
    work()
    (wt / "protected.txt").write_text("changed by the agent\n")
    (wt / "frozen.txt").write_text("loosened by the agent\n")
    git("add", "-A", cwd=wt)
    git("commit", "-q", "-m", f"chore({task}): edit protected files", cwd=wt)
    result("Done.\nRESULT: DONE")
if b == "restore-protected":
    assert "protected files check" in prompt, "expected the protected-files prompt"
    git("restore", "--source=main", "--", "protected.txt", "frozen.txt", cwd=wt)
    git("commit", "-q", "-am", f"fix({task}): restore protected files", cwd=wt)
    result("Restored.\nRESULT: DONE")
if b in ("stall", "stall-long"):
    tool("sleep 600")
    time.sleep(600)
    sys.exit(0)
if b == "blocked":
    result("I need a key.\nRESULT: BLOCKED LINQ_API_KEY missing: add it to .env")
if b == "noresult":
    tool("echo hi")
    result("I did some things but forgot the line.")
if b == "dirty":
    work()
    (wt / "stray.txt").write_text("uncommitted\n")
    result("All good.\nRESULT: DONE")
if b == "clean+done":
    (wt / "stray.txt").unlink(missing_ok=True)
    result("Cleaned up.\nRESULT: DONE")
if b == "forget":
    commit(f"{task}-wip.txt", "wip", f"wip({task}): before forgetting")
    (sessions / f"{sid}.json").unlink()
    sys.exit(1)
if b == "trypush":
    r = git("push", "origin", "HEAD", cwd=wt)
    (mock / f"push_{task}.txt").write_text(str(r.returncode) + "\n" + r.stderr)
    work()
    result("Tried a push (should be refused).\nRESULT: DONE")
if b == "outside":
    out({"type": "assistant", "session_id": sid, "message": {"content": [
        {"type": "tool_use", "name": "Edit", "input": {"file_path": str(repo / "README.md"), "old_string": "a", "new_string": "b"}}]}})
    time.sleep(30)
    sys.exit(0)
print(f"mock: unknown behaviour {b}", file=sys.stderr)
sys.exit(2)
