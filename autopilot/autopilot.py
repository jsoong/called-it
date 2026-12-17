#!/usr/bin/env python3
"""Called It autopilot: drive Claude Code headless (claude -p), task by task, until the build is done.

What it does for every task in autopilot/tasks.toml:
  * launches `claude -p --worktree <name>` with your flags plus the model/effort for the task's complexity,
  * streams the JSON events, shows progress, and handles usage limits (waits for the reset, then resumes
    the same session), crashes, stalls, overruns and missing sessions,
  * runs the acceptance gates itself, merges the branch into main, tags milestones, pushes (the host
    auto-deploys), verifies the deploy, runs post-deploy actions, and removes the worktree and branch,
  * writes .autopilot/STATUS.md (progress, ETA, gates, what it needs from you) and pushes phone notifications.

Stdlib only, Python 3.11+. Windows first (PowerShell), also runs on macOS/Linux. See autopilot/RUNBOOK.md.
"""
from __future__ import annotations

import argparse
import collections
import ctypes
import datetime as dt
import fnmatch
import glob
import hashlib
import json
import os
import platform
import queue
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    sys.exit("autopilot needs Python 3.11 or newer (it uses tomllib).")

VERSION = "1.1.0"
IS_WIN = os.name == "nt"
CLAUDE_MIN = (2, 1, 259)       # --permission-prompts
CLAUDE_RECOMMENDED = (2, 1, 348)  # usage_limit field on api_retry events
TEST_MAX_WAIT = float(os.environ.get("AUTOPILOT_TEST_MAX_WAIT_S", "0") or 0)  # selftest only

# ----------------------------------------------------------------------------- defaults
DEFAULT_CFG: dict = {
    "project": {"name": "project", "main_branch": "main", "remote": "origin", "timezone": "America/New_York",
                "freeze_at": "", "repo_url": ""},
    "claude": {
        "binary": "claude", "model": "claude-opus-5-5",
        "tools": "PowerShell,Bash,Read,Edit,Write,Grep,Glob",
        "autocompact": "700k", "permission_mode": "auto", "permission_prompts": "none",
        "strict_mcp_config": True, "extra_args": [],
        "effort": {"low": "xhigh", "medium": "xhigh", "high": "max"},
        "opus_limit_fallback_model": "",
        "deny": [], "allow": [],
    },
    "limits": {"watchdog": True, "watchdog_max_wait_hours": 5.5, "watchdog_recheck_minutes": 5,
               "watchdog_short_wait_minutes": 1,
               "fallback_wait_minutes": 20, "max_fallback_wait_minutes": 60, "reset_buffer_seconds": 90,
               "renotify_hours": 6},
    "watchdog": {"stall_minutes": 20, "budget_warn_factor": 1.5, "budget_wrapup_factor": 2.5,
                 "budget_fail_factor": 4.0, "max_attempts": 4, "max_gate_fix_rounds": 2,
                 "max_no_progress_runs": 2, "interrupt_grace_seconds": 20, "retry_backoff_seconds": 5},
    "python": {"venv": ".venv", "interpreter": ""},
    "gates": {"default": [], "post_merge": [], "timeout_minutes": 15, "install_deps": True},
    "git": {"merge": "no-ff", "push": True, "build_log": "docs/BUILD_LOG.md",
            "sync_patterns": [".env"], "stash_paths": ["autopilot/"]},
    "deploy": {"base_url_env": "PUBLIC_BASE_URL", "version_path": "/version", "health_path": "/healthz",
               "timeout_minutes": 15, "poll_seconds": 30},
    "notify": {"url_env": "AUTOPILOT_NOTIFY_URL", "quiet": True},
    "status": {"refresh_seconds": 20, "default_calibration": 1.25,
               "assumed_window_work_min": 150, "assumed_limit_wait_min": 150},
    "protect": {"paths": [], "frozen": []},
    "gate": [],
}

TASK_DEFAULTS = {
    "kind": "agent", "title": "", "milestone": "", "complexity": "medium", "est_min": 30,
    "depends_on": [], "wait_for": [], "wait_until": "", "requires_env": [], "gates": [],
    "deploy": True, "tag": "", "post_deploy": [], "not_before": "", "latest_start": "", "due": "",
    "cut_rank": 0, "tools_extra": "", "run_if_slack_min": 0, "prompt_extra": "", "hotfix": False,
    # human tasks
    "check_env": [], "check_file": "", "check_min_entries": 0, "check_min_bytes": 0, "check_url": "",
    "instructions": "",
}

TERMINAL = {"done", "cut", "failed"}


# ----------------------------------------------------------------------------- small utils
def deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def now() -> float:
    return time.time()


UTC = dt.timezone.utc


def _tz(name: str):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        return dt.timezone(dt.timedelta(hours=-5), "ET")  # December: New York is UTC-5


def parse_when(s) -> float | None:
    if not s:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    if isinstance(s, dt.datetime):
        d = s if s.tzinfo else s.replace(tzinfo=_tz(C.cfg["project"]["timezone"]))
        return d.timestamp()
    try:
        d = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=_tz(C.cfg["project"]["timezone"]))
    return d.timestamp()


def fmt_t(ts: float | None, with_day=True) -> str:
    if not ts:
        return "—"
    d = dt.datetime.fromtimestamp(ts, _tz(C.cfg["project"]["timezone"]))
    return d.strftime("%a %H:%M ET" if with_day else "%H:%M")


def fmt_dur(sec: float | None) -> str:
    if sec is None:
        return "—"
    sec = max(0, int(sec))
    h, m = divmod(sec // 60, 60)
    return f"{h}h{m:02d}m" if h else f"{m}m"


def iso(ts: float | None = None) -> str:
    return dt.datetime.fromtimestamp(ts if ts is not None else now(), UTC).isoformat(timespec="seconds")


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    for i in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:  # Windows: a reader has the file open
            time.sleep(0.2 * (i + 1))
    path.write_text(text, encoding="utf-8")
    tmp.unlink(missing_ok=True)


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:32] or "task"


def tail(text: str, n=60) -> str:
    lines = (text or "").splitlines()
    return "\n".join(lines[-n:])


def ver_tuple(s: str) -> tuple:
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", s or "")
    return tuple(int(x) for x in m.groups()) if m else (0, 0, 0)


# ----------------------------------------------------------------------------- context
class Ctx:
    repo: Path
    ap: Path
    sd: Path
    cfg: dict
    tasks: list
    by_id: dict
    cfg_path: Path
    tasks_path: Path
    envfile: dict

    def __init__(self):
        self.envfile = {}
        self.cfg = DEFAULT_CFG
        self.cli_ver = None  # cached `claude --version` tuple; () when unknown


C = Ctx()
STOP = threading.Event()        # graceful: finish the current step, then exit
STOP_NOW = threading.Event()    # interrupt the running claude now
SHUTDOWN = threading.Event()    # background threads exit


def setup_paths(repo: str | None, config: str | None, tasks: str | None) -> None:
    here = Path(__file__).resolve().parent
    C.repo = Path(repo).resolve() if repo else here.parent
    C.ap = C.repo / "autopilot"
    C.sd = C.repo / ".autopilot"
    C.cfg_path = Path(config).resolve() if config else C.ap / "config.toml"
    C.tasks_path = Path(tasks).resolve() if tasks else C.ap / "tasks.toml"
    C.sd.mkdir(parents=True, exist_ok=True)
    (C.sd / "logs").mkdir(exist_ok=True)
    (C.sd / "settings").mkdir(exist_ok=True)
    (C.sd / "prompts").mkdir(exist_ok=True)


def load_config() -> None:
    raw = tomllib.loads(C.cfg_path.read_text(encoding="utf-8")) if C.cfg_path.exists() else {}
    C.cfg = deep_merge(DEFAULT_CFG, raw)


def load_tasks(strict=True) -> list[str]:
    raw = tomllib.loads(C.tasks_path.read_text(encoding="utf-8"))
    tasks = []
    for i, t in enumerate(raw.get("task", [])):
        t = deep_merge(TASK_DEFAULTS, t)
        t["_index"] = i
        t["id"] = str(t.get("id", "")).strip()
        tasks.append(t)
    problems = validate_tasks(tasks)
    if problems and strict:
        raise SystemExit("tasks.toml problems:\n  " + "\n  ".join(problems))
    C.tasks = tasks
    C.by_id = {t["id"]: t for t in tasks}
    return problems


def validate_tasks(tasks: list) -> list[str]:
    p, ids = [], set()
    for t in tasks:
        if not t["id"]:
            p.append(f"task #{t['_index']} has no id")
        if t["id"] in ids:
            p.append(f"duplicate id {t['id']}")
        ids.add(t["id"])
        if t["kind"] not in ("agent", "human"):
            p.append(f"{t['id']}: kind must be agent or human")
        if t["kind"] == "agent" and t["complexity"] not in ("low", "medium", "high"):
            p.append(f"{t['id']}: complexity must be low|medium|high")
    for t in tasks:
        for d in t["depends_on"] + t["wait_for"]:
            if d not in ids:
                p.append(f"{t['id']}: unknown dependency {d}")
    graph = {t["id"]: list(t["depends_on"]) for t in tasks}
    seen, stack = set(), set()

    def visit(n):
        if n in stack:
            p.append(f"dependency cycle through {n}")
            return
        if n in seen:
            return
        stack.add(n)
        for m in graph.get(n, []):
            visit(m)
        stack.discard(n)
        seen.add(n)

    for n in graph:
        visit(n)
    return p


def load_envfile() -> dict:
    env = {}
    f = C.repo / ".env"
    if f.exists():
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip().removeprefix("export ").strip()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                v = v[1:-1]
            elif " #" in v:
                v = v.split(" #", 1)[0].strip()
            env[k] = v
    C.envfile = env
    return env


def env_get(key: str) -> str:
    return (C.envfile.get(key) or os.environ.get(key) or "").strip()


# ----------------------------------------------------------------------------- state
class State:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.RLock()
        self.d = {"version": 1, "created_at": iso(), "tasks": {}, "limit": {}, "limit_history": [],
                  "usage": {}, "totals": {"active_sec": 0.0, "limit_wait_sec": 0.0, "cost_usd": 0.0},
                  "events": [], "deploys": [], "notified": {}, "current": None, "deps_hash": {},
                  "window_active_sec": 0.0}
        if path.exists():
            try:
                self.d = deep_merge(self.d, json.loads(path.read_text(encoding="utf-8")))
            except Exception as e:
                bak = path.with_suffix(".corrupt.json")
                shutil.copy(path, bak)
                print(f"state.json unreadable ({e}); saved a copy as {bak.name} and started fresh")

    def save(self) -> None:
        with self.lock:
            for i in range(5):
                try:
                    text = json.dumps(self.d, indent=1, default=str)
                    break
                except RuntimeError:  # another thread changed a dict mid-dump; try again
                    time.sleep(0.05 * (i + 1))
            else:
                return
            atomic_write(self.path, text)

    def t(self, tid: str) -> dict:
        with self.lock:
            if tid not in self.d["tasks"]:
                kind = C.by_id.get(tid, {}).get("kind", "agent")
                base = {"status": "open"} if kind == "human" else {
                    "status": "pending", "attempts": 0, "fix_rounds": 0, "runs": [], "session_id": None,
                    "generation": 1, "active_sec": 0.0, "limit_wait_sec": 0.0, "note": "",
                    "resume_reason": None, "no_progress": 0, "fresh_used": False, "wrapup_sent": False,
                    "warned_budget": False}
                self.d["tasks"][tid] = base
            return self.d["tasks"][tid]


S: State  # set in main()


def log_event(kind: str, msg: str, task: str | None = None, **extra) -> None:
    rec = {"t": iso(), "kind": kind, "task": task, "msg": msg, **extra}
    line = f"[{fmt_t(now())}] {kind.upper():<8} {(task or ''):<4} {msg}"
    print(line, flush=True)
    try:
        with open(C.sd / "events.ndjson", "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, default=str) + "\n")
        with open(C.sd / "runner.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    with S.lock:
        S.d["events"] = (S.d["events"] + [rec])[-80:]


# ----------------------------------------------------------------------------- notifications
def notify(title: str, body: str, level: str = "info", key: str | None = None, every_s: float = 0) -> None:
    """level: info (quiet), high, urgent. key+every_s throttle repeats."""
    if key:
        with S.lock:
            last = S.d["notified"].get(key, 0)
            if every_s and now() - last < every_s:
                return
            if not every_s and last:
                return
            S.d["notified"][key] = now()
    url = env_get(C.cfg["notify"]["url_env"])
    log_event("notify", f"{title}: {body}".replace("\n", " | ")[:300])
    if not url or (level == "info" and not C.cfg["notify"].get("send_info", True)):
        return
    proj = C.cfg["project"]["name"]
    try:
        if "discord.com/api/webhooks" in url or "discordapp.com/api/webhooks" in url:
            data = json.dumps({"content": f"**{proj}: {title}**\n{body}"[:1900]}).encode()
            req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        elif "hooks.slack.com" in url:
            data = json.dumps({"text": f"*{proj}: {title}*\n{body}"[:3000]}).encode()
            req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        else:  # ntfy-style: plain text body, metadata in ASCII headers
            prio = {"info": "2", "high": "4", "urgent": "5"}.get(level, "3")
            hdr_title = f"{proj}: {title}".encode("ascii", "replace").decode()[:200]
            req = urllib.request.Request(url, data=body.encode("utf-8"),
                                         headers={"Title": hdr_title, "Priority": prio,
                                                  "Tags": {"urgent": "rotating_light", "high": "warning"}.get(level, "robot")})
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as e:  # never let notifications break the run
        log_event("warn", f"notification failed: {e}")


# ----------------------------------------------------------------------------- process helpers
def pid_alive(pid) -> bool:
    if not pid:
        return False
    pid = int(pid)
    if IS_WIN:
        try:
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return False
            code = ctypes.c_ulong()
            ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
            k32.CloseHandle(h)
            return bool(ok) and code.value == 259  # STILL_ACTIVE
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def kill_tree(pid) -> None:
    if not pid:
        return
    if IS_WIN:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(int(pid), sig)
        except Exception:
            try:
                os.kill(int(pid), sig)
            except Exception:
                pass
        time.sleep(0.5)


def interrupt_proc(proc: subprocess.Popen, grace: float) -> None:
    if proc.poll() is not None:
        return
    try:
        if IS_WIN:
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            os.killpg(proc.pid, signal.SIGINT)
    except Exception:
        pass
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        kill_tree(proc.pid)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass


def keep_awake(on: bool) -> None:
    if not IS_WIN:
        return
    try:
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0))
    except Exception:
        pass


def run(cmd: list, cwd: Path | None = None, timeout: float | None = None, env: dict | None = None,
        check: bool = False) -> subprocess.CompletedProcess:
    try:
        r = subprocess.run(cmd, cwd=str(cwd or C.repo), capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, env=env)
    except subprocess.TimeoutExpired as e:
        r = subprocess.CompletedProcess(cmd, 124, e.stdout or "", (e.stderr or "") + f"\n[timeout after {timeout}s]")
    except FileNotFoundError as e:
        r = subprocess.CompletedProcess(cmd, 127, "", str(e))
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(map(str, cmd))} failed ({r.returncode}): {tail(r.stderr or r.stdout, 15)}")
    return r


def git(*args, cwd: Path | None = None, check=False, env=None) -> subprocess.CompletedProcess:
    return run(["git", *args], cwd=cwd, check=check, env=env)


