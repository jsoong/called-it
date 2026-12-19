#!/usr/bin/env python3
"""Acceptance check of a running Called It site (SPEC §10, T22). Needs no secrets and changes nothing.

    python scripts/acceptance.py --base-url https://<your-app>      # default: PUBLIC_BASE_URL from env / .env

What it does (GET requests, plus one unsigned and one badly signed POST to the webhook, which must be refused before
anything is stored):

- pages:      every public page answers 200 within `--max-seconds` (default 3 s, the WEB-1 budget).
- version:    `/version` is JSON with `sha`, `version` and `started_at`; `/healthz` says ok.
- banners:    `/` carries the REPLAY banner and `/live` the LIVE banner (NFR-3, I13).
- blind:      a visitor with no cookie sees no reveal on `/live` (no baseline/raw-sims/crowd rows), and the public JSON
              (`/api/turns`, `/status.json`) carries no probability-like field (CORE-4, I1). The full value-level scan
              of every route runs offline in `tests/test_blind_routes.py`.
- phones:     no phone-shaped string on any page, except the game's own text line shown in its `sms:` link (NFR-4, I4).
- copy:       no `bet`/`odds`/`wager` on any page (NFR-5, I5); `/about` has the Open-Meteo CC BY 4.0 + NOAA/NWS/IEM
              attribution (NFR-6, I14).
- webhook:    `POST /webhooks/linq` without a signature, and with a wrong one, answers 401 (SPEC §6.2).
- changelog:  `/changelog` lists every version in `--versions` (default v1,v2,v3,v4; PROG-1).

Exit 0 when every check passes, 1 when any fails, 2 when the site can't be reached. Prints one line per check;
never prints page bodies, headers or anything phone-shaped.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
PUBLIC_PAGES = ("/", "/live", "/me", "/leaderboard", "/proof", "/about", "/changelog", "/status", "/benchmark")
JSON_ROUTES = ("/healthz", "/version", "/api/turns", "/status.json")
DEFAULT_VERSIONS = ("v1", "v2", "v3", "v4")
DEFAULT_MAX_SECONDS = 3.0
WEBHOOK_PATH = "/webhooks/linq"
USER_AGENT = "called-it-acceptance/1.0"

BANNED_WORDS = re.compile(r"\b(bet|bets|betting|odds|wager|wagers|wagering)\b", re.IGNORECASE)
PHONE_PATTERNS = (
    re.compile(r"\+1\d{10}"),
    re.compile(r"(?<!\d)(?:\+?1[-.\s])?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)"),
)
SMS_LINK = re.compile(r"""href=["']sms:([^"'&?]+)""", re.IGNORECASE)
# What a reveal looks like on `/live` (partials/live_reveal.html) and what a visitor without a lock must never see.
REVEAL_MARKERS = (
    ("reveal card", re.compile(r'class="[^"]*\blive-reveal\b')),
    ("raw-sims row", re.compile(r"Raw sims\s*<span")),
    ("crowd row", re.compile(r"Crowd\s*<span[^>]*>\s*\(n=")),
    ("baseline row", re.compile(r"Baseline\s*<span[^>]*>\s*\(NBM-centered\)\s*</span>\s*</th>\s*<td>\s*\d")),
)
HIDDEN_JSON_KEYS = {"p", "p_ref", "p_raw", "k_raw", "m_raw", "crowd", "crowd_p", "probability", "baseline",
                    "brier", "edge"}
ATTRIBUTION = (
    ("Open-Meteo", re.compile(r"Open-Meteo")),
    ("CC BY 4.0", re.compile(r"CC BY 4\.0")),
    ("CC BY 4.0 link", re.compile(r"creativecommons\.org/licenses/by/4\.0")),
    ("NOAA", re.compile(r"\bNOAA\b")),
    ("NWS", re.compile(r"\bNWS\b|National Weather Service")),
    ("IEM", re.compile(r"\bIEM\b|Iowa Environmental Mesonet")),
)


@dataclass(frozen=True)
class Check:
    """One acceptance result line."""

    name: str
    ok: bool
    detail: str

    def __str__(self) -> str:
        return f"{'PASS' if self.ok else 'FAIL'}  {self.name:<28} {self.detail}"


@dataclass(frozen=True)
class Page:
    """A fetched page: status, seconds, body (kept in memory only, never printed)."""

    path: str
    status: int
    seconds: float
    text: str


class Unreachable(Exception):
    """The site didn't answer at all (DNS, connection, TLS, timeout)."""


def fetch(client: httpx.Client, path: str, clock: Callable[[], float] = time.perf_counter) -> Page:
    """GET `path` with no cookies; raises `Unreachable` on transport errors."""
    client.cookies.clear()
    start = clock()
    try:
        response = client.get(path)
    except httpx.TransportError as exc:
        raise Unreachable(f"{path}: {type(exc).__name__}") from exc
    return Page(path, response.status_code, clock() - start, response.text)


def line_digits(pages: Iterable[Page]) -> set[str]:
    """The last 10 digits of every number the site advertises in an `sms:` link (the game's own text line)."""
    digits: set[str] = set()
    for page in pages:
        for match in SMS_LINK.finditer(page.text):
            only = re.sub(r"\D", "", match.group(1))
            if len(only) >= 10:
                digits.add(only[-10:])
    return digits


def phone_hits(text: str, allowed: set[str]) -> int:
    """How many phone-shaped strings `text` holds that aren't the advertised line."""
    hits = 0
    for pattern in PHONE_PATTERNS:
        for match in pattern.finditer(text):
            if re.sub(r"\D", "", match.group(0))[-10:] not in allowed:
                hits += 1
    return hits


def _json(page: Page) -> Any:
    try:
        return json.loads(page.text)
    except ValueError:
        return None


def hidden_keys(value: Any, path: str = "") -> list[str]:
    """Paths of probability-like keys anywhere in a JSON document."""
    found: list[str] = []
    if isinstance(value, dict):
        for key, inner in value.items():
            where = f"{path}.{key}" if path else str(key)
            if str(key).lower() in HIDDEN_JSON_KEYS:
                found.append(where)
            found += hidden_keys(inner, where)
    elif isinstance(value, list):
        for i, inner in enumerate(value):
            found += hidden_keys(inner, f"{path}[{i}]")
    return found


# ------------------------------------------------------------------------------------------------------------ checks
def check_pages(pages: dict[str, Page], max_seconds: float) -> list[Check]:
    """Every public page and JSON route answers 200 within the time budget."""
    out = []
    for path, page in pages.items():
        ok = page.status == 200 and page.seconds <= max_seconds
        out.append(Check(f"page {path}", ok, f"HTTP {page.status} in {page.seconds:.2f} s (budget {max_seconds:g} s)"))
    return out


def check_version(pages: dict[str, Page]) -> list[Check]:
    """`/version` has sha/version/started_at; `/healthz` reports ok."""
    version, health = _json(pages["/version"]), _json(pages["/healthz"])
    keys = {"sha", "version", "started_at"}
    ok = isinstance(version, dict) and keys <= set(version) and all(version.get(k) for k in keys)
    detail = (f"version {version.get('version')} sha {str(version.get('sha'))[:12]}" if ok
              else f"expected JSON with {sorted(keys)}")
    out = [Check("/version", ok, detail)]
    healthy = isinstance(health, dict) and (health.get("ok") is True or health.get("status") == "ok")
    out.append(Check("/healthz", healthy, "ok" if healthy else "not ok"))
    return out


def check_banners(pages: dict[str, Page]) -> list[Check]:
    """REPLAY on `/`, LIVE on `/live` (NFR-3)."""
    return [Check(f"banner {path}", bool(re.search(rf"\b{word}\b", pages[path].text)), f"{word} banner")
            for path, word in (("/", "REPLAY"), ("/live", "LIVE"))]


def check_blind(pages: dict[str, Page]) -> list[Check]:
    """No reveal for a cookie-less visitor on `/live`; no probability-like keys in the public JSON."""
    shown = [label for label, pattern in REVEAL_MARKERS if pattern.search(pages["/live"].text)]
    out = [Check("blind /live (no cookie)", not shown, "no reveal before a lock" if not shown else
                 f"shows {', '.join(shown)}")]
    for path in ("/api/turns", "/status.json"):
        doc = _json(pages[path])
        keys = hidden_keys(doc) if doc is not None else ["<not JSON>"]
        out.append(Check(f"blind {path}", not keys, "no probability fields" if not keys else
                         f"has {', '.join(keys[:5])}"))
    return out


def check_privacy_and_copy(pages: dict[str, Page]) -> list[Check]:
    """No phone shapes except the advertised line; no banned words; attribution on `/about`."""
    allowed = line_digits(pages.values())
    phones = {path: phone_hits(page.text, allowed) for path, page in pages.items()}
    bad_phones = [f"{path} ({n})" for path, n in phones.items() if n]
    words = [f"{path} ({len(BANNED_WORDS.findall(page.text))})" for path, page in pages.items()
             if BANNED_WORDS.search(page.text)]
    missing = [label for label, pattern in ATTRIBUTION if not pattern.search(pages["/about"].text)]
    line_note = "; the advertised text line is allowed" if allowed else ""
    return [
        Check("no phone numbers", not bad_phones, ("none" + line_note) if not bad_phones else
              f"phone-shaped text on {', '.join(bad_phones)}"),
        Check("forecasting language", not words, "no bet/odds/wager" if not words else f"found on {', '.join(words)}"),
        Check("attribution /about", not missing, "Open-Meteo CC BY 4.0 + NOAA/NWS/IEM" if not missing else
              f"missing {', '.join(missing)}"),
    ]


def check_webhook(client: httpx.Client) -> list[Check]:
    """Unsigned and wrongly signed webhooks are refused with 401 (nothing stored, nothing processed)."""
    body = b'{"event_type":"acceptance.probe","data":{}}'
    attempts = (
        ("webhook unsigned", {"content-type": "application/json"}),
        ("webhook bad signature", {"content-type": "application/json", "webhook-id": "msg_acceptance_probe",
                                   "webhook-timestamp": str(int(time.time())),
                                   "webhook-signature": "v1,AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="}),
    )
    out = []
    for name, headers in attempts:
        try:
            response = client.post(WEBHOOK_PATH, content=body, headers=headers)
        except httpx.TransportError as exc:
            raise Unreachable(f"{WEBHOOK_PATH}: {type(exc).__name__}") from exc
        out.append(Check(name, response.status_code == 401, f"HTTP {response.status_code} (expected 401)"))
    return out


def check_changelog(pages: dict[str, Page], versions: Iterable[str]) -> list[Check]:
    """`/changelog` names every expected version in a heading."""
    text = pages["/changelog"].text
    missing = [v for v in versions
               if not re.search(rf"<h2[^>]*>\s*(?:<a [^>]*>)?\s*{re.escape(v)}\s*(?:<|·|&middot;)", text)]
    return [Check("changelog versions", not missing, f"lists {', '.join(versions)}" if not missing else
                  f"missing {', '.join(missing)}")]


def run_checks(client: httpx.Client, *, max_seconds: float = DEFAULT_MAX_SECONDS,
               versions: Iterable[str] = DEFAULT_VERSIONS,
               clock: Callable[[], float] = time.perf_counter) -> list[Check]:
    """Run every check through `client` (an `httpx.Client` with `base_url`, or a FastAPI `TestClient`)."""
    versions = tuple(versions)
    pages = {path: fetch(client, path, clock) for path in (*PUBLIC_PAGES, *JSON_ROUTES)}
    return [
        *check_pages(pages, max_seconds),
        *check_version(pages),
        *check_banners(pages),
        *check_blind(pages),
        *check_privacy_and_copy(pages),
        *check_webhook(client),
        *check_changelog(pages, versions),
    ]


def default_base_url(root: Path = REPO_ROOT) -> str | None:
    """`PUBLIC_BASE_URL` from the environment, else from `.env` (only that key is read)."""
    value = os.environ.get("PUBLIC_BASE_URL")
    if value:
        return value
    try:
        lines = (root / ".env").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        key, _, raw = line.strip().removeprefix("export ").partition("=")
        if key.strip() == "PUBLIC_BASE_URL" and raw.strip():
            return raw.strip().strip("\"'")
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Acceptance check of a running Called It site (read-only).")
    parser.add_argument("--base-url", help="site to check (default: PUBLIC_BASE_URL from env or .env)")
    parser.add_argument("--max-seconds", type=float, default=DEFAULT_MAX_SECONDS, help="per-page time budget")
    parser.add_argument("--versions", default=",".join(DEFAULT_VERSIONS), help="changelog versions to expect")
    parser.add_argument("--timeout", type=float, default=20.0, help="HTTP timeout per request (s)")
    args = parser.parse_args(argv)
    base_url = (args.base_url or default_base_url() or "").rstrip("/")
    if not base_url:
        print("acceptance: no --base-url and no PUBLIC_BASE_URL set", file=sys.stderr)
        return 2
    versions = [v.strip() for v in args.versions.split(",") if v.strip()]
    print(f"acceptance: checking {base_url}")
    try:
        with httpx.Client(base_url=base_url, timeout=args.timeout, follow_redirects=True,
                          headers={"User-Agent": USER_AGENT}) as client:
            checks = run_checks(client, max_seconds=args.max_seconds, versions=versions)
    except Unreachable as exc:
        print(f"acceptance: site unreachable ({exc})", file=sys.stderr)
        return 2
    for check in checks:
        print(check)
    failed = [c for c in checks if not c.ok]
    print(f"acceptance: {len(checks) - len(failed)}/{len(checks)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
