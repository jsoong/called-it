#!/usr/bin/env python3
"""Repository invariant scanner (SPEC §9). Frozen after T00: only T22 may change it, and only to add checks.

Checks (each finding prints as `path:line: [check] message`; exit 1 when there are any):

- banned-words (I5, NFR-5): `bet`/`odds`/`wager` family, word-bounded and case-insensitive, in user-facing
  files: templates, static files, web/SMS channel code, `data/**`, README and the submission draft.
- secret (I8, OPS-5): secret-shaped tokens anchored on a leading boundary (so slugs such as
  `task-t07-live-slate-questions` never match), in every scanned file except the documented skip list.
- env-secret (I8, OPS-5): the literal value of any secret-named key in the local `.env` appearing in a file.
- phone (I4, NFR-4): `+1` numbers or numbers written with separators (never bare 10-digit runs, which are often
  Unix timestamps) in templates, static files, `data/**` and `tests/fixtures/**`.
- core-purity (SPEC §3): `app/core/**` imports no I/O, DB, network or app-service modules, reads no clock and
  opens no files.
- no-llm (I3, MOD-2): parse, scoring, settlement and reveal modules import no LLM client or `models_llm`.

Added in T22 (hardening; nothing above changed):

- banned-words (I5) also covers string literals (not comments or docstrings) in every `app/**/*.py` module, except
  the two modules that hold the filter word lists.
- phone (I4) also covers every other scanned file (README, docs, config; string literals of app code and scripts),
  except the files that document the pattern (SPEC, CLAUDE, REQUIREMENTS, this script) and test code (which builds
  fake numbers).
- secret-log (I8) / pii-log (I4): no `print(...)` or `log.*(...)` call in `app/` or `scripts/` passes a secret setting,
  `.get_secret_value()`, or a variable named like a phone number, handle or raw chat id.
- pii-column (I4, NFR-4): ORM models store no phone number, e-mail or handle column (only the salted `phone_hash`).
- env-file (I8): no `.env` (other than `.env.example`) and no local database file is tracked or left un-ignored.
- pages (I1/I4/I5/I8/I13/I14): the app is built in-process on a throwaway SQLite file (no network, no scheduler, a
  canary text player in the DB) and every public GET page is rendered and scanned for banned words, phone shapes,
  secrets, `.env` secret values and the canary's chat id/hash; `/` and `/live` carry their REPLAY/LIVE banner;
  `/about` and README carry the Open-Meteo CC BY 4.0 + NOAA/NWS/IEM attribution. Runs only when `app/main.py`
  exists under the root; `--no-pages` skips it.

Output never contains a secret value or a phone number, only where it is. Standard library only.

Usage: python scripts/check_invariants.py [--root PATH] [--no-git] [--no-pages]
"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MAX_BYTES = 20 * 1024 * 1024

# Never scanned by any check: runner code the agents can't edit, Claude Code state.
EXCLUDED_PREFIXES = ("autopilot/", ".claude/", ".autopilot/", ".git/")
WALK_SKIP_DIRS = {".git", ".venv", "venv", ".claude", ".autopilot", "__pycache__", "node_modules", ".cache",
                  ".pytest_cache", ".ruff_cache", ".mypy_cache"}
WALK_SKIP_FILES = {".env"}

# --- banned words (I5) -------------------------------------------------------------------------------------------
BANNED_WORDS = re.compile(r"\b(bet|bets|betting|odds|wager|wagers|wagering)\b", re.IGNORECASE)
USER_FACING_GLOBS = (
    "app/templates/*",
    "app/static/*",
    "app/channels/*",
    "data/*",
    "README.md",
    "docs/SUBMISSION.md",
)

# --- secrets (I8) --------------------------------------------------------------------------------------------------
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("webhook signing secret (whsec_)", re.compile(r"(?<![A-Za-z0-9_-])whsec_[A-Za-z0-9+/=]{16,}")),
    ("API key (sk-)", re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{20,}")),
    ("bearer token", re.compile(r"\bBearer [A-Za-z0-9._-]{30,}")),
    ("private key block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("GitHub token", re.compile(r"(?<![A-Za-z0-9_])gh[pousr]_[A-Za-z0-9]{36,}")),
    ("AWS access key id", re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![0-9A-Z])")),
    ("Slack token", re.compile(r"(?<![A-Za-z0-9_-])xox[abprs]-[A-Za-z0-9-]{10,}")),
    ("Discord webhook URL", re.compile(r"discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9_-]{20,}")),
    ("Slack webhook URL", re.compile(r"hooks\.slack\.com/services/[A-Za-z0-9_/-]{20,}")),
)
# Files allowed to describe secret shapes (docs/specs/examples) or that hold this scanner's own patterns.
SECRET_SKIP = (".env.example", "SPEC.md", "CLAUDE.md", "docs/REQUIREMENTS.md", "scripts/check_invariants.py")
# The literal-value scan also covers `.env.example`: a real value there would be a leak.
ENV_SECRET_SKIP = ("SPEC.md", "CLAUDE.md", "docs/REQUIREMENTS.md")
SECRET_KEY_NAME = re.compile(r"(KEY|TOKEN|SECRET|SALT|PASSWORD|PASSWD|WEBHOOK_URL|NOTIFY_URL)", re.IGNORECASE)
MIN_SECRET_LEN = 8

# --- phone numbers (I4) ----------------------------------------------------------------------------------------------
PHONE_PATTERNS = (
    re.compile(r"\+1\d{10}"),
    re.compile(r"(?<!\d)(?:\+?1[-.\s])?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)"),
)
PHONE_GLOBS = ("app/templates/*", "app/static/*", "data/*", "tests/fixtures/*")

# --- core purity and no-LLM paths ------------------------------------------------------------------------------------
CORE_GLOB = "app/core/*.py"
CORE_FORBIDDEN_IMPORTS = (
    "httpx", "requests", "urllib", "urllib3", "aiohttp", "socket", "subprocess", "sqlalchemy", "psycopg",
    "sqlite3", "fastapi", "starlette", "apscheduler", "openai", "anthropic", "litellm",
    "app.db", "app.models", "app.config", "app.data", "app.services", "app.channels", "app.jobs", "app.ops",
    "app.admin", "app.main",
)
CLOCK_ATTRS = {"now", "utcnow", "today"}
CLOCK_OWNERS = {"datetime", "date"}
NO_LLM_FILES = ("app/core/parser.py", "app/core/scoring.py", "app/services/settlement.py", "app/services/play.py")
LLM_FORBIDDEN_IMPORTS = ("openai", "anthropic", "litellm", "langchain", "app.services.models_llm")

# --- T22 additions -----------------------------------------------------------------------------------------------------
# I5: string literals of app modules reach pages and texts too; these two modules hold the filter word lists.
APP_PY_GLOB = "app/*.py"
BANNED_WORD_LIST_FILES = ("app/core/wording.py", "app/core/nickname.py")
# I4: phone shapes anywhere else in the repo, except the documents that spell out the pattern and test code.
PHONE_SKIP = ("SPEC.md", "CLAUDE.md", "docs/REQUIREMENTS.md", "scripts/check_invariants.py")
PHONE_SKIP_GLOBS = ("tests/*.py",)
# I8 / I4: what must never reach print() or a log line.
OUTPUT_SCAN_GLOBS = ("app/*.py", "scripts/*.py")
LOGGER_NAMES = {"log", "logger", "logging", "_log", "_logger", "LOG", "LOGGER"}
LOG_METHODS = {"debug", "info", "warning", "warn", "error", "exception", "critical", "log"}
SECRET_SETTING_ATTRS = {
    "admin_token", "phone_hash_salt", "linq_api_key", "linq_webhook_secret", "nebius_api_key", "alert_webhook_url",
    "judge_keyword", "signing_secret", "database_url", "get_secret_value",
}
SECRET_VAR_NAMES = {"secret", "signing_secret", "webhook_secret", "api_key", "admin_token", "token", "salt",
                    "password"}
PII_VAR_NAMES = {"phone", "phone_number", "e164", "handle", "from_handle", "sender_handle", "chat_id", "linq_chat_id",
                 "msisdn", "email"}
# I4: ORM columns that would store a phone number, e-mail or handle in the clear (`phone_hash` is the salted hash).
MODELS_FILE = "app/models.py"
PII_COLUMN = re.compile(r"(phone|e164|msisdn|email|handle)", re.IGNORECASE)
PII_COLUMN_ALLOWED = {"phone_hash"}
# I8: files that must never be tracked (or sit un-ignored where `git add -A` would pick them up).
ENV_FILE = re.compile(r"(^|/)\.env(\.[^/]*)?$")
ENV_FILE_ALLOWED = {".env.example"}
DB_FILE_SUFFIXES = (".db", ".sqlite", ".sqlite3", ".db-journal", ".db-wal")
# Pages (I1/I4/I5/I8/I13/I14): rendered in-process by `scan_pages`.
PAGES_MUST_LOAD = ("/", "/live", "/me", "/leaderboard", "/proof", "/about", "/changelog", "/status", "/benchmark",
                   "/healthz", "/version")
PAGE_BANNERS = {"/": "REPLAY", "/live": "LIVE"}
ATTRIBUTION = (
    ("Open-Meteo", re.compile(r"Open-Meteo")),
    ("CC BY 4.0", re.compile(r"CC BY 4\.0")),
    ("CC BY 4.0 link", re.compile(r"creativecommons\.org/licenses/by/4\.0")),
    ("NOAA", re.compile(r"\bNOAA\b")),
    ("NWS", re.compile(r"\bNWS\b|National Weather Service")),
    ("IEM", re.compile(r"\bIEM\b|Iowa Environmental Mesonet")),
)
CANARY_CHAT_ID = "canary-chat-" + "7f3a9c51e2"
CANARY_PHONE_HASH = "c" * 12 + "0ffee" + "d" * 47


@dataclass(frozen=True, order=True)
class Finding:
    path: str
    line: int
    check: str
    message: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: [{self.check}] {self.message}"


# --- file discovery ----------------------------------------------------------------------------------------------------
def _git_files(root: Path) -> list[str] | None:
    try:
        proc = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=root, capture_output=True, timeout=60, check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return [p for p in proc.stdout.decode("utf-8", "surrogateescape").split("\0") if p]


def _walk_files(root: Path) -> list[str]:
    found: list[str] = []
    for path in root.rglob("*"):
        rel = path.relative_to(root)
        if any(part in WALK_SKIP_DIRS for part in rel.parts[:-1]) or rel.as_posix().startswith("data/raw/"):
            continue
        if path.is_file() and rel.name not in WALK_SKIP_FILES and path.suffix != ".db":
            found.append(rel.as_posix())
    return found


def list_files(root: Path, use_git: bool = True) -> list[str]:
    """Tracked plus untracked-but-not-ignored files (git), or a filesystem walk; repo-relative POSIX paths."""
    rels = _git_files(root) if use_git else None
    if rels is None:
        rels = _walk_files(root)
    return sorted(
        r for r in set(rels)
        if not r.startswith(EXCLUDED_PREFIXES) and (root / r).is_file()
    )


def read_text(path: Path) -> str | None:
    """File contents as text, or None for binary/oversized files."""
    try:
        if path.stat().st_size > MAX_BYTES:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\0" in raw[:8192]:
        return None
    return raw.decode("utf-8", errors="replace")


def matches_any(rel: str, globs: Iterable[str]) -> bool:
    """True when `rel` matches one of the globs (`*` spans directories, like `**`)."""
    return any(rel == g or fnmatchcase(rel, g) for g in globs)


def _line_of(text: str, index: int) -> int:
    return text.count("\n", 0, index) + 1


# --- scans -------------------------------------------------------------------------------------------------------------
def scan_banned_words(rel: str, text: str) -> list[Finding]:
    """Banned trading words in a user-facing file."""
    return [
        Finding(rel, _line_of(text, m.start()), "banned-words", f"'{m.group(0)}' is banned in user-facing copy")
        for m in BANNED_WORDS.finditer(text)
    ]


def scan_secret_shapes(rel: str, text: str) -> list[Finding]:
    """Secret-shaped tokens; reports the kind, never the value."""
    out: list[Finding] = []
    for label, pattern in SECRET_PATTERNS:
        for m in pattern.finditer(text):
            out.append(Finding(rel, _line_of(text, m.start()), "secret", f"looks like a {label} (value not shown)"))
    return out


def scan_env_values(rel: str, text: str, env_secrets: dict[str, str]) -> list[Finding]:
    """Literal values of local `.env` secrets; reports the key name, never the value."""
    out: list[Finding] = []
    for key, value in env_secrets.items():
        start = text.find(value)
        while start != -1:
            out.append(Finding(rel, _line_of(text, start), "env-secret", f"contains the value of {key} from .env"))
            start = text.find(value, start + len(value))
    return out


def scan_phones(rel: str, text: str) -> list[Finding]:
    """Phone-number shapes (`+1…` or with separators); reports the location only."""
    seen: set[int] = set()
    out: list[Finding] = []
    for pattern in PHONE_PATTERNS:
        for m in pattern.finditer(text):
            line = _line_of(text, m.start())
            if line not in seen:
                seen.add(line)
                out.append(Finding(rel, line, "phone", "phone-number-shaped string (value not shown)"))
    return out


def _absolute_module(rel: str, node: ast.ImportFrom) -> str:
    if not node.level:
        return node.module or ""
    package = rel.removesuffix(".py").split("/")[:-1]
    base = package[: len(package) - (node.level - 1)] if node.level > 1 else package
    return ".".join([*base, *([node.module] if node.module else [])])


def imported_modules(rel: str, tree: ast.AST) -> list[tuple[int, str]]:
    """Every module a file imports as `(line, dotted.name)`, incl. `from pkg import mod` as `pkg.mod`."""
    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = _absolute_module(rel, node)
            out.append((node.lineno, module))
            out.extend((node.lineno, f"{module}.{alias.name}") for alias in node.names if alias.name != "*")
    return out


def _is_forbidden(module: str, forbidden: Iterable[str]) -> str | None:
    for name in forbidden:
        if module == name or module.startswith(name + "."):
            return name
    return None


def _parse(rel: str, text: str) -> tuple[ast.AST | None, list[Finding]]:
    try:
        return ast.parse(text, filename=rel), []
    except SyntaxError as exc:
        return None, [Finding(rel, exc.lineno or 1, "parse", "could not parse Python (syntax error)")]


def scan_core_purity(rel: str, text: str) -> list[Finding]:
    """`app/core` stays pure: no I/O/DB/network/service imports, no clock reads, no `open()`."""
    tree, out = _parse(rel, text)
    if tree is None:
        return out
    flagged: set[tuple[int, str]] = set()
    for line, module in imported_modules(rel, tree):
        hit = _is_forbidden(module, CORE_FORBIDDEN_IMPORTS)
        if hit and (line, hit) not in flagged:
            flagged.add((line, hit))
            out.append(Finding(rel, line, "core-purity", f"app/core must not import {hit} (pass data in)"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id == "open":
            out.append(Finding(rel, node.lineno, "core-purity", "app/core must not open files"))
        elif isinstance(func, ast.Attribute):
            owner = func.value
            owner_name = owner.id if isinstance(owner, ast.Name) else owner.attr if isinstance(owner, ast.Attribute) else ""
            if func.attr in CLOCK_ATTRS and owner_name in CLOCK_OWNERS:
                out.append(Finding(rel, node.lineno, "core-purity", f"app/core must not read the clock ({owner_name}.{func.attr}); pass `now` in"))
            elif func.attr in {"time", "time_ns"} and owner_name == "time":
                out.append(Finding(rel, node.lineno, "core-purity", f"app/core must not read the clock (time.{func.attr}); pass `now` in"))
    return out


def scan_no_llm(rel: str, text: str) -> list[Finding]:
    """Parse, scoring, settlement and reveal modules import no LLM client or `models_llm`."""
    tree, out = _parse(rel, text)
    if tree is None:
        return out
    flagged: set[tuple[int, str]] = set()
    for line, module in imported_modules(rel, tree):
        hit = _is_forbidden(module, LLM_FORBIDDEN_IMPORTS)
        if hit and (line, hit) not in flagged:
            flagged.add((line, hit))
            out.append(Finding(rel, line, "no-llm", f"no LLM on parse/settle/score/reveal paths: imports {hit}"))
    return out


# --- T22 scans ---------------------------------------------------------------------------------------------------------
def _docstring_nodes(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                ids.add(id(first.value))
    return ids


def scan_banned_words_in_strings(rel: str, text: str) -> list[Finding]:
    """Banned trading words in a Python module's string literals (docstrings and comments are not copy)."""
    tree, out = _parse(rel, text)
    if tree is None:
        return out
    docstrings = _docstring_nodes(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            for m in BANNED_WORDS.finditer(node.value):
                out.append(Finding(rel, node.lineno, "banned-words", f"'{m.group(0)}' is banned in user-facing copy"))
    return out


def scan_phones_in_strings(rel: str, text: str) -> list[Finding]:
    """Phone shapes in a Python file's string literals (comments aren't shipped; docstrings are, in the repo)."""
    tree, out = _parse(rel, text)
    if tree is None:
        return out
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.lineno not in lines:
            if any(pattern.search(node.value) for pattern in PHONE_PATTERNS):
                lines.add(node.lineno)
                out.append(Finding(rel, node.lineno, "phone", "phone-number-shaped string (value not shown)"))
    return out


def _is_output_call(func: ast.expr) -> bool:
    if isinstance(func, ast.Name):
        return func.id == "print"
    if isinstance(func, ast.Attribute) and func.attr in LOG_METHODS:
        owner = func.value
        name = owner.id if isinstance(owner, ast.Name) else owner.attr if isinstance(owner, ast.Attribute) else ""
        return name in LOGGER_NAMES
    return False


def scan_output_leaks(rel: str, text: str) -> list[Finding]:
    """`print`/log calls that pass a secret setting or a phone/handle/chat-id variable (reports the name only)."""
    tree, out = _parse(rel, text)
    if tree is None:
        return out
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_output_call(node.func):
            continue
        secret_names: set[str] = set()
        pii_names: set[str] = set()
        for arg in [*node.args, *(k.value for k in node.keywords)]:
            for sub in ast.walk(arg):
                name = sub.attr if isinstance(sub, ast.Attribute) else sub.id if isinstance(sub, ast.Name) else None
                if name is None:
                    continue
                if (isinstance(sub, ast.Attribute) and name in SECRET_SETTING_ATTRS) or (
                        isinstance(sub, ast.Name) and name in SECRET_VAR_NAMES):
                    secret_names.add(name)
                elif name in PII_VAR_NAMES:
                    pii_names.add(name)
        if secret_names:
            out.append(Finding(rel, node.lineno, "secret-log", f"print/log call uses {', '.join(sorted(secret_names))} "
                                                              "(a secret): never output it, not even to say it's set"))
        if pii_names:
            out.append(Finding(rel, node.lineno, "pii-log", f"print/log call uses {', '.join(sorted(pii_names))} "
                                                           "(phone/handle/chat id): log a hash or a row id"))
    return out


def scan_pii_columns(rel: str, text: str) -> list[Finding]:
    """ORM attributes whose name says they hold a phone number, e-mail or handle in the clear."""
    tree, out = _parse(rel, text)
    if tree is None:
        return out
    for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
        for stmt in cls.body:
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                name = stmt.target.id
                if PII_COLUMN.search(name) and name not in PII_COLUMN_ALLOWED:
                    out.append(Finding(rel, stmt.lineno, "pii-column",
                                       f"{cls.name}.{name}: store only the salted phone_hash and the Linq chat id"))
    return out


def scan_env_files(rels: Iterable[str]) -> list[Finding]:
    """`.env`-style files or local database files that git tracks or would pick up (`git add -A`)."""
    out: list[Finding] = []
    for rel in rels:
        if ENV_FILE.search(rel) and rel.rsplit("/", 1)[-1] not in ENV_FILE_ALLOWED:
            out.append(Finding(rel, 1, "env-file", "env file is tracked or not gitignored (secrets belong in env only)"))
        elif rel.endswith(DB_FILE_SUFFIXES):
            out.append(Finding(rel, 1, "env-file", "local database file is tracked or not gitignored"))
    return out


def scan_page(route: str, status: int, text: str, env_secrets: dict[str, str]) -> list[Finding]:
    """One rendered page: must load (public pages), no banned words, phone shapes, secrets, `.env` values or the
    canary player's chat id/hash; its banner and (on `/about`) the data attribution present."""
    where = f"GET {route}"
    out: list[Finding] = []
    if route in PAGES_MUST_LOAD and status != 200:
        out.append(Finding(where, 1, "pages", f"public page answered HTTP {status}, expected 200"))
    if status >= 500:
        out.append(Finding(where, 1, "pages", f"server error HTTP {status}"))
    out += [Finding(where, f.line, "pages", f"[{f.check}] {f.message}") for f in
            (*scan_banned_words(where, text), *scan_phones(where, text), *scan_secret_shapes(where, text),
             *scan_env_values(where, text, env_secrets))]
    for canary, label in ((CANARY_CHAT_ID, "chat id"), (CANARY_PHONE_HASH, "phone hash")):
        if canary in text:
            out.append(Finding(where, _line_of(text, text.index(canary)), "pages",
                               f"shows a text player's {label} (privacy, I4)"))
    banner = PAGE_BANNERS.get(route)
    if banner and status == 200 and not re.search(rf"\b{banner}\b", text):
        out.append(Finding(where, 1, "pages", f"no {banner} banner on this play screen (I13)"))
    if route == "/about" and status == 200:
        out += scan_attribution(where, text)
    return out


def scan_attribution(rel: str, text: str) -> list[Finding]:
    """Open-Meteo CC BY 4.0 (with its link) and NOAA/NWS/IEM attribution (I14, NFR-6)."""
    return [Finding(rel, 1, "attribution", f"missing data attribution: {label}")
            for label, pattern in ATTRIBUTION if not pattern.search(text)]


def _public_get_routes(app) -> list[str]:
    paths: set[str] = set()

    def walk(routes, prefix: str = "") -> None:
        for route in routes:
            inner = getattr(route, "original_router", None)
            if inner is not None:
                walk(inner.routes, prefix + (getattr(getattr(route, "include_context", None), "prefix", "") or ""))
                continue
            path, methods = getattr(route, "path", None), getattr(route, "methods", None)
            if path and methods and "GET" in methods and "{" not in path:
                paths.add(prefix + path)

    walk(app.routes)
    return sorted(p for p in paths if not p.startswith("/admin"))


def render_pages(root: Path) -> list[tuple[str, int, str]]:
    """Build the app from `root` on a throwaway SQLite file (scheduler off, no Linq/Nebius/alert clients, no `.env`),
    add a canary text player, and GET every public route without path parameters: `(route, status, body)`."""
    import tempfile
    from datetime import UTC, datetime

    import warnings

    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    with warnings.catch_warnings():  # Starlette's TestClient deprecation note is noise in the gate's output
        warnings.simplefilter("ignore")
        from fastapi.testclient import TestClient

        from app.config import Settings
        from app.main import create_app
        from app.models import Player

    with tempfile.TemporaryDirectory(prefix="ci-pages-") as tmp:
        settings = Settings(
            _env_file=None, database_url=f"sqlite:///{(Path(tmp) / 'pages.db').as_posix()}", scheduler_enabled=False,
            linq_api_key=None, linq_webhook_secret=None, linq_phone_number=None, nebius_api_key=None,
            alert_webhook_url=None, admin_token=None, phone_hash_salt=None, public_base_url=None,
        )
        app = create_app(settings)
        pages: list[tuple[str, int, str]] = []
        with TestClient(app) as client:
            with app.state.session_factory() as session:
                now = datetime.now(UTC)
                session.add(Player(channel="sms", linq_chat_id=CANARY_CHAT_ID, phone_hash=CANARY_PHONE_HASH,
                                   status="active", consent_at=now, last_seen_at=now))
                session.commit()
            for route in _public_get_routes(app):
                response = client.get(route)
                pages.append((route, response.status_code, response.text))
        app.state.engine.dispose()
    return pages


def scan_pages(root: Path, env_secrets: dict[str, str]) -> list[Finding]:
    """Render and scan every public page (see `scan_page`), plus README's attribution."""
    try:
        pages = render_pages(root)
    except Exception as exc:  # fail closed: a page check that can't run is a finding, not a pass
        return [Finding("app/main.py", 1, "pages", f"could not build/render the app ({type(exc).__name__}); "
                                                   "run with the project's Python or pass --no-pages")]
    out: list[Finding] = []
    seen = {route for route, _, _ in pages}
    out += [Finding(f"GET {route}", 1, "pages", "public page is not routed") for route in PAGES_MUST_LOAD
            if route not in seen]
    for route, status, text in pages:
        out += scan_page(route, status, text, env_secrets)
    readme = read_text(root / "README.md")
    if readme is not None:
        out += scan_attribution("README.md", readme)
    return out


# --- .env secrets --------------------------------------------------------------------------------------------------------
def parse_env_file(path: Path) -> dict[str, str]:
    """`KEY=value` pairs from a dotenv file (comments, blanks and `export ` prefixes handled; quotes stripped)."""
    values: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return values
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.removeprefix("export ").partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def env_secret_values(root: Path) -> dict[str, str]:
    """Secret-named `.env` values worth searching for: long enough and not just the `.env.example` placeholder."""
    env = parse_env_file(root / ".env")
    example = parse_env_file(root / ".env.example")
    secrets: dict[str, str] = {}
    for key, value in env.items():
        is_secret = bool(SECRET_KEY_NAME.search(key)) or (key.upper() == "DATABASE_URL" and "@" in value)
        if is_secret and len(value) >= MIN_SECRET_LEN and value != example.get(key):
            secrets[key] = value
    return secrets


# --- driver --------------------------------------------------------------------------------------------------------------
def run(root: Path, use_git: bool = True, env_secrets: dict[str, str] | None = None,
        pages: bool = True) -> tuple[list[Finding], int]:
    """Scan `root`; returns (sorted findings, number of files read). `pages=False` skips the rendered-page scan."""
    if env_secrets is None:
        env_secrets = env_secret_values(root)
    findings: list[Finding] = []
    scanned = 0
    rels = list_files(root, use_git=use_git)
    findings += scan_env_files(rels)
    for rel in rels:
        text = read_text(root / rel)
        if text is None:
            continue
        scanned += 1
        if matches_any(rel, USER_FACING_GLOBS):
            findings += scan_banned_words(rel, text)
        if rel not in SECRET_SKIP:
            findings += scan_secret_shapes(rel, text)
        if env_secrets and rel not in ENV_SECRET_SKIP:
            findings += scan_env_values(rel, text, env_secrets)
        if matches_any(rel, PHONE_GLOBS):
            findings += scan_phones(rel, text)
        if fnmatchcase(rel, CORE_GLOB):
            findings += scan_core_purity(rel, text)
        if rel in NO_LLM_FILES:
            findings += scan_no_llm(rel, text)
        # T22 additions
        if fnmatchcase(rel, APP_PY_GLOB) and not matches_any(rel, USER_FACING_GLOBS) \
                and rel not in BANNED_WORD_LIST_FILES:
            findings += scan_banned_words_in_strings(rel, text)
        if not matches_any(rel, PHONE_GLOBS) and rel not in PHONE_SKIP and not matches_any(rel, PHONE_SKIP_GLOBS):
            findings += scan_phones_in_strings(rel, text) if rel.endswith(".py") else scan_phones(rel, text)
        if matches_any(rel, OUTPUT_SCAN_GLOBS) and rel.endswith(".py") and rel != "scripts/check_invariants.py":
            findings += scan_output_leaks(rel, text)
        if rel == MODELS_FILE:
            findings += scan_pii_columns(rel, text)
    if pages and (root / "app" / "main.py").is_file():
        findings += scan_pages(root, env_secrets)
    return sorted(set(findings)), scanned


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan the repo for SPEC §9 invariant violations.")
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="repository root (default: this repo)")
    parser.add_argument("--no-git", action="store_true", help="walk the filesystem instead of `git ls-files`")
    parser.add_argument("--no-pages", action="store_true", help="skip rendering and scanning the app's public pages")
    args = parser.parse_args(argv)
    findings, scanned = run(args.root.resolve(), use_git=not args.no_git, pages=not args.no_pages)
    for finding in findings:
        print(finding)
    if findings:
        print(f"check_invariants: {len(findings)} finding(s) in {scanned} files", file=sys.stderr)
        return 1
    print(f"check_invariants: OK ({scanned} files scanned)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
