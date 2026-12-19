"""Outside-user evidence (USR-4, T23): the numbers for the submission's evidence section, ready to paste.

Reads the evidence document behind the read-only `GET /admin/export/evidence` (`app/services/evidence.py`): outside
players, answers and settled answers with the excluded testers beside each total, the daily new/active table,
invite tags, text contacts and consented quotes. Prints Markdown lines for `docs/SUBMISSION.md`.

Usage (from the repo root, with the project interpreter):
    python scripts/evidence_summary.py                       # GET the export from PUBLIC_BASE_URL (bearer ADMIN_TOKEN)
    python scripts/evidence_summary.py --base-url URL        # ... from another deployment
    python scripts/evidence_summary.py --database-url URL    # read a database directly (SELECTs only, no writes)
    python scripts/evidence_summary.py --from-json FILE      # an export saved by hand
    add --json for the raw document.

Exit codes: 0 printed · 1 unreachable, refused or unreadable · 2 no outside answers yet. Read-only everywhere;
prints aggregates only (no ids, chat ids, hashes or phone numbers); the admin token is never printed.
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

EXPORT_PATH = "/admin/export/evidence"
TIMEOUT = httpx.Timeout(20.0, connect=5.0)
OK, FAILED, NOTHING_YET = 0, 1, 2


class EvidenceError(RuntimeError):
    """The evidence document couldn't be fetched or read. The message is safe to print (no token)."""


def fetch_evidence(base_url: str, token: str, client: httpx.Client | None = None) -> dict[str, Any]:
    """GET `{base_url}/admin/export/evidence` with the bearer token and return the document."""
    if not base_url.startswith(("https://", "http://")):
        raise EvidenceError("the base URL must start with https:// (or http:// for a local app)")
    if not token:
        raise EvidenceError("ADMIN_TOKEN is not set (environment or .env)")
    url = base_url.rstrip("/") + EXPORT_PATH
    own = client is None
    client = client or httpx.Client(timeout=TIMEOUT)
    try:
        response = client.get(url, headers={"Authorization": f"Bearer {token}"})
    except httpx.HTTPError as exc:
        raise EvidenceError(f"couldn't reach {url}: {type(exc).__name__}") from exc
    finally:
        if own:
            client.close()
    if response.status_code == 401:
        raise EvidenceError("the app refused the admin token (401)")
    if response.status_code == 404:
        raise EvidenceError(f"{url} doesn't exist there yet (deploy T23 first) (404)")
    if response.status_code != 200:
        raise EvidenceError(f"{url} answered HTTP {response.status_code}")
    try:
        return check_document(response.json())
    except ValueError as exc:
        raise EvidenceError(f"{url} didn't answer JSON") from exc


def evidence_from_database(database_url: str, now: datetime, public_cap: int = 70) -> dict[str, Any]:
    """The document straight from a database (SELECTs only; the session is rolled back, never committed)."""
    from app.db import make_engine, make_session_factory
    from app.services import evidence

    engine = make_engine(database_url)
    try:
        with make_session_factory(engine)() as session:
            try:
                return evidence.evidence_export(session, now, public_cap)
            finally:
                session.rollback()
    finally:
        engine.dispose()


def check_document(document: Any) -> dict[str, Any]:
    """The evidence document, or `EvidenceError` when it lacks the outside and tester totals."""
    totals = document.get("totals") if isinstance(document, dict) else None
    if not isinstance(totals, dict) or not all(isinstance(totals.get(k), dict)
                                               for k in ("outside", "testers_excluded")):
        raise EvidenceError("that JSON is not the evidence export (no outside/testers_excluded totals)")
    return document


