"""PROG-4 usage metric (T21): how many text answers couldn't be read, before and after the v4 parser fix.

Reads the event log (`message_log` + the sanitized `webhook_events` payloads) through `app/services/usage.py`, the
same code behind the read-only `GET /admin/export/usage`. Two views, each for outside players and testers apart:

- re-read: every answer text read again by the v3 parser and by today's (same texts, so the change is the parser);
- by period (`--change-at`): answer texts and "Reply with one chance from 0 to 100" replies before vs after a time,
  for example when v4 went live.

Usage (from the repo root, with the project interpreter):
    python scripts/usage_metrics.py                          # GET the export from PUBLIC_BASE_URL (bearer ADMIN_TOKEN)
    python scripts/usage_metrics.py --base-url URL           # ... from another deployment
    python scripts/usage_metrics.py --database-url URL       # read a database directly (SELECTs only, no writes)
    python scripts/usage_metrics.py --from-json FILE         # an export saved by hand
    add --change-at 2026-12-20T02:00:00Z for the before/after split, --json for the raw document.

Exit codes: 0 printed · 1 unreachable, refused or unreadable · 2 no answer texts in the log yet. Read-only
everywhere; prints aggregates only (no message text, ids or phone numbers); the admin token is never printed.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

EXPORT_PATH = "/admin/export/usage"
TIMEOUT = httpx.Timeout(20.0, connect=5.0)
OK, FAILED, NOTHING_YET = 0, 1, 2


class UsageError(RuntimeError):
    """The usage document couldn't be fetched or read. The message is safe to print (no token)."""


def parse_change_at(value: str) -> datetime:
    """An ISO time with a zone (`2026-12-20T02:00:00Z`); a time without one is refused (never guess a zone)."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00").replace("z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise argparse.ArgumentTypeError("--change-at needs a time zone (end it with Z)")
    return parsed.astimezone(UTC)


def fetch_usage(base_url: str, token: str, change_at: datetime | None,
                client: httpx.Client | None = None) -> dict[str, Any]:
    """GET `{base_url}/admin/export/usage` with the bearer token and return the document."""
    if not base_url.startswith(("https://", "http://")):
        raise UsageError("the base URL must start with https:// (or http:// for a local app)")
    if not token:
        raise UsageError("ADMIN_TOKEN is not set (environment or .env)")
    url = base_url.rstrip("/") + EXPORT_PATH
    params = {"change_at": change_at.strftime("%Y-%m-%dT%H:%M:%SZ")} if change_at is not None else {}
    own = client is None
    client = client or httpx.Client(timeout=TIMEOUT)
    try:
        response = client.get(url, params=params, headers={"Authorization": f"Bearer {token}"})
    except httpx.HTTPError as exc:
        raise UsageError(f"couldn't reach {url}: {type(exc).__name__}") from exc
    finally:
        if own:
            client.close()
    if response.status_code == 401:
        raise UsageError("the app refused the admin token (401)")
    if response.status_code == 404:
        raise UsageError(f"{url} doesn't exist there yet (deploy T21 first) (404)")
    if response.status_code != 200:
        raise UsageError(f"{url} answered HTTP {response.status_code}")
    try:
        return check_document(response.json())
    except ValueError as exc:
        raise UsageError(f"{url} didn't answer JSON") from exc


def usage_from_database(database_url: str, change_at: datetime | None, now: datetime) -> dict[str, Any]:
    """The document straight from a database (SELECTs only; the session is rolled back, never committed)."""
    from app.db import make_engine, make_session_factory
    from app.services import usage

    engine = make_engine(database_url)
    try:
        with make_session_factory(engine)() as session:
            try:
                return usage.usage_metrics(session, now, change_at)
            finally:
                session.rollback()
    finally:
        engine.dispose()


def check_document(document: Any) -> dict[str, Any]:
    """The usage document, or `UsageError` when it doesn't have both cohorts."""
    cohorts = document.get("cohorts") if isinstance(document, dict) else None
    if not isinstance(cohorts, dict) or not all(isinstance(cohorts.get(c), dict) for c in ("outside", "testers")):
        raise UsageError("that JSON is not the usage export (no outside/testers cohorts)")
    return document


def _pct(rate: Any) -> str:
    return "n/a" if rate is None else f"{rate * 100:.1f}%"


def describe(document: dict[str, Any]) -> list[str]:
    """Readable lines: per cohort the re-read rates (v3 → v4) and, with a change time, the before/after split."""
    lines = [f"Usage data from the text log, generated {document.get('generated_at')}:"]
    for name, label in (("outside", "Outside players"), ("testers", "Testers")):
        c = document["cohorts"][name]
        newly = c.get("newly_read") or {}
        lines.append(f"  {label}: {c['answer_texts']} answer text(s). Couldn't be read: "
                     f"v3 parser {c['parse_errors_v3']} ({_pct(c['parse_error_rate_v3'])}) -> "
                     f"v4 parser {c['parse_errors_v4']} ({_pct(c['parse_error_rate_v4'])}); "
                     f"newly read: {newly.get('ratio', 0)} ratio(s), {newly.get('words', 0)} in words.")
        reasons = c.get("unread_reasons_v4") or {}
        if reasons:
            lines.append("    still unread: " + ", ".join(f"{k} {v}" for k, v in reasons.items()))
        period = c.get("by_period")
        if period:
            for side in ("before", "after"):
                p = period[side]
                lines.append(f"    {side} {document.get('change_at')}: {p['answer_texts']} answer text(s), "
                             f"{p['ask_number_sent']} ask-for-a-number repl(ies) ({_pct(p['ask_rate'])})")
    return lines


def main(argv: Sequence[str] | None = None, client: httpx.Client | None = None, settings: Any = None) -> int:
    """Run the CLI (see the module docstring). Tests pass a mocked HTTP `client` and their own `settings`."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--base-url", help="deployment to GET the export from (default: PUBLIC_BASE_URL)")
    source.add_argument("--database-url", help="read this database directly (read-only)")
    source.add_argument("--from-json", type=Path, help="an export saved by hand")
    parser.add_argument("--change-at", type=parse_change_at, help="split before/after this time (ISO, with Z)")
    parser.add_argument("--json", action="store_true", help="print the raw document")
    args = parser.parse_args(argv)
    try:
        document = _load(args, client, settings)
    except UsageError as exc:
        print(f"No metric: {exc}", file=sys.stderr)
        return FAILED
    print(json.dumps(document, indent=2) if args.json else "\n".join(describe(document)))
    texts = sum(document["cohorts"][c]["answer_texts"] for c in ("outside", "testers"))
    return OK if texts else NOTHING_YET


def _load(args: argparse.Namespace, client: httpx.Client | None, settings: Any) -> dict[str, Any]:
    if args.from_json is not None:
        try:
            return check_document(json.loads(args.from_json.read_text(encoding="utf-8")))
        except (OSError, ValueError) as exc:
            raise UsageError(f"can't read {args.from_json}: {exc}") from exc
    if args.database_url:
        return check_document(usage_from_database(args.database_url, args.change_at, datetime.now(UTC)))
    if settings is None:
        from app.config import get_settings

        settings = get_settings()
    base_url = args.base_url or settings.public_base_url or ""
    token = settings.admin_token.get_secret_value() if settings.admin_token is not None else ""
    return fetch_usage(base_url, token, args.change_at, client)


if __name__ == "__main__":
    raise SystemExit(main())