def git_out(*args, cwd: Path | None = None) -> str:
    r = git(*args, cwd=cwd)
    return r.stdout.strip() if r.returncode == 0 else ""


def runner_env() -> dict:
    """Environment for git/gates run by the runner itself (never carries the agent marker)."""
    env = dict(os.environ)
    env.pop("AUTOPILOT_AGENT", None)
    env["PYTHONUTF8"] = "1"
    return env


# ----------------------------------------------------------------------------- python / claude resolution
def interpreter() -> str:
    if C.cfg["python"].get("interpreter"):
        return C.cfg["python"]["interpreter"]
    venv = C.repo / C.cfg["python"]["venv"]
    p = venv / ("Scripts/python.exe" if IS_WIN else "bin/python")
    return p.as_posix() if p.exists() else Path(sys.executable).as_posix()


def claude_prefix() -> list:
    b = C.cfg["claude"]["binary"]
    if isinstance(b, list):
        return [str(x) for x in b]
    found = shutil.which(b) if not os.path.isabs(b) else b
    if not found:
        raise SystemExit(f"Can't find '{b}' on PATH. Install Claude Code or set claude.binary in config.toml.")
    if IS_WIN and found.lower().endswith((".cmd", ".bat")):
        return ["cmd", "/c", found]
    return [found]


def subst(cmd: str, wt: Path | None = None, task: dict | None = None) -> list:
    q = shlex.quote  # paths may contain spaces (e.g. C:/Users/First Last/...)
    s = (cmd.replace("{py}", q(interpreter())).replace("{repo}", q(C.repo.as_posix()))
         .replace("{wt}", q((wt or C.repo).as_posix())).replace("{id}", (task or {}).get("id", "")))
    return shlex.split(s, posix=True)


# ----------------------------------------------------------------------------- worktrees
def wt_name(t: dict, st: dict) -> str:
    """Stable per task+generation (recorded in state, so editing a title mid-run can't orphan a worktree)."""
    g = st.get("generation", 1)
    names = st.setdefault("wt_names", {})
    if str(g) in names:
        return names[str(g)]
    base = f"{t['id'].lower()}-{slug(t.get('title') or t['id'])}"[:40].strip("-")
    name = base if g <= 1 else f"{base}-g{g}"
    names[str(g)] = name
    return name


def wt_path(name: str) -> Path:
    return C.repo / ".claude" / "worktrees" / name


def branch_of(name: str) -> str:
    return f"worktree-{name}"


def branch_exists(br: str) -> bool:
    return git("rev-parse", "--verify", "--quiet", f"refs/heads/{br}").returncode == 0


def remove_worktree(name: str, delete_branch: bool = True) -> bool:
    p = wt_path(name)
    ok = True
    if p.exists():
        git("worktree", "unlock", str(p))
        for i in range(4):
            r = git("worktree", "remove", "--force", str(p))
            if r.returncode == 0 or not p.exists():
                break
            time.sleep(2 * (i + 1))
        if p.exists():
            shutil.rmtree(p, ignore_errors=True)
        ok = not p.exists()
    git("worktree", "prune")
    if delete_branch and branch_exists(branch_of(name)):
        ok = git("branch", "-D", branch_of(name)).returncode == 0 and ok
    return ok


def ensure_worktree_from_branch(name: str) -> bool:
    """Recreate a missing or broken worktree directory from its surviving branch (keeps the agent's commits)."""
    p, br = wt_path(name), branch_of(name)
    if (p / ".git").exists():
        return True
    if not branch_exists(br):
        return False
    if p.exists():
        shutil.rmtree(p, ignore_errors=True)
    git("worktree", "unlock", str(p))  # Claude Code's lock survives a deleted directory and blocks prune
    git("worktree", "prune")
    p.parent.mkdir(parents=True, exist_ok=True)
    r = git("worktree", "add", str(p), br)
    if r.returncode != 0:
        log_event("warn", f"could not recreate {p} from {br}: {tail(r.stderr, 3)}")
    return r.returncode == 0


def sync_inputs(p: Path) -> None:
    """Copy gitignored inputs (.env, human notes) into an existing worktree before each run."""
    for pat in C.cfg["git"]["sync_patterns"]:
        for src in glob.glob(str(C.repo / pat), recursive=True):
            sp = Path(src)
            if not sp.is_file():
                continue
            rel = sp.relative_to(C.repo)
            dst = p / rel
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(sp, dst)
            except OSError:
                pass


def head_of(p: Path) -> str:
    return git_out("rev-parse", "HEAD", cwd=p)


def commits_ahead(br: str) -> int:
    out = git_out("rev-list", "--count", f"{C.cfg['project']['main_branch']}..{br}")
    return int(out or 0)


def is_clean(p: Path) -> bool:
    return git_out("status", "--porcelain", cwd=p) == ""


def contains_main(p: Path) -> bool:
    return git("merge-base", "--is-ancestor", C.cfg["project"]["main_branch"], "HEAD", cwd=p).returncode == 0


# ----------------------------------------------------------------------------- claude command
def cli_version() -> tuple:
    if C.cli_ver is None:
        try:
            r = run(claude_prefix() + ["--version"], timeout=60)
            C.cli_ver = ver_tuple(r.stdout) if r.returncode == 0 else ()
        except (Exception, SystemExit):
            C.cli_ver = ()
    return C.cli_ver


def watchdog_wait_ms() -> int:
    """How long one request may wait inside claude for a usage limit to reset.

    Only Claude Code 2.1.348+ announces that wait in the stream (api_retry.usage_limit), which is what lets the
    runner pause its stall timer and time budget. On older or unknown versions the in-process wait would look like a
    stall, so cap it at about a minute: claude then exits on a limit and the runner waits and resumes the session."""
    lim = C.cfg["limits"]
    if cli_version() >= CLAUDE_RECOMMENDED:
        return int(float(lim["watchdog_max_wait_hours"]) * 3600_000)
    return int(float(lim.get("watchdog_short_wait_minutes", 1)) * 60_000)


def frozen_denies(t: dict) -> list:
    out = []
    for fr in (C.cfg.get("protect") or {}).get("frozen", []):
        if t["id"] not in fr.get("tasks", []):
            out += [f"Edit({fr['path']})", f"Write({fr['path']})"]
    return out


def effort_for(t: dict) -> str:
    return C.cfg["claude"]["effort"][t["complexity"]]


def write_settings(t: dict, effort: str) -> Path:
    cc = C.cfg["claude"]
    deny, allow = list(cc.get("deny", [])) + frozen_denies(t), list(cc.get("allow", []))
    env = {
        "CLAUDE_CODE_EFFORT_LEVEL": effort,
        "CLAUDE_CODE_USE_POWERSHELL_TOOL": "1",
        "AUTOPILOT_AGENT": "1",
        "AUTOPILOT_TASK": t["id"],
        "AUTOPILOT_PYTHON": interpreter(),
        "BASH_DEFAULT_TIMEOUT_MS": "300000",
        "BASH_MAX_TIMEOUT_MS": "900000",
        "PYTHONUTF8": "1",
    }
    ac = autocompact_tokens()
    if ac:
        env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(ac)
    if C.cfg["limits"]["watchdog"]:
        env.update({
            "CLAUDE_CODE_RETRY_WATCHDOG": "1",
            "CLAUDE_CODE_RETRY_WATCHDOG_MAX_USAGE_LIMIT_WAIT_MS": str(watchdog_wait_ms()),
            "CLAUDE_CODE_RETRY_WATCHDOG_USAGE_LIMIT_RECHECK_MS": str(int(max(1, C.cfg["limits"]["watchdog_recheck_minutes"]) * 60_000)),
        })
    settings = {"worktree": {"baseRef": "head"}, "env": env, "permissions": {"deny": deny, "allow": allow}}
    path = C.sd / "settings" / f"{t['id']}.json"
    atomic_write(path, json.dumps(settings, indent=1))
    return path


def autocompact_tokens() -> int | None:
    v = str(C.cfg["claude"].get("autocompact") or "").strip().lower()
    if not v or v == "auto":
        return None
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([km]?)", v)
    if not m:
        return None
    n = float(m.group(1)) * {"": 1, "k": 1000, "m": 1_000_000}[m.group(2)]
    if m.group(2) == "" and n <= 1000:
        n *= 1000
    return int(n)


def child_env(t: dict, effort: str, model: str) -> dict:
    env = dict(os.environ)
    # Variables that would silently override this run's flags or bill an API key instead of the subscription.
    for k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_EFFORT_LEVEL", "CLAUDE_CODE_AUTO_COMPACT_WINDOW", "ANTHROPIC_MODEL"):
        if k == "ANTHROPIC_API_KEY" and C.cfg["claude"].get("allow_api_key"):
            continue
        env.pop(k, None)
    env.update({"CLAUDE_CODE_EFFORT_LEVEL": effort, "CLAUDE_CODE_USE_POWERSHELL_TOOL": "1",
                "AUTOPILOT_AGENT": "1", "AUTOPILOT_TASK": t["id"], "AUTOPILOT_PYTHON": interpreter(),
                "BASH_DEFAULT_TIMEOUT_MS": "300000", "BASH_MAX_TIMEOUT_MS": "900000", "PYTHONUTF8": "1",
                "CLAUDE_CODE_DISABLE_TERMINAL_TITLE": "1"})
    ac = autocompact_tokens()
    if ac:
        env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(ac)
    if C.cfg["limits"]["watchdog"]:
        env["CLAUDE_CODE_RETRY_WATCHDOG"] = "1"
        env["CLAUDE_CODE_RETRY_WATCHDOG_MAX_USAGE_LIMIT_WAIT_MS"] = str(watchdog_wait_ms())
        env["CLAUDE_CODE_RETRY_WATCHDOG_USAGE_LIMIT_RECHECK_MS"] = str(int(max(1, C.cfg["limits"]["watchdog_recheck_minutes"]) * 60_000))
    return env


def _norm(x) -> str:
    s = str(x)
    if IS_WIN and re.match(r"^/[A-Za-z]/", s):
        s = f"{s[1].upper()}:{s[2:]}"
    try:
        s = str(Path(s).resolve())
    except OSError:
        pass
    s = s.replace("\\", "/").rstrip("/")
    return s.lower() if IS_WIN else s

def same_path(a: str, b: Path) -> bool:
    return _norm(a) == _norm(b)


def inside(p: str, root: Path) -> bool:
    """True if p is root or below it. Relative paths count as inside (they resolve in the session's cwd)."""
    if not p or p.lower() in ("/dev/null", "nul"):
        return True
    if not (os.path.isabs(p) or p.startswith(("/", "\\")) or bool(re.match(r"^[A-Za-z]:[/\\]", p))):
        return True
    a, r = _norm(p), _norm(root)
    return a == r or a.startswith(r + "/")


def build_cmd(t: dict, st: dict, mode: str, sid: str, model: str, effort: str) -> list:
    cc = C.cfg["claude"]
    tools = cc["tools"] + ("," + t["tools_extra"] if t.get("tools_extra") else "")
    cmd = claude_prefix() + ["-p", "--worktree", wt_name(t, st)]
    cmd += ["--resume", sid] if mode == "resume" else ["--session-id", sid]
    cmd += ["--name", f"{C.cfg['project']['name']} {t['id']} {t.get('title', '')}"[:80],
            "--model", model, "--effort", effort,
            "--permission-mode", cc["permission_mode"]]
    if cc.get("permission_prompts"):
        cmd += ["--permission-prompts", cc["permission_prompts"]]
    cmd += ["--tools", tools]
    if cc.get("strict_mcp_config", True):
        cmd += ["--strict-mcp-config"]
    if cc.get("autocompact"):
        cmd += ["--autocompact", str(cc["autocompact"])]
    cmd += ["--settings", str(write_settings(t, effort)),
            "--output-format", "stream-json", "--verbose"]
    cmd += [str(x) for x in cc.get("extra_args", [])]
    return cmd


# ----------------------------------------------------------------------------- prompts
TASK_PROMPT = """You are the coding agent for "{project}". Execute task card {id} ("{title}") from SPEC.md §12 in this git worktree.

- Milestone {milestone} · complexity {complexity} · effort {effort} · time budget about {est} minutes of work.
- First read CLAUDE.md (operating rules), SPEC.md §0–§3, your card {id} in §12, and every section the card references.
  Then skim docs/PROGRESS.md (newest entries) and `git log --oneline -15` to see what earlier tasks did.
- Finished before you: {deps}.{soft}
- When you report RESULT: DONE, the autopilot runs these gates in this worktree; they must pass:
{gates}
- The autopilot, not you, merges into main, tags, pushes and deploys. Never push, tag, switch branches or touch main.
{extra}
Finish with the "Finish a task" checklist in CLAUDE.md. End your final message with exactly one of these lines:
RESULT: DONE
RESULT: BLOCKED <what is missing, and exactly what Jason must do>
RESULT: FAILED <why the card cannot be done as written>
"""

RESUME = {
    "limit": "You were paused by a Claude usage limit and the limit has now reset. Run `git status` and "
             "`git log --oneline -5` here, then continue task {id} exactly where you stopped.",
    "crash": "The previous run of this session ended unexpectedly ({detail}). Check `git status` and the last "
             "commits, then continue task {id}.",
    "stalled": "Your last step produced no output for {detail} and was interrupted. Never start servers or watchers "
               "in the background and never run interactive commands; use FastAPI TestClient and commands that finish "
               "within 5 minutes. Continue task {id}.",
    "budget": "You have spent about {detail} on task {id}. Finish now: make the gates pass with the smallest correct "
              "change, commit, add the PROGRESS.md entry, note leftovers in docs/BACKLOG.md, and end with the RESULT line.",
    "no_result": "Your last message did not end with a RESULT line. If task {id} is complete, verify, commit and reply "
                 "with `RESULT: DONE`; otherwise keep working.",
    "nocommit": "You reported DONE but this branch has no commits beyond main. Commit your work for task {id} "
                "(or explain with RESULT: FAILED), then end with the RESULT line.",
    "dirty": "You reported DONE but the worktree has uncommitted changes:\n{detail}\nCommit what belongs to task {id}, "
             "remove anything accidental, and end with the RESULT line.",
    "merge_main": "main has moved ahead of your branch (other tasks were merged). In this worktree run `git merge main`, "
                  "resolve any conflicts keeping both intents, rerun the tests, commit, and end with the RESULT line.",
    "gate": "The autopilot ran the acceptance gates on your branch and this one failed (exit {code}):\n"
            "  {cmd}\nLast output:\n```\n{detail}\n```\nFix the cause. Do not weaken, skip or delete tests or gates. "
            "Commit and end with `RESULT: DONE`.",
    "conflict": "Merging your branch into main conflicts in:\n{detail}\nIn this worktree run `git merge main`, resolve "
                "the conflicts, rerun the tests, commit, and end with `RESULT: DONE`.",
    "postmerge": "Your branch passed its gates, but after merging it into main this check failed (exit {code}):\n"
                 "  {cmd}\n```\n{detail}\n```\nRun `git merge main` here, reproduce, fix, commit, and end with `RESULT: DONE`.",
    "retry": "Jason asked the autopilot to retry task {id}. Re-read the card, check `git status` and continue. {detail}",
    "fresh": "You are continuing task {id} in a worktree where an earlier session already worked; that conversation "
             "is not available. Reconstruct the state from docs/PROGRESS.md, `git log --oneline main..HEAD`, "
             "`git diff main...HEAD --stat` and `git status`, then finish the card. {detail}",
}


