"""Build or check the Blind Replay v2 data: `data/replay/blind_replay_v2.json` (SPEC §5.10 v3, T19).

v2 = the frozen, settled Friday (Dec 18, 2026) D1/D2 live questions, exported from the production database with
their as-issued snapshot (baseline, raw sims `k of M` with the family label) and each Nebius model's last pick before
the lock, with its time. The document comes from `app/services/replay_export.py`, the same code behind the
read-only `GET /admin/export/replay?date=YYYY-MM-DD`. Once the file is committed, the site serves its items first
and fills up with the v1 items; without it (or if it fails its checks) the replay is v1 alone.

Usage (from the repo root, with the project interpreter):
    python scripts/build_replay_v2.py                      # GET the export from PUBLIC_BASE_URL (bearer ADMIN_TOKEN)
    python scripts/build_replay_v2.py --base-url URL       # ... from another deployment
    python scripts/build_replay_v2.py --database-url URL   # read a database directly (SELECTs only, no writes)
    python scripts/build_replay_v2.py --from-json FILE     # an export saved by hand (endpoint JSON or bare document)
    python scripts/build_replay_v2.py --check              # validate the committed file (absent = fine: v1 serves)
    add --date YYYY-MM-DD for another target date (default 2026-12-18) and --output PATH for another file.

Exit codes: 0 written / valid · 1 unreachable, refused or invalid (nothing written) · 2 nothing settled yet for that
date (nothing written; the replay keeps its v1 items). Read-only everywhere: one GET, or SELECTs. The admin token is
read from the environment / `.env` and never printed.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from app.services import replay, replay_export  # noqa: E402

DEFAULT_DATE = date(2026, 12, 18)  # Friday's live rounds (SPEC T19)
OUTPUT_PATH = replay.REPLAY_V2_PATH
EXPORT_PATH = "/admin/export/replay"
TIMEOUT = httpx.Timeout(20.0, connect=5.0)
OK, FAILED, NOTHING_YET = 0, 1, 2


class ExportError(RuntimeError):
    """The export couldn't be fetched or doesn't pass its checks. The message is safe to print (no token)."""


# ------------------------------------------------------------------------------------------------- sources
def fetch_export(base_url: str, token: str, day: date, client: httpx.Client | None = None) -> dict[str, Any]:
    """GET `{base_url}/admin/export/replay?date=…` with the bearer token and return the bare document."""
    if not base_url.startswith(("https://", "http://")):
        raise ExportError("the base URL must start with https:// (or http:// for a local app)")
    if not token:
        raise ExportError("ADMIN_TOKEN is not set (environment or .env)")
    url = base_url.rstrip("/") + EXPORT_PATH
    own = client is None
    client = client or httpx.Client(timeout=TIMEOUT)
    try:
        response = client.get(url, params={"date": day.isoformat()}, headers={"Authorization": f"Bearer {token}"})
    except httpx.HTTPError as exc:
        raise ExportError(f"couldn't reach {url}: {type(exc).__name__}") from exc
    finally:
        if own:
            client.close()
    if response.status_code == 401:
        raise ExportError("the app refused the admin token (401)")
    if response.status_code == 404:
        raise ExportError(f"{url} doesn't exist there yet (deploy T19 first) (404)")
    if response.status_code != 200:
        raise ExportError(f"{url} answered HTTP {response.status_code}")
    try:
        body = response.json()
    except ValueError as exc:
        raise ExportError(f"{url} didn't answer JSON") from exc
    return unwrap(body)


def export_from_database(database_url: str, day: date, models: Sequence[tuple[str, str]],
                         now: datetime) -> dict[str, Any]:
    """Build the document straight from a database (SELECTs only; the session is rolled back, never committed)."""
    from app.db import make_engine, make_session_factory

    engine = make_engine(database_url)
    try:
        with make_session_factory(engine)() as session:
            try:
                return replay_export.export_replay(session, day, models, now)
            finally:
                session.rollback()
    finally:
        engine.dispose()


def unwrap(body: Any) -> dict[str, Any]:
    """The bare document from the endpoint's `{"ready", "problem", "document"}` JSON, or a bare document as is."""
    if isinstance(body, dict) and isinstance(body.get("document"), dict):
        return body["document"]
    if isinstance(body, dict) and "items" in body:
        return body
    raise ExportError("that JSON is neither the admin export nor a replay document")