def describe(document: dict[str, Any]) -> list[str]:
    """Markdown lines: headline totals with exclusions beside them, the daily table, tags, contacts and quotes."""
    out, tst = document["totals"]["outside"], document["totals"]["testers_excluded"]
    lines = [f"Evidence from the live database, generated {document.get('generated_at')} "
             f"(days in {document.get('day_zone')}; testers excluded from every outside total):", "",
             f"- Outside players: **{out['players']}** ({out['web_players']} web, {out['text_players']} by text); "
             f"testers excluded: {tst['players']}",
             f"- Answers: **{out['answers']}**; settled against an official NWS reading: **{out['settled_answers']}**; "
             f"testers excluded: {tst['answers']} answers, {tst['settled_answers']} settled",
             f"- Outside players with ≥ 1 settled answer: **{out['players_with_settled_answer']}**; "
             f"active on 2+ days: **{out['players_active_2plus_days']}**"]
    contacts = document.get("text_contacts") or {}
    if contacts:
        lines.append(f"- Text contacts: {contacts.get('outside', 0)} outside ({contacts.get('outside_stopped', 0)} "
                     f"texted STOP), {contacts.get('pointed_to_web_at_cap', 0)} pointed to the web at the cap of "
                     f"{contacts.get('public_cap')}; testers excluded: {contacts.get('testers_excluded', 0)}")
    feedback = document.get("feedback") or {}
    if feedback:
        lines.append(f"- Feedback messages: {feedback.get('outside', 0)} from outside players "
                     f"({feedback.get('consented_to_quote', 0)} consented to quote); testers excluded: "
                     f"{feedback.get('testers_excluded', 0)}")
    daily = document.get("daily") or []
    if daily:
        lines += ["", "| Day (ET) | New outside players | Active outside players | Answers | Settled | "
                      "Testers excluded (active / answers) |", "|---|---|---|---|---|---|"]
        for day in daily:
            o, t = day["outside"], day["testers_excluded"]
            lines.append(f"| {day['date']} | {o['new_players']} | {o['active_players']} | {o['answers']} | "
                         f"{o['settled_answers']} | {t['active_players']} / {t['answers']} |")
    sources = document.get("sources") or []
    if sources:
        lines += ["", "Invite tags (outside players): " + ", ".join(
            f"{s['tag']} {s['players']} player(s)" for s in sources)]
    quotes = (feedback.get("quotes") or []) if feedback else []
    if quotes:
        lines += ["", "Consented quotes:"] + [f"> \"{q['text']}\" ({q['channel']}, {q['date']})" for q in quotes]
    return lines


def main(argv: Sequence[str] | None = None, client: httpx.Client | None = None, settings: Any = None) -> int:
    """Run the CLI (see the module docstring). Tests pass a mocked HTTP `client` and their own `settings`."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--base-url", help="deployment to GET the export from (default: PUBLIC_BASE_URL)")
    source.add_argument("--database-url", help="read this database directly (read-only)")
    source.add_argument("--from-json", type=Path, help="an export saved by hand")
    parser.add_argument("--json", action="store_true", help="print the raw document")
    args = parser.parse_args(argv)
    try:
        document = _load(args, client, settings)
    except EvidenceError as exc:
        print(f"No evidence: {exc}", file=sys.stderr)
        return FAILED
    print(json.dumps(document, indent=2) if args.json else "\n".join(describe(document)))
    return OK if document["totals"]["outside"]["answers"] else NOTHING_YET


def _load(args: argparse.Namespace, client: httpx.Client | None, settings: Any) -> dict[str, Any]:
    if args.from_json is not None:
        try:
            return check_document(json.loads(args.from_json.read_text(encoding="utf-8")))
        except (OSError, ValueError) as exc:
            raise EvidenceError(f"can't read {args.from_json}: {exc}") from exc
    if settings is None:
        from app.config import get_settings

        settings = get_settings()
    if args.database_url:
        return check_document(evidence_from_database(args.database_url, datetime.now(UTC),
                                                     settings.public_player_cap))
    base_url = args.base_url or settings.public_base_url or ""
    token = settings.admin_token.get_secret_value() if settings.admin_token is not None else ""
    return fetch_evidence(base_url, token, client)


if __name__ == "__main__":
    raise SystemExit(main())