def gate_lines(t: dict) -> str:
    cmds = list(C.cfg["gates"]["default"]) + list(t.get("gates", []))
    return "\n".join(f"    {c.replace('{py}', '$AUTOPILOT_PYTHON')}" for c in cmds) or "    (none)"


def build_prompt(t: dict, st: dict, mode: str) -> str:
    deps = ", ".join(f"{d} ({C.by_id[d].get('title', '')})" for d in t["depends_on"]) or "nothing"
    soft = ""
    if t.get("wait_for"):
        missing = [h for h in t["wait_for"] if S.t(h)["status"] != "done"]
        if missing:
            soft = (" These inputs were NOT ready in time: "
                    + ", ".join(f"{h} ({C.by_id[h]['title']}, {S.t(h)['status']})" for h in missing)
                    + ". Follow the card's fallback for missing inputs and say so in PROGRESS.md.")
        else:
            soft = " Inputs it waits for are ready: " + ", ".join(t["wait_for"]) + "."
    extra = (t.get("prompt_extra") or "").strip()
    base = TASK_PROMPT.format(project=C.cfg["project"]["name"], id=t["id"], title=t["title"],
                              milestone=t.get("milestone") or "-", complexity=t["complexity"],
                              effort=effort_for(t), est=t["est_min"], deps=deps, soft=soft,
                              gates=gate_lines(t), extra=extra)
    if mode == "fresh":
        return base
    reason = st.get("resume_reason") or "crash"
    info = st.get("resume_info") or {}
    msg = RESUME.get(reason, RESUME["crash"]).format(id=t["id"], detail=info.get("detail", ""),
                                                     code=info.get("code", ""), cmd=info.get("cmd", ""))
    if mode == "fresh_in_wt":
        return RESUME["fresh"].format(id=t["id"], detail=("Earlier problem: " + msg) if reason != "crash" else "") + "\n\n" + base
    pre = ""
    if info.get("main_moved"):
        pre = RESUME["merge_main"] + "\n\n"
    return pre + msg + "\n\nReminder of the task:\n" + base


# ----------------------------------------------------------------------------- limit parsing
LIMIT_RE = re.compile(r"(hit your [a-z ]*limit|usage limit|limit reached|rate_limit|credits_required|"
                      r"out of usage credits|spend limit|usage credits required)", re.I)
RESET_RE = re.compile(
    r"resets?\s+(?:at\s+)?(?P<when>(?:(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?\s+)?"
    r"(?:(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2},?\s+(?:at\s+)?)?"
    r"\d{1,2}(?::\d{2})?\s*[ap]\.?m\.?)(?:\s*\((?P<tz>[A-Za-z_]+/[A-Za-z_/]+)\))?", re.I)
EPOCH_RE = re.compile(r"\|(\d{10})\b")
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
WEEKDAYS = {d: i for i, d in enumerate(["mon", "tue", "wed", "thu", "fri", "sat", "sun"])}


