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

Output never contains a secret value or a phone number, only where it is. Standard library only.

Usage: python scripts/check_invariants.py [--root PATH] [--no-git]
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
def run(root: Path, use_git: bool = True, env_secrets: dict[str, str] | None = None) -> tuple[list[Finding], int]:
    """Scan `root`; returns (sorted findings, number of files read)."""
    if env_secrets is None:
        env_secrets = env_secret_values(root)
    findings: list[Finding] = []
    scanned = 0
    for rel in list_files(root, use_git=use_git):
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
    return sorted(set(findings)), scanned


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan the repo for SPEC §9 invariant violations.")
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="repository root (default: this repo)")
    parser.add_argument("--no-git", action="store_true", help="walk the filesystem instead of `git ls-files`")
    args = parser.parse_args(argv)
    findings, scanned = run(args.root.resolve(), use_git=not args.no_git)
    for finding in findings:
        print(finding)
    if findings:
        print(f"check_invariants: {len(findings)} finding(s) in {scanned} files", file=sys.stderr)
        return 1
    print(f"check_invariants: OK ({scanned} files scanned)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