# ------------------------------------------------------------------------------------------------- checks
def check_document(document: dict[str, Any], day: date | None = None) -> replay.ReplayDeck:
    """Every check the site runs before serving (`replay.parse_deck`: blind fields, outcome = 1[high ≥ T], raw p =
    k / M, model picks at or before the lock), plus: version v2, opaque `v2-` ids, every item on the export date,
    a 5–8 word badge without that date, every item with raw-sims and AI lines, and that it combines with v1."""
    try:
        deck = replay.parse_deck(document)
    except replay.ReplayDataError as exc:
        raise ExportError(f"the document fails the replay checks: {exc}") from exc
    if deck.version != replay_export.VERSION:
        raise ExportError(f"version must be {replay_export.VERSION!r}, got {deck.version!r}")
    source_date = document.get("source_date")
    if day is not None and source_date != day.isoformat():
        raise ExportError(f"the export is for {source_date!r}, not {day.isoformat()}")
    if not 5 <= len(deck.badge.split()) <= 8:
        raise ExportError("the badge must be 5–8 words (NFR-3)")
    for item in deck.items:
        if not item.id.startswith(replay_export.ITEM_PREFIX) or item.date.isoformat() in item.id:
            raise ExportError(f"item {item.id!r}: ids must be opaque {replay_export.ITEM_PREFIX}n")
        if source_date and item.date.isoformat() != source_date:
            raise ExportError(f"item {item.id!r} is for {item.date}, not {source_date}")
        if item.models is None:
            raise ExportError(f"item {item.id!r} has no AI line (models)")
        for text in (f"{item.date:%b} {item.date.day}", item.date.isoformat()):
            if text in deck.badge:
                raise ExportError("the badge names the date, which must stay hidden until the answer")
    try:
        replay.combine_decks(deck, replay.load_deck(replay.REPLAY_V1_PATH))
    except replay.ReplayDataError as exc:
        raise ExportError(f"the v2 items don't combine with v1: {exc}") from exc
    return deck


def write_document(document: dict[str, Any], path: Path) -> None:
    """Write the document as pretty UTF-8 JSON (stable key order as exported) with a trailing newline."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def describe(deck: replay.ReplayDeck) -> list[str]:
    """One line per item for the console (no secrets; these numbers are public once settled)."""
    lines = []
    for item in deck.items:
        raw = f"{item.raw_sims.k} of {item.raw_sims.m}" if item.raw_sims else "no raw sims"
        picks = ", ".join(f"{m.name} {'no forecast' if m.p is None else f'{m.p:.2f}'}" for m in item.models or ())
        lines.append(f"  {item.id}: {item.city} {item.date} ≥ {item.threshold_f}°F · baseline {item.p_ref:.3f} · "
                     f"{raw} · AI: {picks or 'none configured'} · high {item.observed_high_f}°F")
    return lines


# ----------------------------------------------------------------------------------------------------- CLI
def main(argv: Sequence[str] | None = None, client: httpx.Client | None = None, settings: Any = None) -> int:
    """Run the CLI (see the module docstring). Tests pass a mocked HTTP `client` and their own `settings` (default:
    the app settings from the environment / `.env`)."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--check", action="store_true", help="validate the committed v2 file")
    source.add_argument("--base-url", help="deployment to GET the export from (default: PUBLIC_BASE_URL)")
    source.add_argument("--database-url", help="read this database directly (read-only)")
    source.add_argument("--from-json", type=Path, help="an export saved by hand")
    parser.add_argument("--date", type=date.fromisoformat, default=DEFAULT_DATE, help="target date (YYYY-MM-DD)")
    parser.add_argument("--output", type=Path, default=OUTPUT_PATH)
    args = parser.parse_args(argv)

    if args.check:
        return _check_file(args.output)

    try:
        document = _load(args, client, settings)
        if not replay_export.is_export_ready(document):
            for skipped in document.get("skipped") or []:
                print(f"  skipped {skipped.get('code')} {skipped.get('station')}: {skipped.get('reason')}")
            print(f"Nothing settled to export for {args.date}; {args.output.name} not written "
                  "(the replay keeps its v1 items).")
            return NOTHING_YET
        deck = check_document(document, args.date)
    except ExportError as exc:
        print(f"Not written: {exc}", file=sys.stderr)
        return FAILED
    write_document(document, args.output)
    print(f"Wrote {args.output} with {len(deck.items)} item(s) for {args.date}:")
    print("\n".join(describe(deck)))
    for skipped in document.get("skipped") or []:
        print(f"  skipped {skipped.get('code')} {skipped.get('station')}: {skipped.get('reason')}")
    return OK


def _load(args: argparse.Namespace, client: httpx.Client | None, settings: Any) -> dict[str, Any]:
    if args.from_json is not None:
        try:
            return unwrap(json.loads(args.from_json.read_text(encoding="utf-8")))
        except (OSError, ValueError) as exc:
            raise ExportError(f"can't read {args.from_json}: {exc}") from exc
    if settings is None:
        from app.config import get_settings

        settings = get_settings()
    if args.database_url:
        return export_from_database(args.database_url, args.date, settings.nebius_model_list, datetime.now(UTC))
    base_url = args.base_url or settings.public_base_url or ""
    token = settings.admin_token.get_secret_value() if settings.admin_token is not None else ""
    return fetch_export(base_url, token, args.date, client)


def _check_file(path: Path) -> int:
    if not path.exists():
        print(f"No {path.name}: the Blind Replay serves the v1 items (T19 fallback).")
        return OK
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        day = date.fromisoformat(document.get("source_date") or "")
        deck = check_document(document, day)
    except (OSError, ValueError, AttributeError) as exc:
        print(f"{path.name} is invalid: {exc}", file=sys.stderr)
        return FAILED
    except ExportError as exc:
        print(f"{path.name} is invalid: {exc}", file=sys.stderr)
        return FAILED
    print(f"{path.name} OK: {len(deck.items)} item(s) for {day}, served before the v1 items.")
    print("\n".join(describe(deck)))
    return OK


if __name__ == "__main__":
    raise SystemExit(main())