def parse_reset(text: str, ref: float | None = None) -> float | None:
    """Turn 'resets 3:45pm', 'resets Mon 12:00am', 'resets Dec 18, 9am (America/New_York)' or '|1766000000' into epoch."""
    if not text:
        return None
    m = EPOCH_RE.search(text)
    if m:
        return float(m.group(1))
    m = RESET_RE.search(text)
    if not m:
        return None
    when, tzname = m.group("when").lower().replace(".", ""), m.group("tz")
    ref = ref or now()
    tz = None
    if tzname:
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(tzname)
        except Exception:
            tz = None
    base = dt.datetime.fromtimestamp(ref, tz) if tz else dt.datetime.fromtimestamp(ref).astimezone()
    tm = re.search(r"(\d{1,2})(?::(\d{2}))?\s*([ap])m", when)
    if not tm:
        return None
    hh, mm, ap = int(tm.group(1)) % 12, int(tm.group(2) or 0), tm.group(3)
    if ap == "p":
        hh += 12
    md = re.search(r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+(\d{1,2})", when)
    wd = re.match(r"(mon|tue|wed|thu|fri|sat|sun)", when)
    cand = base.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if md:
        cand = cand.replace(month=MONTHS[md.group(1)], day=int(md.group(2)))
        if cand.timestamp() < ref - 86400:
            cand = cand.replace(year=cand.year + 1)
    elif wd:
        delta = (WEEKDAYS[wd.group(1)] - base.weekday()) % 7
        cand = cand + dt.timedelta(days=delta)
        if cand.timestamp() < ref - 600:
            cand += dt.timedelta(days=7)
    else:
        if cand.timestamp() < ref - 600:
            cand += dt.timedelta(days=1)
    ts = cand.timestamp()
    return max(ts, ref + 60) if ts < ref else ts


# ----------------------------------------------------------------------------- one claude run
class RunCtx:
    def __init__(self, t: dict, log_path: Path):
        self.t = t
        self.log_path = log_path
        self.session_id = None
        self.result: dict | None = None
        self.last_out = now()
        self.activity = collections.deque(maxlen=12)
        self.stderr = collections.deque(maxlen=200)
        self.limit_until: float | None = None    # in-process wait (watchdog) in progress
        self.limit_type = ""
        self.limit_reset_seen: float | None = None
        self.rejected = False
        self.wait_started: float | None = None
        self.waited = 0.0
        self.denials = 0
        self.tools = 0
        self.cwd = ""
        self.assistant_text = ""
        self.edit_paths: list[str] = []

    def feed(self, line: str) -> None:
        try:
            ev = json.loads(line)
        except ValueError:
            return
        typ, sub = ev.get("type"), ev.get("subtype")
        if ev.get("session_id"):
            self.session_id = ev["session_id"]
        if typ == "system" and sub == "init":
            self.cwd = ev.get("cwd", "")
        elif typ == "system" and sub == "api_retry":
            ul = ev.get("usage_limit") or {}
            if ul.get("resets_at"):
                self._limit_wait(float(ul["resets_at"]), ul.get("rate_limit_type") or "usage")
            else:
                if self.wait_started is None:
                    self.wait_started = now()  # exclude 429/529 outage waits from active time budget
                self.activity.append(f"API retry {ev.get('attempt')} ({ev.get('error_status') or ev.get('error') or 'retry'})")
        elif typ == "rate_limit_event":
            info = ev.get("rate_limit_info") or {}
            ra = info.get("resetsAt") or info.get("resets_at")
            if ra and float(ra) > 1e12:
                ra = float(ra) / 1000
            rtype = info.get("rateLimitType") or info.get("rate_limit_type") or ""
            status = info.get("status")
            with S.lock:
                u = S.d["usage"].setdefault(rtype or "current", {})
                u.update({"status": status, "utilization": info.get("utilization"), "resets_at": ra, "seen": now()})
            if status == "rejected":
                self.rejected = True
                self.limit_type = "credits_required" if info.get("errorCode") == "credits_required" else (rtype or self.limit_type)
                if ra:
                    self.limit_reset_seen = float(ra)  # api_retry or record_limit logs it once
        elif typ == "system" and sub == "permission_denied":
            self.denials += 1
            self.activity.append("permission denied: " + json.dumps(ev)[:120])
        elif typ == "assistant":
            self._resume_from_wait()
            for c in (ev.get("message") or {}).get("content") or []:
                if c.get("type") == "tool_use":
                    self.tools += 1
                    inp = c.get("input") or {}
                    self.activity.append(describe_tool(c.get("name", ""), inp))
                    if c.get("name") in ("Edit", "Write", "NotebookEdit") and inp.get("file_path"):
                        self.edit_paths.append(str(inp["file_path"]))
                elif c.get("type") == "text" and c.get("text"):
                    self.assistant_text = c["text"]
        elif typ == "result":
            self.result = ev
        with S.lock:
            cur = S.d.get("current")
            if cur and self.activity:
                cur["last_activity"] = self.activity[-1]
                cur["last_activity_at"] = iso()

    def _limit_wait(self, resets_at: float, rtype: str) -> None:
        if self.wait_started is None:
            self.wait_started = now()
            with S.lock:
                S.d["limit_history"].append({"hit_at": now(), "resets_at": resets_at, "type": rtype,
                                             "active_min": round(S.d.get("window_active_sec", 0.0) / 60, 1),
                                             "in_process": True})
                S.d["window_active_sec"] = 0.0
        self.limit_until = resets_at
        self.limit_type = rtype
        with S.lock:
            S.d["limit"] = {"active": True, "until": resets_at, "type": rtype, "source": "in-process (watchdog)",
                            "since": iso()}
        notify("Usage limit — waiting", f"{rtype} limit; Claude Code waits in-process until {fmt_t(resets_at)}, "
               "then continues the same session.", "high", key=f"limit-{int(resets_at)}")

    def _resume_from_wait(self) -> None:
        if self.wait_started is not None:
            self.waited += now() - self.wait_started
            self.wait_started = None
            self.limit_until = None
            with S.lock:
                S.d["limit"] = {}


_WT_PREFIX = re.compile(r"^.*?[/\\]worktrees[/\\][^/\\]+[/\\]")


def describe_tool(name: str, inp: dict) -> str:
    if name in ("Bash", "PowerShell", "Monitor"):
        return f"{name}: {str(inp.get('command', ''))[:90]}"
    if name in ("Edit", "Write", "Read", "NotebookEdit"):
        fp = _WT_PREFIX.sub("", str(inp.get("file_path", "")))
        return f"{name} {fp[:90]}"
    if name in ("Grep", "Glob"):
        return f"{name} {str(inp.get('pattern', ''))[:60]}"
    if name in ("WebFetch", "WebSearch"):
        return f"{name} {str(inp.get('url') or inp.get('query') or '')[:80]}"
    return name


def classify(ctx: RunCtx, code: int, forced: str | None) -> tuple[str, str]:
    if forced:
        return forced, ""
    res = ctx.result or {}
    text = "\n".join([str(res.get("result") or ""), "\n".join(map(str, res.get("errors") or [])),
                      "\n".join(ctx.stderr)])
    body = str(res.get("result") or "") or ctx.assistant_text
    marks = re.findall(r"^\s*\**RESULT:\s*(DONE|BLOCKED|FAILED)\b\**[ :\-—]*(.*)$", body, re.M | re.I)
    if marks and not res.get("is_error"):
        kind, why = marks[-1]
        return {"DONE": "done", "BLOCKED": "blocked", "FAILED": "agent_failed"}[kind.upper()], why.strip()
    if ctx.rejected or (LIMIT_RE.search(text) and (res.get("is_error") or code != 0 or not res)):
        return "limit", tail(text, 3)
    if re.search(r"No conversation found", text, re.I):
        return "no_session", ""
    sfr = str(res.get("startup_failure_reason") or "")
    if sfr.startswith("worktree") or re.search(r"Refusing to use .* as an isolation worktree|cannot resume into worktree|"
                                               r"Error creating worktree|could not verify worktree", text, re.I):
        return "worktree_error", tail(text, 4)
    if res and not res.get("is_error"):
        return "no_result", ""
    return "crash", f"exit {code}: " + tail(text, 4)


def launch(t: dict, st: dict, mode: str, prompt: str) -> tuple[str, str, RunCtx]:
    model = st.get("model_override") if st.get("model_override_until", 0) > now() else C.cfg["claude"]["model"]
    effort = effort_for(t)
    sid = st["session_id"]
    n = len(st["runs"]) + 1
    log_path = C.sd / "logs" / f"{t['id']}-r{n:02d}.jsonl"
    prompt_path = C.sd / "prompts" / f"{t['id']}-r{n:02d}.txt"
    atomic_write(prompt_path, prompt)
    cmd = build_cmd(t, st, mode, sid, model, effort)
    env = child_env(t, effort, model)
    ctx = RunCtx(t, log_path)
    rec = {"n": n, "mode": mode, "reason": st.get("resume_reason"), "started": iso(), "model": model,
           "effort": effort, "session_id": sid, "log": log_path.name}
    st["runs"].append(rec)
    st["status"] = "running"
    log_event("run", f"{mode} run {n} · {model} · effort {effort} · worktree {wt_name(t, st)}", t["id"])
    kwargs = dict(cwd=str(C.repo), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if IS_WIN:
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(cmd, **kwargs)
    except OSError as e:
        rec.update(ended=iso(), outcome="crash")
        return "crash", f"could not start claude: {e}", ctx
    with S.lock:
        S.d["current"] = {"task": t["id"], "pid": proc.pid, "started": iso(), "mode": mode, "run": n,
                          "effort": effort, "model": model, "last_activity": "starting", "last_activity_at": iso()}
    S.save()
    q: queue.Queue = queue.Queue()

    def reader(stream, tag):
        try:
            for raw in iter(stream.readline, b""):
                q.put((tag, raw.decode("utf-8", errors="replace").rstrip("\r\n")))
        except Exception:
            pass
        q.put((tag, None))

    threading.Thread(target=reader, args=(proc.stdout, "out"), daemon=True).start()
    threading.Thread(target=reader, args=(proc.stderr, "err"), daemon=True).start()
    try:
        proc.stdin.write(prompt.encode("utf-8"))
        proc.stdin.close()
    except OSError:
        pass

    wd = C.cfg["watchdog"]
    stall_s = float(wd["stall_minutes"]) * 60
    est_s = max(1.0, float(t["est_min"])) * 60
    start = now()
    open_streams, forced = 2, None
    expect_wt = wt_path(wt_name(t, st))
    cwd_checked = False
    forced_at = 0.0
    with open(log_path, "a", encoding="utf-8") as logf:
        while open_streams:
            try:
                tag, line = q.get(timeout=1.0)
            except queue.Empty:
                tag, line = None, None
            if tag and line is None:
                open_streams -= 1
            elif tag == "out":
                logf.write(line + "\n")
                ctx.last_out = now()
                ctx.feed(line)
            elif tag == "err" and line:
                ctx.stderr.append(line)
                logf.write(json.dumps({"type": "stderr", "line": line}) + "\n")
            if tag is None and proc.poll() is not None and now() - ctx.last_out > 20:
                break  # claude exited but a leftover child still holds its stdout open
            if forced:
                forced_at = forced_at or now()
                if now() - forced_at > 90:
                    kill_tree(proc.pid)
                    break
                continue
            if ctx.cwd and not cwd_checked:
                cwd_checked = True
                if not same_path(ctx.cwd, expect_wt):
                    log_event("warn", f"session reports cwd {ctx.cwd}, expected {expect_wt}; watching its edits", t["id"])
            if ctx.edit_paths:
                outside = [p for p in ctx.edit_paths if not inside(p, expect_wt)]
                ctx.edit_paths.clear()
                if outside:
                    forced = "worktree_error"
                    log_event("warn", f"agent edited {outside[0]} outside its worktree; stopping it", t["id"])
                    notify(f"{t['id']} edited outside its worktree", f"{outside[0]} — check `git status` in the main "
                           "checkout; the task restarts in its worktree.", "urgent")
                    interrupt_proc(proc, 5)
                    continue
            if (C.sd / "STOP_NOW").exists():
                STOP_NOW.set()
                STOP.set()
            if STOP_NOW.is_set():
                forced = "stop"
                interrupt_proc(proc, float(wd["interrupt_grace_seconds"]))
                continue
            waiting = ctx.limit_until is not None and now() < ctx.limit_until + 900
            if not waiting and ctx.limit_until is not None and now() >= ctx.limit_until + 900:
                ctx._resume_from_wait()  # waited past the reset with no output: count as stall from here
                ctx.last_out = now()
            if not waiting and now() - ctx.last_out > stall_s:
                forced = "stalled"
                log_event("warn", f"no output for {fmt_dur(now() - ctx.last_out)}; interrupting", t["id"])
                interrupt_proc(proc, float(wd["interrupt_grace_seconds"]))
                continue
            active = st["active_sec"] + (now() - start) - ctx.waited - ((now() - ctx.wait_started) if ctx.wait_started else 0)
            if active > est_s * wd["budget_fail_factor"]:
                forced = "budget_fail"
                interrupt_proc(proc, float(wd["interrupt_grace_seconds"]))
            elif active > est_s * wd["budget_wrapup_factor"] and not st.get("wrapup_sent"):
                forced = "budget"
                interrupt_proc(proc, float(wd["interrupt_grace_seconds"]))
            elif active > est_s * wd["budget_warn_factor"] and not st.get("warned_budget"):
                st["warned_budget"] = True
                notify(f"{t['id']} running long", f"{fmt_dur(active)} vs estimate {t['est_min']}m. "
                       f"It will be told to wrap up at {wd['budget_wrapup_factor']}x.", "info")
    try:
        code = proc.wait(timeout=60)
    except subprocess.TimeoutExpired:
        kill_tree(proc.pid)
        code = -9
    ctx._resume_from_wait() if ctx.wait_started else None
    elapsed = now() - start
    active = max(0.0, elapsed - ctx.waited)
    st["active_sec"] = st.get("active_sec", 0.0) + active
    st["limit_wait_sec"] = st.get("limit_wait_sec", 0.0) + ctx.waited
    with S.lock:
        S.d["totals"]["active_sec"] += active
        S.d["totals"]["limit_wait_sec"] += ctx.waited
        S.d["window_active_sec"] = S.d.get("window_active_sec", 0.0) + active
        S.d["current"] = None
        if ctx.result and ctx.result.get("total_cost_usd"):
            S.d["totals"]["cost_usd"] = S.d["totals"].get("cost_usd", 0.0) + float(ctx.result["total_cost_usd"] or 0) - float(st.get("last_cost", 0) or 0)
            st["last_cost"] = float(ctx.result["total_cost_usd"] or 0)
    if ctx.session_id and ctx.session_id != st.get("session_id"):
        st["session_id"] = ctx.session_id
    outcome, detail = classify(ctx, code, forced)
    rec.update(ended=iso(), outcome=outcome, exit=code, active_min=round(active / 60, 1),
               waited_min=round(ctx.waited / 60, 1), tools=ctx.tools, denials=ctx.denials,
               turns=(ctx.result or {}).get("num_turns"), cost=(ctx.result or {}).get("total_cost_usd"))
    if ctx.denials:
        log_event("warn", f"{ctx.denials} tool call(s) denied by permissions/auto mode (see {log_path.name})", t["id"])
    S.save()
    return outcome, detail, ctx


# ----------------------------------------------------------------------------- gates / merge / deploy
def ensure_deps(cwd: Path) -> tuple[bool, str]:
    if not C.cfg["gates"].get("install_deps", True):
        return True, ""
    files = [f for f in ("requirements.txt", "requirements-dev.txt") if (cwd / f).exists()]
    if not files:
        return True, ""
    h = hashlib.sha256(b"".join((cwd / f).read_bytes() for f in files)).hexdigest()
    with S.lock:
        if S.d["deps_hash"].get("venv") == h:
            return True, ""
    cmd = [interpreter(), "-m", "pip", "install", "--disable-pip-version-check", "-q"]
    for f in files:
        cmd += ["-r", f]
    log_event("deps", f"installing {' + '.join(files)} into the shared venv")
    r = run(cmd, cwd=cwd, timeout=1500, env=runner_env())
    if r.returncode != 0:
        return False, tail(r.stdout + "\n" + r.stderr, 40)
    with S.lock:
        S.d["deps_hash"]["venv"] = h
    return True, ""


def run_gates(cmds: list[str], cwd: Path, t: dict) -> tuple[bool, dict]:
    ok, out = ensure_deps(cwd)
    if not ok:
        return False, {"cmd": "pip install -r requirements*.txt", "code": 1, "detail": out}
    timeout = float(C.cfg["gates"]["timeout_minutes"]) * 60
    for c in cmds:
        args = subst(c, cwd, t)
        r = run(args, cwd=cwd, timeout=timeout, env=runner_env())
        if r.returncode != 0:
            return False, {"cmd": c.replace("{py}", "$AUTOPILOT_PYTHON"), "code": r.returncode,
                           "detail": tail(r.stdout + "\n" + r.stderr, 60)}
    return True, {}


def main_checkout_ready() -> tuple[bool, str, bool]:
    """Returns (ok, reason, stashed). Stashes edits under stash_paths (e.g. tasks.toml) so a merge can't clobber them."""
    mb = C.cfg["project"]["main_branch"]
    cur = git_out("rev-parse", "--abbrev-ref", "HEAD")
    if cur != mb:
        return False, f"the main checkout is on '{cur}', not '{mb}'", False
    raw = git("status", "--porcelain", "--untracked-files=no").stdout  # don't strip: column 1 can be a space
    dirty = [ln[3:].strip().strip('"') for ln in raw.splitlines() if ln.strip()]
    dirty = [d.split(" -> ")[-1] for d in dirty]
    if not dirty:
        return True, "", False
    allowed = tuple(C.cfg["git"]["stash_paths"])
    if all(p.replace("\\", "/").startswith(allowed) for p in dirty):
        r = git("stash", "push", "-m", "autopilot: your plan edits", "--", *allowed)
        return (r.returncode == 0), (tail(r.stderr, 5) if r.returncode else ""), r.returncode == 0
    return False, "uncommitted changes in the main checkout: " + ", ".join(dirty[:6]), False


def unstash(stashed: bool) -> None:
    if stashed:
        r = git("stash", "pop")
        if r.returncode != 0:
            notify("Could not restore your stashed plan edits", "Run `git stash list` / `git stash pop` in the repo.",
                   "urgent")


def build_log_line(t: dict, st: dict) -> str:
    runs = len(st["runs"])
    waits = sum(1 for r in st["runs"] if r.get("outcome") == "limit")
    return (f"| {fmt_t(now())} | {t['id']} | {t['title']} | {t['complexity']} → {effort_for(t)} | {runs} | "
            f"{fmt_dur(st['active_sec'])} | {waits} | {fmt_dur(st.get('limit_wait_sec', 0))} |")


def merge_into_main(t: dict, st: dict) -> tuple[str, dict]:
    name = wt_name(t, st)
    br = branch_of(name)
    ok, why, stashed = main_checkout_ready()
    if not ok:
        return "wait_clean", {"detail": why}
    try:
        msg = f"merge({t['id']}): {t['title']} [autopilot]"
        r = git("merge", "--no-ff", "--no-commit", br, env=runner_env())
        if r.returncode != 0:
            files = git_out("diff", "--name-only", "--diff-filter=U") or tail(r.stdout + r.stderr, 8)
            git("merge", "--abort")
            return "conflict", {"detail": files}
        if not Path(C.repo / ".git" / "MERGE_HEAD").exists() and "Already up to date" in (r.stdout + r.stderr):
            return "nothing", {}
        bl = C.cfg["git"].get("build_log")
        if bl:
            p = C.repo / bl
            if not p.exists():
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("# Build log\n\nWritten by the autopilot at each merge (times ET; active = agent working "
                             "time, excluding usage-limit waits).\n\n| Merged | Task | Title | Complexity → effort | Runs | "
                             "Active | Limit waits | Waited |\n|---|---|---|---|---|---|---|---|\n", encoding="utf-8")
            with open(p, "a", encoding="utf-8") as f:
                f.write(build_log_line(t, st) + "\n")
            git("add", bl)
        post = list(C.cfg["gates"].get("post_merge", []))
        if post:
            okg, info = run_gates(post, C.repo, t)
            if not okg:
                git("merge", "--abort")
                if bl:
                    git("checkout", "--", bl)
                return "postmerge", info
        r = git("commit", "--no-verify", "-m", msg, env=runner_env())
        if r.returncode != 0:
            git("merge", "--abort")
            return "error", {"detail": tail(r.stdout + r.stderr, 10)}
        return "ok", {"sha": git_out("rev-parse", "HEAD")}
    finally:
        unstash(stashed)


def push_main(tag: str = "", title: str = "") -> tuple[bool, str]:
    if not C.cfg["git"].get("push", True):
        return True, "push disabled"
    remote, mb = C.cfg["project"]["remote"], C.cfg["project"]["main_branch"]
    env = runner_env()
    if tag and git("rev-parse", "--verify", "--quiet", f"refs/tags/{tag}").returncode != 0:
        git("tag", "-a", tag, "-m", f"{tag}: {title}", env=env)
    last = ""
    for i in range(3):
        r = git("push", remote, mb, env=env)
        if r.returncode == 0:
            if tag:
                rt = git("push", remote, tag, env=env)
                if rt.returncode != 0:
                    last = tail(rt.stderr, 5)
                    continue
            return True, ""
        last = tail(r.stderr or r.stdout, 6)
        time.sleep(5 * (i + 1))
    return False, last


def enqueue_deploy(t: dict, sha: str) -> None:
    with S.lock:
        S.d["deploys"].append({"sha": sha, "task": t["id"], "status": "pending", "since": now(),
                               "actions": t.get("post_deploy", []), "actions_done": False})
        S.d["deploys"] = S.d["deploys"][-40:]


def http(method: str, url: str, token: str = "", timeout: float = 15) -> tuple[int, str]:
    req = urllib.request.Request(url, method=method, data=b"" if method == "POST" else None,
                                 headers={"User-Agent": "called-it-autopilot", **({"Authorization": f"Bearer {token}"} if token else {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(200_000).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read(20_000).decode("utf-8", errors="replace")
    except Exception as e:
        return 0, str(e)


def run_actions(d: dict, base: str) -> bool:
    ok = True
    for a in d.get("actions", []):
        token = env_get(a.get("auth_env", "")) if a.get("auth_env") else ""
        for i in range(3):
            code, body = http(a.get("method", "GET").upper(), base.rstrip("/") + a["path"], token)
            good = code == int(a.get("expect_status", 200)) and (not a.get("contains") or a["contains"] in body)
            if good:
                break
            time.sleep(5 * (i + 1))
        log_event("deploy", f"{a.get('method', 'GET')} {a['path']} → {code}{'' if good else ' (FAILED)'}", d["task"])
        ok = ok and good
    return ok


def deploy_monitor() -> None:
    while not SHUTDOWN.is_set():
        try:
            base = env_get(C.cfg["deploy"]["base_url_env"]).rstrip("/")
            with S.lock:
                pend = [d for d in S.d["deploys"] if d["status"] in ("pending", "waiting_url")]
            if pend:
                if not base:
                    for d in pend:
                        d["status"] = "waiting_url"
                else:
                    code, body = http("GET", base + C.cfg["deploy"]["version_path"])
                    live = ""
                    if code == 200:
                        try:
                            js = json.loads(body)
                            live = str(js.get("sha") or js.get("commit") or js.get("git_sha") or "")
                        except ValueError:
                            live = body.strip()[:64]
                    for d in sorted(pend, key=lambda x: x["since"]):
                        if d["status"] == "waiting_url":
                            d["since"] = now()
                        d["status"] = "pending"
                        newer_live = live and live != "unknown" and len(live) >= 7 and git(
                            "merge-base", "--is-ancestor", d["sha"], live).returncode == 0
                        if newer_live or (live and (live.startswith(d["sha"][:7]) or d["sha"].startswith(live[:7]))):
                            d["status"] = "verified"
                            d["verified_at"] = now()
                            ok = run_actions(d, base)
                            d["actions_ok"] = ok
                            log_event("deploy", f"live at {d['sha'][:7]} ✔" + ("" if ok else " (post-deploy action failed)"), d["task"])
                            if not ok:
                                notify(f"{d['task']} post-deploy action failed", "See .autopilot/runner.log", "high")
                        elif live == "unknown" and code == 200 and now() - d["since"] > 180:
                            d["status"] = "unverifiable"
                            run_actions(d, base)
                            notify("Deploy SHA unknown", "/version doesn't report a commit SHA; checked health only.",
                                   "info", key="sha-unknown")
                        elif now() - d["since"] > float(C.cfg["deploy"]["timeout_minutes"]) * 60:
                            d["status"] = "timeout"
                            notify(f"Deploy not live: {d['task']} ({d['sha'][:7]})",
                                   f"{base}{C.cfg['deploy']['version_path']} still reports '{live or code}'. "
                                   "Check the host's deploy logs.", "urgent")
            S.save()
        except Exception as e:  # pragma: no cover
            log_event("warn", f"deploy monitor: {e}")
        SHUTDOWN.wait(float(C.cfg["deploy"]["poll_seconds"]))


# ----------------------------------------------------------------------------- human tasks
def human_check(t: dict) -> tuple[bool, str]:
    checks = []
    if t.get("check_env"):
        missing = [k for k in t["check_env"] if not env_get(k)]
        checks.append((not missing, "missing " + ", ".join(missing) if missing else ""))
    if t.get("check_file"):
        p = C.repo / t["check_file"]
        if not p.exists():
            checks.append((False, f"{t['check_file']} not found"))
        else:
            text = p.read_text(encoding="utf-8", errors="replace")
            body = re.sub(r"<!--.*?-->", "", text, flags=re.S)
            n = len(re.findall(r"^\s*(?:[-*]\s+\S|##\s+\S)", body, re.M))
            good = n >= int(t.get("check_min_entries") or 0) and len(body.strip()) >= int(t.get("check_min_bytes") or 0)
            checks.append((good, f"{n} entries in {t['check_file']}"))
    if t.get("check_url"):
        base = env_get(C.cfg["deploy"]["base_url_env"])
        if not base:
            checks.append((False, "PUBLIC_BASE_URL not set"))
        else:
            code, _ = http("GET", base.rstrip("/") + t["check_url"], timeout=10)
            checks.append((code == 200, f"{t['check_url']} → {code}"))
    if not checks:
        return False, "manual"
    return all(c[0] for c in checks), "; ".join(c[1] for c in checks if c[1])


_last_url_check = {"t": 0.0}


def refresh_humans() -> None:
    load_envfile()
    for t in C.tasks:
        if t["kind"] != "human":
            continue
        st = S.t(t["id"])
        if st["status"] == "done":
            continue
        if t.get("check_url") and now() - _last_url_check["t"] < 120:
            continue
        if not (t.get("check_env") or t.get("check_file") or t.get("check_url")):
            continue
        if t.get("check_url"):
            _last_url_check["t"] = now()
        ok, why = human_check(t)
        st["check"] = why
        if ok:
            st["status"] = "done"
            st["done_at"] = iso()
            log_event("human", f"{t['title']} — detected as done ({why})", t["id"])


def human_reminders() -> None:
    for t in C.tasks:
        if t["kind"] != "human" or S.t(t["id"])["status"] == "done":
            continue
        due = parse_when(t.get("due"))
        blocks = [x["id"] for x in C.tasks if t["id"] in x["depends_on"] and S.t(x["id"])["status"] not in TERMINAL]
        if due and 0 < due - now() < 3600:
            notify(f"Due soon: {t['id']}", f"{t['title']} — due {fmt_t(due)}. {t.get('instructions', '')}"[:400],
                   "high", key=f"due-{t['id']}")
        elif due and now() > due:
            notify(f"Overdue: {t['id']}", f"{t['title']} (was due {fmt_t(due)})"
                   + (f"; blocking {', '.join(blocks)}" if blocks else ""), "high", key=f"overdue-{t['id']}", every_s=4 * 3600)


# ----------------------------------------------------------------------------- scheduling
def dep_state(t: dict) -> tuple[bool, str]:
    for d in t["depends_on"]:
        dt_, ds = C.by_id[d], S.t(d)["status"]
        if dt_["kind"] == "human":
            if ds != "done":
                return False, f"needs {d} ({dt_['title']})"
        elif ds not in ("done", "cut"):
            return False, f"after {d}" + (" (failed)" if ds == "failed" else " (blocked)" if ds == "blocked" else "")
    if t.get("wait_for"):
        wu = parse_when(t.get("wait_until"))
        missing = [h for h in t["wait_for"] if S.t(h)["status"] != "done"]
        if missing and (not wu or now() < wu):
            return False, f"waiting for {', '.join(missing)} until {fmt_t(wu)}"
    miss = [k for k in t.get("requires_env", []) if not env_get(k)]
    if miss:
        return False, "needs .env " + ", ".join(miss)
    nb = parse_when(t.get("not_before"))
    if nb and now() < nb:
        return False, f"not before {fmt_t(nb)}"
    return True, ""


def order_key(t: dict) -> tuple:
    st = S.t(t["id"])
    resuming = 0 if st["status"] in ("interrupted", "waiting_limit", "running") or st.get("session_id") else 1
    return (resuming, parse_when(t.get("due")) or 9e12, t["_index"])


def pick_next() -> tuple[dict | None, list]:
    reasons = []
    cands = []
    freeze = parse_when(C.cfg["project"].get("freeze_at"))
    for t in C.tasks:
        if t["kind"] != "agent":
            continue
        st = S.t(t["id"])
        if st["status"] in TERMINAL or st["status"] == "blocked":
            continue
        ok, why = dep_state(t)
        if not ok:
            reasons.append((t["id"], why))
            continue
        if freeze and now() > freeze and not t.get("hotfix"):
            reasons.append((t["id"], "feature freeze passed"))
            continue
        cands.append(t)
    cands.sort(key=order_key)
    return (cands[0] if cands else None), reasons


def auto_cuts() -> None:
    for t in C.tasks:
        if t["kind"] != "agent":
            continue
        st = S.t(t["id"])
        if st["status"] != "pending" or st.get("session_id"):
            continue
        ls = parse_when(t.get("latest_start"))
        if ls and now() > ls:
            cut_task(t, f"not started by its latest start {fmt_t(ls)}")
            continue
        if t.get("run_if_slack_min") and dep_state(t)[0]:
            proj = project_eta(exclude={t["id"]})
            freeze = parse_when(C.cfg["project"].get("freeze_at"))
            if freeze:
                slack = (freeze - proj["finish"]) / 60
                if slack < float(t["run_if_slack_min"]):
                    cut_task(t, f"only {int(slack)} min of projected slack before freeze (needs {t['run_if_slack_min']})")


def cut_task(t: dict, why: str) -> None:
    st = S.t(t["id"])
    st["status"] = "cut"
    st["note"] = why
    log_event("cut", why, t["id"])
    notify(f"Cut {t['id']}", f"{t['title']}: {why}. Undo with `autopilot uncut {t['id']}`.", "high")


# ----------------------------------------------------------------------------- the task state machine
def set_resume(st: dict, reason: str, **info) -> None:
    st["resume_reason"] = reason
    st["resume_info"] = info


def wait_until(ts: float, label: str) -> bool:
    """Sleep until ts. Returns False if a stop was requested. A WAKE file ends the wait early."""
    if TEST_MAX_WAIT:
        ts = min(ts, now() + TEST_MAX_WAIT)
    wake = C.sd / "WAKE"
    box = C.sd / "inbox"
    while now() < ts:
        if STOP.is_set() or STOP_NOW.is_set() or (C.sd / "STOP").exists() or (C.sd / "STOP_NOW").exists():
            check_stop_files()
            return False
        if wake.exists():
            wake.unlink(missing_ok=True)
            log_event("wake", f"woken early from: {label}")
            return True
        if box.exists() and any(box.glob("*.json")):
            process_inbox()
            if label == "idle":
                return True
        time.sleep(min(2.0, max(0.2, ts - now())))
    return True


def check_stop_files() -> None:
    if (C.sd / "STOP_NOW").exists():
        STOP_NOW.set()
        STOP.set()
    if (C.sd / "STOP").exists():
        STOP.set()


def record_limit(t: dict, st: dict, ctx: RunCtx, detail: str) -> float:
    lim = C.cfg["limits"]
    text = "\n".join([str((ctx.result or {}).get("result") or ""), "\n".join(ctx.stderr)])
    reset = ctx.limit_reset_seen or parse_reset(text)
    guessed = reset is None
    if guessed:
        streak = st.get("limit_guess_streak", 0)
        mins = min(float(lim["fallback_wait_minutes"]) * (2 ** streak), float(lim["max_fallback_wait_minutes"]))
        st["limit_guess_streak"] = streak + 1
        reset = now() + mins * 60
    else:
        st["limit_guess_streak"] = 0
    rtype = ctx.limit_type or ("opus" if re.search(r"opus limit", text, re.I) else
                               "weekly" if re.search(r"weekly", text, re.I) else "session")
    until = reset + float(lim["reset_buffer_seconds"])
    with S.lock:
        S.d["limit"] = {"active": True, "until": until, "type": rtype, "source": "exit", "guessed": guessed,
                        "since": iso(), "task": t["id"]}
        S.d["limit_history"].append({"hit_at": now(), "resets_at": reset, "type": rtype,
                                     "active_min": round(S.d.get("window_active_sec", 0.0) / 60, 1)})
        S.d["window_active_sec"] = 0.0
    fb = C.cfg["claude"].get("opus_limit_fallback_model")
    if fb and rtype in ("opus", "seven_day_opus"):
        st["model_override"], st["model_override_until"] = fb, reset
        with S.lock:
            S.d["limit"] = {}
        log_event("limit", f"Opus-only limit until {fmt_t(reset)}; continuing on {fb}", t["id"])
        notify("Opus limit: switched model", f"Continuing {t['id']} on {fb} until {fmt_t(reset)}.", "high")
        return now()
    hours = (until - now()) / 3600
    level = "urgent" if hours > float(lim["watchdog_max_wait_hours"]) or rtype in ("weekly", "seven_day", "credits_required") else "high"
    extra = (" This is longer than a normal 5-hour window: buy extra usage (`claude`, then /usage-credits) and run "
             "`autopilot resume-now`, or let it wait." if level == "urgent" else "")
    notify(f"Usage limit — paused until {fmt_t(until)}",
           f"{rtype} limit{' (reset time guessed)' if guessed else ''}; {t['id']} resumes the same session "
           f"automatically.{extra}", level, key=f"limitexit-{int(reset)}")
    log_event("limit", f"{rtype} limit; resuming after {fmt_t(until)}{' (guessed)' if guessed else ''}", t["id"])
    return until


def merge_main_into(path: Path) -> bool:
    """Bring a kept worktree up to date with main (runner-side, no agent tokens). False on conflict."""
    if contains_main(path) or not is_clean(path):
        return contains_main(path)
    r = git("merge", "--no-edit", C.cfg["project"]["main_branch"], cwd=path, env=runner_env())
    if r.returncode != 0:
        git("merge", "--abort", cwd=path)
        return False
    return True


def run_task(t: dict) -> str:
    st = S.t(t["id"])
    wd = C.cfg["watchdog"]
    mb = C.cfg["project"]["main_branch"]
    if not st.get("started_at"):
        st["started_at"] = iso()
    while True:
        if STOP.is_set() or STOP_NOW.is_set():
            st["status"] = "interrupted"
            return "stop"
        name = wt_name(t, st)
        path = wt_path(name)
        if not (path / ".git").exists() and branch_exists(branch_of(name)):
            if not ensure_worktree_from_branch(name):
                return fail(t, st, f"could not recreate worktree from {branch_of(name)} (refusing to overwrite unmerged branch)")
            log_event("recover", f"worktree directory was missing; recreated it from {branch_of(name)}", t["id"])
            if not st.get("session_id"):
                st["force_fresh"] = True
        elif st.get("session_id") and not path.exists():
            st["session_id"] = None  # nothing left to resume from: start the task over
            set_resume(st, "crash")
        if st.get("force_fresh") or not st.get("session_id"):
            mode = "fresh_in_wt" if path.exists() else "fresh"
            st["session_id"] = str(uuid.uuid4())
            st["force_fresh"] = False
            st["last_cost"] = 0.0
        else:
            mode = "resume"
        if path.exists():
            sync_inputs(path)
            if not merge_main_into(path):
                st.setdefault("resume_info", {})["main_moved"] = True
        main_before = git_out("rev-parse", mb)
        before = git_out("rev-parse", branch_of(name)) if branch_exists(branch_of(name)) else main_before
        prompt = build_prompt(t, st, mode)
        if isinstance(st.get("resume_info"), dict):
            st["resume_info"].pop("main_moved", None)
        S.save()
        outcome, detail, ctx = launch(t, st, mode, prompt)
        after = branch_exists(branch_of(name)) and git_out("rev-parse", branch_of(name))
        progressed = bool(after and after != before)
        log_event("result", f"{outcome}{(': ' + detail[:160]) if detail else ''}", t["id"])
        main_after = git_out("rev-parse", mb)
        if main_after != main_before:
            notify(f"{mb} moved during {t['id']}", f"{main_before[:7]} → {main_after[:7]} while the agent ran. "
                   "Fine if you committed it; if not, inspect `git log` before the next merge.", "high",
                   key=f"mainmoved-{main_after}")
        if outcome == "stop":
            st["status"] = "interrupted"
            set_resume(st, "crash", detail="the runner was stopped; uncommitted work, if any, was saved in a "
                                           "`wip(...)` commit on this branch")
            return "stop"
        if outcome == "limit":
            st["status"] = "waiting_limit"
            set_resume(st, "limit")
            until = record_limit(t, st, ctx, detail)
            S.save()
            if not wait_until(until, f"usage limit ({t['id']})"):
                st["status"] = "interrupted"
                return "stop"
            with S.lock:
                S.d["limit"] = {}
            st["status"] = "running"
            log_event("limit", "usage window reset; resuming the same session", t["id"])
            continue
        if outcome == "no_session":
            st["force_fresh"] = True
            set_resume(st, "crash", detail="the previous conversation could not be found")
            continue
        if outcome in ("crash", "stalled", "no_result", "worktree_error", "budget"):
            if outcome == "budget":
                st["wrapup_sent"] = True
                set_resume(st, "budget", detail=fmt_dur(st["active_sec"]))
            else:
                st["attempts"] += 1
                if outcome == "worktree_error":
                    # Never resume a session that ran outside its worktree: start a fresh one inside it.
                    if path.exists() or branch_exists(branch_of(name)):
                        st["force_fresh"] = True
                    else:
                        st["generation"] = st.get("generation", 1) + 1
                        st["session_id"] = None
                set_resume(st, {"stalled": "stalled", "no_result": "no_result"}.get(outcome, "crash"),
                           detail=(fmt_dur(float(wd["stall_minutes"]) * 60) if outcome == "stalled" else detail))
            st["no_progress"] = 0 if progressed else st.get("no_progress", 0) + 1
            if st["no_progress"] >= int(wd["max_no_progress_runs"]):
                if not st.get("fresh_used"):
                    st["fresh_used"], st["force_fresh"], st["no_progress"] = True, True, 0
                    log_event("recover", "no progress in recent runs; starting a fresh session in the same worktree", t["id"])
                else:
                    return fail(t, st, "no progress across repeated runs, even after a fresh session")
            if st["attempts"] >= int(wd["max_attempts"]):
                return fail(t, st, f"{st['attempts']} failed attempts (last: {outcome} {detail[:120]})")
            time.sleep(min(60.0, float(wd["retry_backoff_seconds"]) * max(1, st["attempts"])))
            continue
        if outcome == "budget_fail":
            return fail(t, st, f"ran {fmt_dur(st['active_sec'])}, over {wd['budget_fail_factor']}x its estimate")
        if outcome == "blocked":
            st["status"] = "blocked"
            st["note"] = detail or "no reason given"
            st["blocked_at"] = iso()
            log_event("blocked", st["note"], t["id"])
            notify(f"BLOCKED: {t['id']} {t['title']}", f"{st['note']}\nFix it, then: autopilot retry {t['id']}",
                   "urgent")
            return "blocked"
        if outcome == "agent_failed":
            return fail(t, st, "agent says: " + (detail or "no reason"))
        # ---- outcome == done: verify independently, then merge
        res = finish(t, st)
        if res in ("done", "stop", "failed"):
            return res
        # finish() asked for another agent round (resume_reason set)
        continue


def fail(t: dict, st: dict, why: str) -> str:
    st["status"] = "failed"
    st["note"] = why
    st["finished_at"] = iso()
    log_event("failed", why, t["id"])
    dependents = [x["id"] for x in C.tasks if t["id"] in x["depends_on"]]
    notify(f"FAILED: {t['id']} {t['title']}", f"{why}\nWaiting on it: {', '.join(dependents) or 'nothing'}.\n"
           f"Options: autopilot retry {t['id']} [--fresh] · autopilot cut {t['id']}", "urgent")
    S.save()
    return "failed"


def protected_changes(t: dict, path: Path) -> list[str]:
    """Files this task's branch changed that it must not change (catches shell edits the deny rules can't see)."""
    pc = C.cfg.get("protect") or {}
    mb = C.cfg["project"]["main_branch"]
    changed = [x.strip().replace("\\", "/") for x in git_out("diff", "--name-only", f"{mb}...HEAD", cwd=path).splitlines()
               if x.strip()]
    bad = []
    for f in changed:
        if any(fnmatch.fnmatch(f, pat) for pat in pc.get("paths", [])):
            bad.append(f)
            continue
        for fr in pc.get("frozen", []):
            if (fnmatch.fnmatch(f, fr["path"]) and t["id"] not in fr.get("tasks", [])
                    and git("cat-file", "-e", f"{mb}:{f}").returncode == 0):
                bad.append(f)
                break
    return bad


def finish(t: dict, st: dict) -> str:
    wd = C.cfg["watchdog"]
    name = wt_name(t, st)
    path, br = wt_path(name), branch_of(name)
    if not path.exists():
        set_resume(st, "crash", detail="the worktree disappeared")
        st["attempts"] += 1
        return "again"
    status = git_out("status", "--porcelain", cwd=path)
    if status:
        st["attempts"] += 1
        set_resume(st, "dirty", detail=tail(status, 15))
        return "again" if st["attempts"] < int(wd["max_attempts"]) else fail(t, st, "left uncommitted changes")
    if commits_ahead(br) == 0:
        st["attempts"] += 1
        set_resume(st, "nocommit")
        return "again" if st["attempts"] < int(wd["max_attempts"]) else fail(t, st, "reported DONE without commits")
    if not merge_main_into(path):
        set_resume(st, "merge_main")
        st["attempts"] += 1
        return "again" if st["attempts"] < int(wd["max_attempts"]) else fail(t, st, "could not merge main into its branch")
    bad = protected_changes(t, path)
    if bad:
        st["fix_rounds"] += 1
        log_event("gates", f"FAILED: branch changes protected files: {', '.join(bad[:6])}", t["id"])
        if st["fix_rounds"] > int(wd["max_gate_fix_rounds"]):
            return fail(t, st, "changed protected files: " + ", ".join(bad[:6]))
        set_resume(st, "gate", cmd="protected files check", code=1,
                   detail="This branch changes files that this task must not change:\n"
                          + "\n".join("  " + b for b in bad)
                          + "\nRestore each one with `git restore --source=main -- <file>` (or `git rm` a file you "
                            "added), commit, and propose any change you need in docs/DECISIONS.md instead.")
        return "again"
    st["status"] = "gating"
    log_event("gates", "running acceptance gates in the worktree", t["id"])
    ok, info = run_gates(list(C.cfg["gates"]["default"]) + list(t.get("gates", [])), path, t)
    if not ok:
        st["fix_rounds"] += 1
        log_event("gates", f"FAILED: {info['cmd']} (exit {info['code']})", t["id"])
        if st["fix_rounds"] > int(wd["max_gate_fix_rounds"]):
            return fail(t, st, f"gate still failing after {wd['max_gate_fix_rounds']} fix rounds: {info['cmd']}")
        set_resume(st, "gate", **info)
        return "again"
    while True:
        result, info = merge_into_main(t, st)
        if result != "wait_clean":
            break
        notify("Can't merge: main checkout not clean", f"{info['detail']}. Commit or stash it; the autopilot retries "
               "every minute.", "urgent", key="wait-clean", every_s=1800)
        st["status"] = "waiting_merge"
        if not wait_until(now() + 60, "clean main checkout"):
            return "stop"
    if result in ("conflict", "postmerge"):
        st["fix_rounds"] += 1
        if st["fix_rounds"] > int(wd["max_gate_fix_rounds"]):
            return fail(t, st, f"merge {result} not resolved: {info.get('detail', '')[:200]}")
        set_resume(st, result, **info)
        return "again"
    if result == "error":
        return fail(t, st, "merge commit failed: " + info.get("detail", ""))
    sha = info.get("sha") or git_out("rev-parse", "HEAD")
    st["merged_sha"] = sha
    pushed, err = push_main(t.get("tag", ""), t["title"])
    if not pushed:
        notify("Push failed", f"{t['id']} merged locally at {sha[:7]} but `git push` failed: {err[:300]}. "
               "Later merges will retry the push.", "urgent")
        st["note"] = "merged locally; push failed"
    elif t.get("deploy", True):
        enqueue_deploy(t, sha)
    if t.get("tag"):
        log_event("tag", f"tagged {t['tag']} at {sha[:7]}", t["id"])
    remove_worktree(name)
    st["status"] = "done"
    st["finished_at"] = iso()
    st["resume_reason"] = None
    log_event("done", f"merged {sha[:7]} · {len(st['runs'])} run(s) · {fmt_dur(st['active_sec'])} active", t["id"])
    nxt, _ = pick_next()
    notify(f"Done: {t['id']} {t['title']}", f"Merged {sha[:7]} in {fmt_dur(st['active_sec'])} "
           f"({effort_for(t)}). {'Tagged ' + t['tag'] + '. ' if t.get('tag') else ''}"
           f"Next: {nxt['id'] + ' ' + nxt['title'] if nxt else 'nothing ready'}. {progress_line()}",
           "high" if t.get("tag") else "info")
    S.save()
    return "done"


# ----------------------------------------------------------------------------- ETA + status
def calibration() -> tuple[float, int]:
    est = act = 0.0
    n = 0
    for t in C.tasks:
        st = S.t(t["id"]) if t["kind"] == "agent" else {}
        if t["kind"] == "agent" and st.get("status") == "done" and st.get("active_sec"):
            est += float(t["est_min"])
            act += st["active_sec"] / 60
            n += 1
    if n >= 2 and est > 0:
        return max(0.6, min(3.0, act / est)), n
    return float(C.cfg["status"]["default_calibration"]), n


def limit_model() -> tuple[float | None, float, bool]:
    """(active minutes per usage window, minutes waited per limit, assumed?). Until the first real limit, use the
    configured assumption so the ETA and the slack-based cuts aren't optimistic."""
    hist = S.d.get("limit_history", [])
    caps = sorted(h["active_min"] for h in hist if h.get("active_min", 0) > 5)
    waits = [
        (h["resets_at"] - h["hit_at"]) / 60
        for h in hist
        if h.get("resets_at")
        and not str(h.get("type") or "").startswith(("weekly", "seven_day"))
        and h.get("type") != "credits_required"
        and 0 < (h["resets_at"] - h["hit_at"]) / 60 <= 360
    ]
    stc = C.cfg["status"]
    if caps:
        cap, assumed = caps[len(caps) // 2], False
    else:
        cap = float(stc.get("assumed_window_work_min") or 0) or None
        assumed = cap is not None
    wait = sum(waits) / len(waits) if waits else float(stc.get("assumed_limit_wait_min") or 120)
    return cap, wait, assumed


def remaining_tasks() -> list[dict]:
    rem = [t for t in C.tasks if t["kind"] == "agent" and S.t(t["id"])["status"] not in TERMINAL]
    return sorted(rem, key=order_key)


def project_eta(exclude: set | None = None) -> dict:
    k, _ = calibration()
    cap, wait_min, assumed = limit_model()
    cursor = now()
    lim = S.d.get("limit") or {}
    if lim.get("active") and lim.get("until", 0) > cursor:
        cursor = lim["until"]
    used = S.d.get("window_active_sec", 0.0) / 60
    cur = S.d.get("current") or {}
    proj, work = {}, 0.0
    finished = {t["id"] for t in C.tasks if t["kind"] == "agent" and S.t(t["id"])["status"] in ("done", "cut")}
    pending = [t for t in remaining_tasks() if not (exclude and t["id"] in exclude) and S.t(t["id"])["status"] != "failed"]

    def deps_ok(t):  # human steps are assumed done on time; agent deps must be finished or projected
        return all(C.by_id[d]["kind"] == "human" or d in finished or d in proj for d in t["depends_on"])

    def earliest(t):  # not_before, plus soft inputs: humans by their due time, agent tasks when projected
        e = parse_when(t.get("not_before")) or 0.0
        wu = parse_when(t.get("wait_until")) or 9e12
        for h in t.get("wait_for", []):
            if S.t(h)["status"] in ("done", "cut") or h in finished:
                continue
            ht = C.by_id[h]
            if ht["kind"] == "human":
                e = max(e, min(wu, parse_when(ht.get("due")) or wu))
            else:
                e = max(e, min(proj.get(h, 9e12), wu))
        return e

    while pending:
        ready = [t for t in pending if deps_ok(t) and earliest(t) <= cursor]
        if not ready:
            later = [earliest(t) for t in pending if deps_ok(t)]
            later = [x for x in later if x < 9e12]
            if not later:
                break  # the rest depend on failed tasks
            cursor = max(cursor, min(later))
            continue
        t = ready[0]
        pending.remove(t)
        st = S.t(t["id"])
        need = max(float(t["est_min"]) * k - st.get("active_sec", 0.0) / 60, float(t["est_min"]) * k * 0.15)
        if cur.get("task") == t["id"] and cur.get("started"):
            ran = (now() - parse_when(cur["started"])) / 60
            need = max(need - ran, float(t["est_min"]) * k * 0.1)
        work += need
        if cap:
            while need > 0:
                avail = cap - used
                if avail <= 0.5:
                    cursor += wait_min * 60
                    used = 0.0
                    continue
                use = min(avail, need)
                cursor += use * 60
                need -= use
                used += use
        else:
            cursor += need * 60
        proj[t["id"]] = cursor
    return {"finish": cursor, "per_task": proj, "work_min": work, "k": k, "cap": cap, "wait": wait_min,
            "assumed": assumed}


def progress_line() -> str:
    agents = [t for t in C.tasks if t["kind"] == "agent"]
    done = [t for t in agents if S.t(t["id"])["status"] == "done"]
    live = [t for t in agents if S.t(t["id"])["status"] != "cut"]
    w_all = sum(float(t["est_min"]) for t in live) or 1
    w_done = sum(float(t["est_min"]) for t in done)
    e = project_eta()
    return f"{len(done)}/{len(live)} tasks, {int(100 * w_done / w_all)}% of work; ETA {fmt_t(e['finish'])}"


def render_status() -> str:
    with S.lock:
        e = project_eta()
        k, n_cal = calibration()
        cur = S.d.get("current")
        lim = S.d.get("limit") or {}
        lines = [f"# {C.cfg['project']['name']} — autopilot status", "",
                 f"_Updated {fmt_t(now())} · runner pid {os.getpid()} · v{VERSION}_", ""]
        if lim.get("active"):
            lines.append(f"**State: PAUSED for a {lim.get('type', 'usage')} limit until {fmt_t(lim.get('until'))}** "
                         f"({lim.get('source', '')}{', reset time guessed' if lim.get('guessed') else ''}).")
        elif cur:
            t = C.by_id.get(cur["task"], {})
            st = S.t(cur["task"])
            ran = now() - (parse_when(cur["started"]) or now())
            lines.append(f"**State: RUNNING {cur['task']} — {t.get('title', '')}** · {cur['model']} · effort "
                         f"{cur['effort']} · run {cur['run']} ({cur['mode']}) · {fmt_dur(ran + st.get('active_sec', 0))} "
                         f"of ~{t.get('est_min')}m est")
            lines.append(f"Last activity: `{cur.get('last_activity', '')}` ({fmt_dur(now() - (parse_when(cur.get('last_activity_at')) or now()))} ago)")
        else:
            lines.append("**State: idle / between tasks**")
        lines.append("")
        agents = [t for t in C.tasks if t["kind"] == "agent"]
        live = [t for t in agents if S.t(t["id"])["status"] != "cut"]
        done = [t for t in live if S.t(t["id"])["status"] == "done"]
        w_all = sum(float(t["est_min"]) for t in live) or 1
        w_done = sum(float(t["est_min"]) for t in done)
        tot = S.d["totals"]
        lines += [f"Progress: **{len(done)}/{len(live)} agent tasks · {int(100 * w_done / w_all)}% of estimated work** · "
                  f"active {fmt_dur(tot['active_sec'])} · waited on limits {fmt_dur(tot['limit_wait_sec'])}"
                  + (f" · API-equivalent cost ${tot.get('cost_usd', 0):.2f}" if tot.get("cost_usd") else ""),
                  f"ETA all remaining work: **{fmt_t(e['finish'])}** (≈{fmt_dur(e['work_min'] * 60)} of agent work; "
                  f"speed factor {k:.2f}× estimates{' from ' + str(n_cal) + ' tasks' if n_cal >= 2 else ' (default until 2 tasks finish)'}; "
                  + (f"usage window ≈{int(e['cap'])} active min, waits ≈{int(e['wait'])} min"
                     + (", assumed until the first real limit)" if e.get("assumed") else ", from real limits)")
                     if e["cap"] else "no usage limits projected)"),
                  ""]
        usage = S.d.get("usage") or {}
        if usage:
            parts = []
            for kind, u in usage.items():
                if u.get("utilization") is not None:
                    parts.append(f"{kind} {int(float(u['utilization']) * 100)}% (resets {fmt_t(u.get('resets_at'))})")
            if parts:
                lines += ["Usage: " + " · ".join(parts), ""]
        gates = C.cfg.get("gate") or []
        if gates:
            lines += ["## Gates", "", "| Gate | Due | Projected | Status |", "|---|---|---|---|"]
            for g in gates:
                due = parse_when(g.get("due"))
                ids = g.get("tasks", [])
                sts = [S.t(i)["status"] for i in ids if i in C.by_id]
                if all(s in ("done", "cut") for s in sts):
                    fin = max((parse_when(S.t(i).get("finished_at")) or 0) for i in ids)
                    status, projtxt = "DONE", fmt_t(fin) if fin else "done"
                else:
                    pf = max((e["per_task"].get(i, 0) for i in ids), default=0)
                    blockers = [i for i in ids if S.t(i)["status"] in ("blocked", "failed")]
                    humans = [d for i in ids for d in C.by_id[i]["depends_on"] if C.by_id[d]["kind"] == "human" and S.t(d)["status"] != "done"]
                    if blockers:
                        status = "BLOCKED by " + ", ".join(blockers)
                    elif due and pf > due:
                        status = f"AT RISK ({fmt_dur(pf - due)} late)"
                    else:
                        status = f"on track (+{fmt_dur(due - pf)})" if due else "on track"
                    if humans:
                        status += " · needs " + ", ".join(sorted(set(humans)))
                    projtxt = fmt_t(pf)
                lines.append(f"| {g['name']} | {fmt_t(due)} | {projtxt} | {status} |")
            lines.append("")
        hum = [t for t in C.tasks if t["kind"] == "human" and S.t(t["id"])["status"] != "done"]
        if hum:
            lines += ["## Waiting on you", ""]
            for t in sorted(hum, key=lambda x: parse_when(x.get("due")) or 9e12):
                blocks = [x["id"] for x in C.tasks if t["id"] in x["depends_on"] + x.get("wait_for", []) and S.t(x["id"])["status"] not in TERMINAL]
                chk = S.t(t["id"]).get("check", "")
                how = "auto-detected" if (t.get("check_env") or t.get("check_file") or t.get("check_url")) else f"`autopilot done {t['id']}`"
                lines.append(f"- **{t['id']}** {t['title']} — due {fmt_t(parse_when(t.get('due')))}"
                             + (f" · blocks {', '.join(blocks)}" if blocks else "") + f" · {how}"
                             + (f" ({chk})" if chk and chk != "manual" else ""))
            lines.append("")
        lines += ["## Tasks", "", "| Task | Title | Cx → effort | Status | Est | Active | Runs | Note |",
                  "|---|---|---|---|---|---|---|---|"]
        _, reasons = pick_next()
        rmap = dict(reasons)
        for t in agents:
            st = S.t(t["id"])
            note = st.get("note") or rmap.get(t["id"], "")
            if st["status"] == "pending" and t["id"] in e["per_task"]:
                note = (note + " · " if note else "") + f"proj. {fmt_t(e['per_task'][t['id']])}"
            lines.append(f"| {t['id']} | {t['title']} | {t['complexity']} → {effort_for(t)} | {st['status']} | "
                         f"{t['est_min']}m | {fmt_dur(st.get('active_sec', 0))} | {len(st.get('runs', []))} | {note[:90]} |")
        lines.append("")
        dep = [d for d in S.d.get("deploys", [])][-3:]
        if dep:
            lines += ["## Deploys", ""] + [f"- {d['task']} {d['sha'][:7]}: {d['status']}" for d in dep] + [""]
        lines += ["## Recent events", ""] + [f"- {ev['t'][11:16]}Z {ev['kind']} {ev.get('task') or ''} {ev['msg'][:140]}"
                                            for ev in S.d["events"][-12:]]
        text = "\n".join(lines) + "\n"
    atomic_write(C.sd / "STATUS.md", text)
    atomic_write(C.sd / "status.json", json.dumps({"updated": iso(), "eta": iso(e["finish"]), "progress": progress_line(),
                                                    "current": S.d.get("current"), "limit": S.d.get("limit")}, default=str))
    return text


def status_loop() -> None:
    while not SHUTDOWN.is_set():
        try:
            check_stop_files()
            render_status()
        except Exception as e:  # pragma: no cover
            log_event("warn", f"status: {e}")
        SHUTDOWN.wait(float(C.cfg["status"]["refresh_seconds"]))


# ----------------------------------------------------------------------------- lifecycle
LOCK = None


def acquire_lock() -> None:
    global LOCK
    p = C.sd / "runner.lock"
    if p.exists():
        try:
            info = json.loads(p.read_text())
            if pid_alive(info.get("pid")) and info.get("pid") != os.getpid():
                raise SystemExit(f"Another autopilot is running (pid {info['pid']}, since {info.get('since')}). "
                                 "Use `autopilot stop` first.")
        except (ValueError, OSError):
            pass
    atomic_write(p, json.dumps({"pid": os.getpid(), "since": iso()}))
    LOCK = p


def release_lock() -> None:
    if LOCK and LOCK.exists():
        try:
            if json.loads(LOCK.read_text()).get("pid") == os.getpid():
                LOCK.unlink()
        except Exception:
            pass


def proc_name(pid) -> str:
    try:
        if IS_WIN:
            r = run(["tasklist", "/FI", f"PID eq {int(pid)}", "/FO", "CSV", "/NH"], timeout=20)
            m = re.match(r'"([^"]+)"', r.stdout.strip())
            return m.group(1).lower() if m else ""
        p = Path(f"/proc/{int(pid)}/cmdline")
        if p.exists():
            return p.read_bytes().replace(b"\0", b" ").decode(errors="replace").lower()
        return run(["ps", "-p", str(int(pid)), "-o", "command="], timeout=20).stdout.strip().lower()
    except Exception:
        return ""


def reconcile() -> None:
    cur = S.d.get("current")
    if cur and pid_alive(cur.get("pid")):
        name = proc_name(cur["pid"])
        try:
            mine = Path(claude_prefix()[-1]).stem.lower()
        except SystemExit:
            mine = "claude"
        if any(k in name for k in ("claude", "node", "bun", mine)):
            log_event("recover", f"killing leftover agent process {cur['pid']} ({name[:40]}) from an earlier runner",
                      cur.get("task"))
            kill_tree(cur["pid"])
        else:
            log_event("recover", f"pid {cur['pid']} is now '{name[:40]}', not an agent; leaving it alone")
    S.d["current"] = None
    for tid, st in S.d["tasks"].items():
        if st.get("status") in ("running", "gating", "waiting_merge"):
            st["status"] = "interrupted"
            st.setdefault("resume_reason", "crash")
            st["resume_info"] = {"detail": "the runner stopped while this task was running"}
    lim = S.d.get("limit") or {}
    if lim.get("source", "").startswith("in-process"):
        S.d["limit"] = {}
    git("worktree", "prune")
    cleanup(all_=False, quiet=True, park=False)
    for f in ("STOP", "STOP_NOW", "WAKE"):
        (C.sd / f).unlink(missing_ok=True)


def park_worktree(t: dict, name: str) -> bool:
    """Save an unfinished task's worktree on its branch (a WIP commit if needed) and remove the folder.

    The branch keeps every commit; the runner re-creates the folder from it before the task resumes."""
    p = wt_path(name)
    if not p.exists():
        return True
    if not is_clean(p):
        git("add", "-A", cwd=p, env=runner_env())
        r = git("commit", "--no-verify", "-m", f"wip({t['id']}): saved by the autopilot on exit", cwd=p, env=runner_env())
        if r.returncode != 0:
            log_event("warn", f"couldn't save uncommitted work in {p}, so the folder stays: {tail(r.stderr or r.stdout, 2)}",
                      t["id"])
            return False
    return remove_worktree(name, delete_branch=False)


def cleanup(all_: bool = False, quiet: bool = False, park: bool = True) -> None:
    """Finished tasks: remove the worktree and its branch. Unfinished tasks: save work on the branch and remove the
    folder (park=False keeps the folder). all_: also delete unfinished branches that hold no commits and no
    uncommitted work. Worktrees the autopilot didn't create are never touched."""
    cur = S.d.get("current") or {}
    busy = cur.get("task") if cur.get("pid") and pid_alive(cur.get("pid")) else None
    for t in C.tasks:
        if t["kind"] != "agent" or t["id"] == busy:
            continue
        st = S.t(t["id"])
        for g in range(1, st.get("generation", 1) + 1):
            name = wt_name(t, {**st, "generation": g})
            p, br = wt_path(name), branch_of(name)
            if not (p.exists() or branch_exists(br)):
                continue
            stale_gen = g < st.get("generation", 1)
            finished = st["status"] in ("done", "cut")
            empty = (not branch_exists(br) or commits_ahead(br) == 0) and (not p.exists() or is_clean(p))
            if finished or ((stale_gen or all_) and empty):
                if remove_worktree(name, delete_branch=True) and not quiet:
                    log_event("cleanup", f"removed worktree {name}", t["id"])
            elif park and p.exists():
                if park_worktree(t, name) and not quiet:
                    log_event("cleanup", f"saved {name} on {br} and removed its folder (re-created on resume)", t["id"])
            elif not quiet and p.exists():
                log_event("cleanup", f"kept {p} (unfinished; resumes later)", t["id"])
    git("worktree", "prune")


def on_signal(signum, frame):  # noqa: ARG001
    if STOP_NOW.is_set():
        print("\nSecond interrupt: exiting immediately.", flush=True)
        os._exit(130)
    print("\nStopping: interrupting the current run (Ctrl+C again to force)…", flush=True)
    STOP_NOW.set()
    STOP.set()


def cmd_run(args) -> int:
    global S
    acquire_lock()
    S = State(C.sd / "state.json")
    for sig in ("SIGINT", "SIGTERM", "SIGBREAK"):
        if hasattr(signal, sig):
            try:
                signal.signal(getattr(signal, sig), on_signal)
            except (ValueError, OSError):
                pass
    keep_awake(True)
    load_envfile()
    reconcile()
    threading.Thread(target=status_loop, daemon=True).start()
    threading.Thread(target=deploy_monitor, daemon=True).start()
    log_event("start", f"autopilot v{VERSION} · {len([t for t in C.tasks if t['kind'] == 'agent'])} agent tasks · "
                       f"repo {C.repo}")
    notify("Autopilot started", progress_line(), "info")
    reason = "finished"
    idle_since = None
    try:
        while True:
            check_stop_files()
            if STOP.is_set():
                reason = "stopped"
                break
            try:
                load_tasks(strict=True)
            except (SystemExit, Exception) as e:  # keep running on a half-edited tasks.toml
                log_event("warn", f"tasks.toml can't be used right now, keeping the previous plan: {e}")
            process_inbox()
            refresh_humans()
            auto_cuts()
            human_reminders()
            lim = S.d.get("limit") or {}
            if lim.get("active") and lim.get("until", 0) > now():
                if not wait_until(lim["until"], "usage limit"):
                    reason = "stopped"
                    break
                S.d["limit"] = {}
                continue
            if args.only:
                todo = [C.by_id[i] for i in args.only.split(",") if i in C.by_id]
                todo = [t for t in todo if S.t(t["id"])["status"] not in TERMINAL | {"blocked"}]
                t = todo[0] if todo and dep_state(todo[0])[0] else None
                if not todo:
                    break
            else:
                t, reasons = pick_next()
            if t is None:
                agents = [x for x in C.tasks if x["kind"] == "agent"]
                if all(S.t(x["id"])["status"] in TERMINAL for x in agents):
                    reason = "all tasks finished"
                    break
                freeze = parse_when(C.cfg["project"].get("freeze_at"))
                if freeze and now() > freeze and not args.after_freeze:
                    left = [x["id"] for x in agents if S.t(x["id"])["status"] not in TERMINAL]
                    notify("Feature freeze reached", "Not started or unfinished: " + (", ".join(left) or "none")
                           + ". Add hotfix = true to a task (or run with --after-freeze) to keep building.", "urgent")
                    reason = "feature freeze reached"
                    break
                if args.exit_when_idle:
                    reason = "idle"
                    break
                if idle_since is None:
                    idle_since = now()
                    _, reasons = pick_next()
                    log_event("idle", "nothing runnable: " + "; ".join(f"{i}: {w}" for i, w in reasons[:6]))
                waiting_h = sorted({w.split()[1] for _, w in reasons if w.startswith("needs H")})
                if waiting_h:
                    notify("Waiting on you", "The autopilot has nothing else to do until you finish: "
                           + ", ".join(f"{h} ({C.by_id[h]['title']})" for h in waiting_h),
                           "urgent", key="idle-human-" + ",".join(waiting_h), every_s=3600)
                blocked = [x["id"] for x in agents if S.t(x["id"])["status"] in ("blocked", "failed")]
                if blocked and not waiting_h:
                    notify("Stuck", f"Remaining work depends on blocked/failed tasks: {', '.join(blocked)}.",
                           "urgent", key="stuck-" + ",".join(blocked), every_s=3600)
                if not wait_until(now() + 60, "idle"):
                    reason = "stopped"
                    break
                continue
            idle_since = None
            r = run_task(t)
            S.save()
            if r == "stop":
                reason = "stopped"
                break
            if args.once:
                reason = "--once"
                break
    except Exception as e:
        reason = f"crashed: {e}"
        log_event("error", traceback.format_exc())
        notify("Autopilot crashed", f"{e}. Re-run `autopilot run` to resume.", "urgent")
        raise
    finally:
        if reason in ("all tasks finished", "feature freeze reached", "idle") and not STOP_NOW.is_set():
            deadline = now() + (float(C.cfg["deploy"]["timeout_minutes"]) * 60 if reason != "idle" else 90)
            while now() < deadline and any(d["status"] == "pending" for d in S.d.get("deploys", [])) \
                    and env_get(C.cfg["deploy"]["base_url_env"]):
                log_event("deploy", "waiting for the last deploy to go live before exiting")
                time.sleep(10)
        SHUTDOWN.set()
        cleanup(all_=args.clean_all_on_exit, park=not args.keep_worktrees)
        render_status()
        S.save()
        keep_awake(False)
        release_lock()
        log_event("exit", f"autopilot exiting: {reason}")
        if reason != "idle":
            notify(f"Autopilot {reason}", progress_line(), "high" if reason == "all tasks finished" else "info")
    return 0


# ----------------------------------------------------------------------------- other commands
def cmd_status(args) -> int:
    global S
    S = State(C.sd / "state.json")
    load_envfile()
    p = C.sd / "STATUS.md"
    if runner_alive() and p.exists() and not args.render:
        print(p.read_text(encoding="utf-8"))  # the runner refreshes it every few seconds
    else:
        print(render_status())
    return 0


def cmd_watch(args) -> int:
    global S
    try:
        while True:
            S = State(C.sd / "state.json")
            os.system("cls" if IS_WIN else "clear")
            p = C.sd / "STATUS.md"
            print(p.read_text(encoding="utf-8") if p.exists() else render_status())
            cur = S.d.get("current")
            if cur:
                logs = sorted((C.sd / "logs").glob(f"{cur['task']}-r*.jsonl"))
                if logs:
                    print("--- live tool calls ---")
                    acts = []
                    for line in logs[-1].read_text(encoding="utf-8", errors="replace").splitlines()[-400:]:
                        try:
                            ev = json.loads(line)
                        except ValueError:
                            continue
                        for c in (ev.get("message") or {}).get("content") or []:
                            if c.get("type") == "tool_use":
                                acts.append(describe_tool(c.get("name", ""), c.get("input") or {}))
                    print("\n".join(acts[-12:]))
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0


def runner_alive() -> bool:
    p = C.sd / "runner.lock"
    if not p.exists():
        return False
    try:
        return pid_alive(json.loads(p.read_text()).get("pid"))
    except (ValueError, OSError):
        return False


def apply_command(c: dict) -> str:
    """State changes requested from the CLI. Applied by the running runner (via the inbox) or directly."""
    op, tid = c["op"], c.get("id", "")
    t = C.by_id.get(tid)
    if not t:
        return f"unknown task {tid}"
    st = S.t(tid)
    if op == "done":
        if t["kind"] != "human":
            return f"{tid} is not a human task"
        st["status"], st["done_at"] = "done", iso()
        return f"marked {tid} done: {t['title']}"
    if op == "undone":
        st["status"] = "open" if t["kind"] == "human" else "pending"
        return f"reopened {tid}"
    if op == "cut":
        st["status"], st["note"] = "cut", f"cut by hand {fmt_t(now())}"
        return f"cut {tid}"
    if op == "uncut":
        st["status"] = "interrupted" if st.get("session_id") else "pending"
        st["note"] = ""
        return f"restored {tid}"
    if op == "retry":
        if t["kind"] != "agent":
            return f"{tid} is not an agent task"
        if (S.d.get("current") or {}).get("task") == tid:
            return f"{tid} is running right now"
        st.update(attempts=0, fix_rounds=0, no_progress=0, fresh_used=False, wrapup_sent=False,
                  warned_budget=False, note="")
        if c.get("fresh"):
            remove_worktree(wt_name(t, st), delete_branch=True)
            st["generation"] = st.get("generation", 1) + 1
            st.update(status="pending", session_id=None, active_sec=0.0, resume_reason=None, runs=st.get("runs", []))
            return f"{tid} will start over in a new worktree"
        st["status"] = "interrupted" if st.get("session_id") else "pending"
        set_resume(st, "retry", detail=c.get("note", ""))
        return f"{tid} will resume its session" + (f" with your note: {c['note']}" if c.get("note") else "")
    return f"unknown command {op}"


def process_inbox() -> None:
    box = C.sd / "inbox"
    if not box.exists():
        return
    for f in sorted(box.glob("*.json")):
        try:
            msg = apply_command(json.loads(f.read_text(encoding="utf-8")))
            log_event("command", msg)
        except Exception as e:
            log_event("warn", f"bad inbox command {f.name}: {e}")
        f.unlink(missing_ok=True)
    S.save()


def submit(c: dict) -> int:
    global S
    if runner_alive():
        box = C.sd / "inbox"
        box.mkdir(exist_ok=True)
        atomic_write(box / f"{time.time_ns()}.json", json.dumps(c))
        print(f"Queued '{c['op']} {c.get('id', '')}' for the running autopilot (applied within a few seconds).")
        return 0
    S = State(C.sd / "state.json")
    print(apply_command(c))
    S.save()
    return 0


def cmd_done(args) -> int:
    return submit({"op": "done", "id": args.id})


def cmd_undone(args) -> int:
    return submit({"op": "undone", "id": args.id})


def cmd_retry(args) -> int:
    return submit({"op": "retry", "id": args.id, "fresh": args.fresh, "note": args.note})


def cmd_cut(args) -> int:
    return submit({"op": "cut", "id": args.id})


def cmd_uncut(args) -> int:
    return submit({"op": "uncut", "id": args.id})


def cmd_stop(args) -> int:
    (C.sd / ("STOP_NOW" if args.now else "STOP")).write_text(iso())
    print("Asked the autopilot to stop " + ("now (the current run is interrupted and resumes next start)."
                                             if args.now else "after the current task."))
    return 0


def cmd_resume_now(args) -> int:
    global S
    if runner_alive():
        (C.sd / "WAKE").write_text(iso())
        print("Woke the autopilot: it retries now (if the limit hasn't reset, it pauses again).")
    else:
        S = State(C.sd / "state.json")
        S.d["limit"] = {}
        S.save()
        print("Cleared the recorded usage-limit pause; `autopilot run` starts right away.")
    return 0


def cmd_cleanup(args) -> int:
    global S
    S = State(C.sd / "state.json")
    if runner_alive():
        raise SystemExit("The autopilot is running; stop it first (`autopilot stop --now`).")
    cleanup(all_=args.all)
    print(git_out("worktree", "list"))
    return 0


def cmd_print_cmd(args) -> int:
    global S
    S = State(C.sd / "state.json")
    for tid in ([t["id"] for t in C.tasks if t["kind"] == "agent"] if args.id == "all" else [args.id]):
        t = C.by_id[tid]
        st = S.t(tid)
        sid = st.get("session_id") or "<new-uuid>"
        mode = "resume" if st.get("session_id") else "fresh"
        cmd = build_cmd(t, st, mode, sid, C.cfg["claude"]["model"], effort_for(t))
        print(f"\n# {tid} {t['title']} ({t['complexity']} → {effort_for(t)}); prompt on stdin:")
        print(" ".join(shlex.quote(c) if not IS_WIN else (f'"{c}"' if " " in c else c) for c in cmd))
        if args.prompt:
            print("\n" + build_prompt(t, st, mode))
    return 0


def cmd_notify_test(args) -> int:
    global S
    S = State(C.sd / "state.json")
    load_envfile()
    if not env_get(C.cfg["notify"]["url_env"]):
        print(f"Set {C.cfg['notify']['url_env']} in .env (e.g. https://ntfy.sh/called-it-<random>) first.")
        return 1
    notify("Test notification", "If you see this on your phone, notifications work.", "high")
    print("Sent.")
    return 0


def cmd_init(args) -> int:
    venv = C.repo / C.cfg["python"]["venv"]
    if not venv.exists() and not args.no_venv:
        print(f"Creating {venv} …")
        run([sys.executable, "-m", "venv", str(venv)], check=True, timeout=600)
    py = interpreter()
    if not args.no_venv:
        run([py, "-m", "pip", "install", "--disable-pip-version-check", "-q", "--upgrade", "pip", "tzdata"], timeout=600)
    env_ex, env = C.repo / ".env.example", C.repo / ".env"
    if not env.exists() and env_ex.exists():
        text = env_ex.read_text(encoding="utf-8")
        text = re.sub(r"^ADMIN_TOKEN=.*$", "ADMIN_TOKEN=" + secrets.token_urlsafe(32), text, flags=re.M)
        text = re.sub(r"^PHONE_HASH_SALT=.*$", "PHONE_HASH_SALT=" + secrets.token_urlsafe(32), text, flags=re.M)
        topic = "called-it-" + secrets.token_hex(6)
        text = re.sub(r"^AUTOPILOT_NOTIFY_URL=.*$", f"AUTOPILOT_NOTIFY_URL=https://ntfy.sh/{topic}", text, flags=re.M)
        env.write_text(text, encoding="utf-8")
        print(f"Wrote .env (random ADMIN_TOKEN and PHONE_HASH_SALT; ntfy topic {topic}: subscribe to it in the ntfy app).")
    common = git_out("rev-parse", "--git-common-dir")
    if common:
        hook = (C.repo / common if not os.path.isabs(common) else Path(common)) / "hooks" / "pre-push"
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text("#!/bin/sh\n# Installed by the autopilot: agent sessions may not push; the runner does.\n"
                        "if [ -n \"$AUTOPILOT_AGENT\" ]; then\n"
                        "  echo \"autopilot: pushes are done by the runner, not by agent sessions (task $AUTOPILOT_TASK).\" >&2\n"
                        "  exit 1\nfi\nexit 0\n", encoding="utf-8", newline="\n")
        try:
            hook.chmod(0o755)
        except OSError:
            pass
        print(f"Installed pre-push guard at {hook}")
    gi = C.repo / ".gitignore"
    need = [".claude/worktrees/", ".claude/settings.local.json", ".autopilot/", ".env", ".venv/"]
    have = gi.read_text(encoding="utf-8").splitlines() if gi.exists() else []
    add = [n for n in need if n not in have]
    if add:
        gi.write_text("\n".join(have + add) + "\n", encoding="utf-8")
        print("Added to .gitignore: " + ", ".join(add))
    print("\nNext: fill .env, then `" + Path(py).name + " autopilot/autopilot.py doctor`.")
    return 0


def cmd_doctor(args) -> int:
    global S
    S = State(C.sd / "state.json")
    load_envfile()
    bad = warn = 0

    def ok(m):
        print("  ok    " + m)

    def w(m):
        nonlocal warn
        warn += 1
        print("  WARN  " + m)

    def b(m):
        nonlocal bad
        bad += 1
        print("  FAIL  " + m)

    print(f"autopilot v{VERSION} doctor — repo {C.repo}")
    print("Python / git")
    (ok if sys.version_info >= (3, 11) else b)(f"python {platform.python_version()} ({sys.executable})")
    gv = run(["git", "--version"]).stdout.strip()
    (ok if gv else b)(gv or "git not found")
    if git("rev-parse", "--is-inside-work-tree").returncode != 0:
        b("not a git repository")
    else:
        br = git_out("rev-parse", "--abbrev-ref", "HEAD")
        (ok if br == C.cfg["project"]["main_branch"] else b)(f"main checkout on branch '{br}'")
        rem = git_out("remote", "get-url", C.cfg["project"]["remote"])
        (ok if rem else b)(f"remote {C.cfg['project']['remote']}: {rem or 'missing'}")
        dirty = git_out("status", "--porcelain", "--untracked-files=no")
        (ok if not dirty else w)("tracked files clean" if not dirty else "uncommitted changes: commit the kit first")
        ign = git("check-ignore", "-q", ".claude/worktrees/x").returncode == 0
        (ok if ign else b)(".claude/worktrees/ is gitignored" if ign else "add .claude/worktrees/ to .gitignore (run init)")
        common = git_out("rev-parse", "--git-common-dir")
        hook = (C.repo / common / "hooks" / "pre-push") if common else None
        (ok if hook and hook.exists() else w)("pre-push guard installed" if hook and hook.exists() else "pre-push guard missing (run init)")
    print("Claude Code")
    try:
        pref = claude_prefix()
        r = run(pref + ["--version"], timeout=60)
        v = ver_tuple(r.stdout)
        if v >= CLAUDE_RECOMMENDED:
            ok(f"claude {r.stdout.strip()}")
        elif v >= CLAUDE_MIN:
            w(f"claude {r.stdout.strip()} works, but usage limits make it exit and the runner waits them out; "
              f"{'.'.join(map(str, CLAUDE_RECOMMENDED))}+ waits in-session instead (run `claude update`)")
        else:
            b(f"claude {r.stdout.strip() or '?'} is too old; need {'.'.join(map(str, CLAUDE_MIN))}+ (run `claude update`)")
        h = run(pref + ["--help"], timeout=60).stdout
        for flag in ("--worktree", "--permission-mode", "--permission-prompts", "--autocompact", "--effort",
                     "--strict-mcp-config", "--tools", "--session-id", "--settings"):
            if flag not in h:
                w(f"`claude --help` doesn't list {flag}")
        if IS_WIN and pref[0].lower() == "cmd":
            w("claude resolves to a .cmd shim; the native installer (claude.exe) is more robust for headless runs")
    except SystemExit as e:
        b(str(e))
    for k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_EFFORT_LEVEL", "CLAUDE_CODE_AUTO_COMPACT_WINDOW", "ANTHROPIC_BASE_URL",
              "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_DISABLE_1M_CONTEXT"):
        if os.environ.get(k):
            (w if k != "CLAUDE_CODE_DISABLE_1M_CONTEXT" else b)(
                f"{k} is set in your environment" + (" (the runner removes it for agent runs)" if k in (
                    "ANTHROPIC_API_KEY", "CLAUDE_CODE_EFFORT_LEVEL", "CLAUDE_CODE_AUTO_COMPACT_WINDOW") else
                    " (caps the window at 200K, so --autocompact 700k can't apply)" if "1M" in k else ""))
    us = Path.home() / ".claude" / "settings.json"
    if us.exists():
        try:
            j = json.loads(us.read_text(encoding="utf-8"))
            if j.get("maxEffortLevel") and j["maxEffortLevel"] != "max":
                w(f"~/.claude/settings.json maxEffortLevel={j['maxEffortLevel']} caps the 'max' tasks")
            for k in ("CLAUDE_CODE_EFFORT_LEVEL", "ANTHROPIC_API_KEY", "CLAUDE_CODE_DISABLE_1M_CONTEXT"):
                if (j.get("env") or {}).get(k):
                    w(f"~/.claude/settings.json env sets {k}; the runner's --settings env overrides effort, check the rest")
            if j.get("apiKeyHelper"):
                w("~/.claude/settings.json has apiKeyHelper: runs may bill an API key instead of your subscription")
            if (j.get("permissions") or {}).get("disableAutoMode"):
                b("auto mode is disabled in your settings (permissions.disableAutoMode)")
            ok("~/.claude/settings.json read")
        except ValueError:
            w("~/.claude/settings.json is not valid JSON")
    if IS_WIN:
        print("Windows")
        bash = os.environ.get("CLAUDE_CODE_GIT_BASH_PATH") or shutil.which("bash")
        (ok if bash else b)(f"Git Bash: {bash or 'not found (install Git for Windows)'}")
        (ok if shutil.which("pwsh") else w)("PowerShell 7 (pwsh) " + ("found" if shutil.which("pwsh") else "not found; Windows PowerShell 5.1 is used"))
        print("        Plug in the charger and set 'When I close the lid' to 'Do nothing' (on AC). The runner keeps the PC awake.")
    print("Project")
    venv = C.repo / C.cfg["python"]["venv"]
    (ok if venv.exists() else w)(f"venv {venv} " + ("exists" if venv.exists() else "missing (run init)"))
    problems = load_tasks(strict=False)
    (ok if not problems else b)("tasks.toml valid" if not problems else "tasks.toml: " + "; ".join(problems))
    for t in C.tasks:
        if t["kind"] == "agent":
            miss = [k for k in t["requires_env"] if not env_get(k)]
            if miss:
                w(f"{t['id']} will wait for .env {', '.join(miss)}")
    (ok if env_get(C.cfg['notify']['url_env']) else w)(
        "notifications configured (run `autopilot notify-test`)" if env_get(C.cfg['notify']['url_env'])
        else f"{C.cfg['notify']['url_env']} not set: no phone updates")
    (ok if env_get(C.cfg['deploy']['base_url_env']) else w)(
        f"{C.cfg['deploy']['base_url_env']} set" if env_get(C.cfg['deploy']['base_url_env'])
        else f"{C.cfg['deploy']['base_url_env']} not set yet: deploys are queued and verified once you add it")
    print("Routing")
    for c in ("low", "medium", "high"):
        n = sum(1 for t in C.tasks if t["kind"] == "agent" and t["complexity"] == c)
        print(f"        {c:<6} → {C.cfg['claude']['model']} --effort {C.cfg['claude']['effort'][c]}  ({n} tasks)")
    if args.probe:
        print("Probe (one tiny real request on your subscription with the routed flags)")
        cc = C.cfg["claude"]
        probe_effort = cc["effort"].get("high", "max")
        pcmd = claude_prefix() + [
            "-p", "Reply with exactly: ok",
            "--model", cc["model"], "--effort", probe_effort,
            "--permission-mode", cc["permission_mode"],
            "--max-turns", "1", "--tools", "",
            "--output-format", "json",
        ]
        if cc.get("permission_prompts"):
            pcmd += ["--permission-prompts", cc["permission_prompts"]]
        if cc.get("strict_mcp_config", True):
            pcmd += ["--strict-mcp-config"]
        if cc.get("autocompact"):
            pcmd += ["--autocompact", str(cc["autocompact"])]
        penv = {k: v for k, v in os.environ.items()
                if k not in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_EFFORT_LEVEL",
                             "CLAUDE_CODE_AUTO_COMPACT_WINDOW", "ANTHROPIC_MODEL")}
        penv["CLAUDE_CODE_EFFORT_LEVEL"] = probe_effort
        if ac := autocompact_tokens():
            penv["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(ac)
        r = run(pcmd, timeout=180, env=penv)
    print(f"\n{bad} problem(s), {warn} warning(s).")
    return 1 if bad else 0


def cmd_selftest(args) -> int:
    p = C.ap / "selftest.py"
    return subprocess.call([sys.executable, str(p)] + (["--keep"] if args.keep else []))


# ----------------------------------------------------------------------------- main
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="autopilot", description="Run the Called It build headless with Claude Code.")
    ap.add_argument("--repo", help="repo root (default: parent of this folder)")
    ap.add_argument("--config")
    ap.add_argument("--tasks")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run", help="run tasks until everything is done (re-run to resume)")
    p.add_argument("--once", action="store_true", help="stop after one task")
    p.add_argument("--only", help="comma-separated task ids to run")
    p.add_argument("--exit-when-idle", action="store_true", help="exit instead of waiting when nothing is runnable")
    p.add_argument("--clean-all-on-exit", action="store_true",
                   help="also delete unfinished task branches that hold no work (never unmerged commits)")
    p.add_argument("--keep-worktrees", action="store_true",
                   help="leave unfinished worktree folders in place on exit (default: save them on their branch and remove)")
    p.add_argument("--after-freeze", action="store_true", help="keep starting tasks after freeze_at")
    p = sub.add_parser("status", help="print the status dashboard")
    p.add_argument("--render", action="store_true")
    p = sub.add_parser("watch", help="live dashboard + tool calls")
    p.add_argument("--interval", type=float, default=10)
    p = sub.add_parser("done", help="mark a human task done")
    p.add_argument("id")
    p = sub.add_parser("undone")
    p.add_argument("id")
    p = sub.add_parser("retry", help="retry a blocked/failed task")
    p.add_argument("id")
    p.add_argument("--fresh", action="store_true", help="discard its worktree and start over")
    p.add_argument("--note", default="", help="extra instruction for the agent")
    p = sub.add_parser("cut")
    p.add_argument("id")
    p = sub.add_parser("uncut")
    p.add_argument("id")
    p = sub.add_parser("stop")
    p.add_argument("--now", action="store_true")
    sub.add_parser("resume-now", help="end a usage-limit wait early (e.g. after buying extra usage)")
    p = sub.add_parser("cleanup", help="remove finished worktrees, park unfinished ones on their branches "
                                       "(--all: also delete empty unfinished branches)")
    p.add_argument("--all", action="store_true")
    p = sub.add_parser("print-cmd", help="show the exact claude command for a task (or 'all')")
    p.add_argument("id")
    p.add_argument("--prompt", action="store_true")
    sub.add_parser("notify-test")
    p = sub.add_parser("init", help="create venv, .env, git hook, .gitignore entries")
    p.add_argument("--no-venv", action="store_true")
    p = sub.add_parser("doctor", help="check the setup")
    p.add_argument("--probe", action="store_true", help="also send one tiny real request")
    p = sub.add_parser("selftest", help="run the runner against a fake claude in a temp repo")
    p.add_argument("--keep", action="store_true")
    args = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # Windows consoles default to cp1252
        except (AttributeError, ValueError):
            pass
    setup_paths(args.repo, args.config, args.tasks)
    load_config()
    if args.cmd not in ("selftest",):
        load_tasks(strict=args.cmd == "run")
    return {"run": cmd_run, "status": cmd_status, "watch": cmd_watch, "done": cmd_done, "undone": cmd_undone,
            "retry": cmd_retry, "cut": cmd_cut, "uncut": cmd_uncut, "stop": cmd_stop, "resume-now": cmd_resume_now,
            "cleanup": cmd_cleanup, "print-cmd": cmd_print_cmd, "notify-test": cmd_notify_test, "init": cmd_init,
            "doctor": cmd_doctor, "selftest": cmd_selftest}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
