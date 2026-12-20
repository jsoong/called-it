"""Outside-user evidence export (USR-1…USR-4, SPEC §6.3 `GET /admin/export/evidence`, T23).

Who counts: an **answer** is a locked forecast a player made (`origin=player`) on a live question; shadow questions
(S0) and `admin_shadow` forecasts never count (I15). A **player** here is someone with at least one answer. A
**settled answer** is one that has a score (its question settled from an official reading; void questions score
nobody). Days are Eastern dates (`EVIDENCE_TZ`) of the lock time.

Every total is split into **outside** players and **testers** (USR-2: Jason, peers, judges via the judge keyword,
sponsor staff; `players.is_tester`), and the tester count sits beside each outside total as `testers_excluded`.
Invite tags (USR-3: `PLAY <TAG>` by text, `?ref=` on the web) are broken down for outside players only; the judge
keyword is never stored as a tag (`linq/bot.py`).

Aggregates only, plus de-identified player records (USR-1) that carry no id, nickname, chat id, hash or phone
number. Consented quotes (USR-4) are feedback rows with `consent_to_quote`, digit runs and emails scrubbed again.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Feedback, Forecast, Player, Question, Score
from app.services import players as players_service
from app.services import replay_stats
from app.services.play import ORIGIN_PLAYER
from app.timeutil import as_utc, iso_utc

EVIDENCE_TZ = "America/New_York"
QUOTES_MAX = 3
NO_TAG = "(none)"
STATUS_STOPPED = "stopped"

DEFINITIONS = {
    "answer": "a locked forecast on a live question (shadow question S0 and admin test forecasts never count)",
    "player": "someone with at least one answer, on the web (browser cookie) or by text",
    "settled_answer": "an answer scored against an official NWS reading (void questions score nobody)",
    "active_days": "distinct Eastern dates with at least one answer",
    "outside": "players not flagged as testers; every outside total excludes testers (count shown beside it)",
    "text_contacts": "people who texted the game line (even without answering): outside contacts, testers, and "
                     "people pointed to the web because the public text cap was reached",
    "replay_stats": "Blind Replay demo runs (stateless: no player record, no cookie): answers given, runs completed "
                    "and the last time one was played; counted per run, never as players or live answers",
}


@dataclass(frozen=True)
class AnswerRow:
    """One counted answer (never leaves this module with its player id)."""

    player_id: int
    is_tester: bool
    player_channel: str
    source_tag: str | None
    day: date
    settled: bool


def answer_rows(session: Session, tz_name: str = EVIDENCE_TZ) -> list[AnswerRow]:
    """Every `origin=player` answer on a non-shadow question, with its player's cohort and its Eastern lock date."""
    zone = ZoneInfo(tz_name)
    rows = session.execute(
        select(Forecast.player_id, Forecast.locked_at, Player.is_tester, Player.channel, Player.source_tag,
               Score.id)
        .join(Player, Player.id == Forecast.player_id)
        .join(Question, Question.id == Forecast.question_id)
        .outerjoin(Score, Score.forecast_id == Forecast.id)
        .where(Question.is_shadow.is_(False), Forecast.origin == ORIGIN_PLAYER)
        .order_by(Forecast.locked_at, Forecast.id)
    ).all()
    return [AnswerRow(player_id=pid, is_tester=bool(tester), player_channel=channel, source_tag=tag,
                      day=as_utc(locked).astimezone(zone).date(), settled=score_id is not None)
            for pid, locked, tester, channel, tag, score_id in rows]


def _cohort_totals(rows: list[AnswerRow]) -> dict[str, int]:
    days_by_player: dict[int, set[date]] = defaultdict(set)
    channel_by_player: dict[int, str] = {}
    for row in rows:
        days_by_player[row.player_id].add(row.day)
        channel_by_player[row.player_id] = row.player_channel
    return {
        "players": len(days_by_player),
        "web_players": sum(1 for c in channel_by_player.values() if c != players_service.CHANNEL_SMS),
        "text_players": sum(1 for c in channel_by_player.values() if c == players_service.CHANNEL_SMS),
        "answers": len(rows),
        "settled_answers": sum(1 for row in rows if row.settled),
        "players_with_settled_answer": len({row.player_id for row in rows if row.settled}),
        "players_active_2plus_days": sum(1 for days in days_by_player.values() if len(days) >= 2),
    }


def _daily(rows: list[AnswerRow]) -> list[dict[str, Any]]:
    first_day: dict[int, date] = {}
    for row in rows:
        first_day.setdefault(row.player_id, row.day)  # rows are oldest first
    out = []
    for day in sorted({row.day for row in rows}):
        outside = [r for r in rows if r.day == day and not r.is_tester]
        testers = [r for r in rows if r.day == day and r.is_tester]
        out.append({
            "date": day.isoformat(),
            "outside": {
                "new_players": len({r.player_id for r in outside if first_day[r.player_id] == day}),
                "active_players": len({r.player_id for r in outside}),
                "answers": len(outside),
                "settled_answers": sum(1 for r in outside if r.settled),
            },
            "testers_excluded": {"active_players": len({r.player_id for r in testers}), "answers": len(testers)},
        })
    return out


def _sources(rows: list[AnswerRow]) -> list[dict[str, Any]]:
    players_by_tag: dict[str, set[int]] = defaultdict(set)
    answers_by_tag: dict[str, int] = defaultdict(int)
    for row in rows:
        if row.is_tester:
            continue
        tag = row.source_tag or NO_TAG
        players_by_tag[tag].add(row.player_id)
        answers_by_tag[tag] += 1
    order = sorted(players_by_tag, key=lambda tag: (-len(players_by_tag[tag]), tag == NO_TAG, tag))
    return [{"tag": tag, "players": len(players_by_tag[tag]), "answers": answers_by_tag[tag]} for tag in order]


def _player_records(rows: list[AnswerRow]) -> list[dict[str, Any]]:
    by_player: dict[int, list[AnswerRow]] = defaultdict(list)
    for row in rows:
        by_player[row.player_id].append(row)
    records = []
    for answers in by_player.values():
        first = answers[0]
        records.append({"channel": "text" if first.player_channel == players_service.CHANNEL_SMS else "web",
                        "first_answer_date": first.day.isoformat(), "answers": len(answers),
                        "settled_answers": sum(1 for a in answers if a.settled),
                        "active_days": len({a.day for a in answers}), "source_tag": first.source_tag,
                        "tester": first.is_tester})
    return sorted(records, key=lambda r: (r["tester"], r["first_answer_date"], -r["answers"], r["channel"]))


def _feedback(session: Session) -> dict[str, Any]:
    from app.channels.linq.webhooks import scrub_text  # the one free-text scrubber, shared with the webhook store

    rows = session.execute(
        select(Feedback.text, Feedback.channel, Feedback.created_at, Feedback.consent_to_quote, Player.is_tester)
        .outerjoin(Player, Player.id == Feedback.player_id)
        .order_by(Feedback.created_at.desc(), Feedback.id.desc())
    ).all()
    outside = [row for row in rows if not row.is_tester]
    quotes = [{"text": scrub_text(row.text).strip(), "channel": "text" if row.channel == "sms" else row.channel,
               "date": as_utc(row.created_at).astimezone(ZoneInfo(EVIDENCE_TZ)).date().isoformat()}
              for row in outside if row.consent_to_quote][:QUOTES_MAX]
    return {"outside": len(outside), "testers_excluded": len(rows) - len(outside),
            "consented_to_quote": sum(1 for row in outside if row.consent_to_quote), "quotes": quotes}


def evidence_export(session: Session, now: datetime, public_cap: int) -> dict[str, Any]:
    """The USR-4 evidence document: outside totals with tester exclusions beside them, a daily table, invite tags,
    text contacts, feedback with up to 3 consented quotes, and de-identified player records. Read-only."""
    rows = answer_rows(session)
    outside = [row for row in rows if not row.is_tester]
    testers = [row for row in rows if row.is_tester]
    contacts = players_service.contact_counts(session, public_cap)
    stopped = int(session.scalar(
        select(func.count(Player.id)).where(Player.channel == players_service.CHANNEL_SMS,
                                            Player.is_tester.is_(False), Player.status == STATUS_STOPPED)) or 0)
    return {
        "generated_at": iso_utc(now),
        "day_zone": EVIDENCE_TZ,
        "definitions": DEFINITIONS,
        "totals": {"outside": _cohort_totals(outside), "testers_excluded": _cohort_totals(testers)},
        "text_contacts": {"outside": contacts.public, "outside_stopped": stopped, "testers_excluded": contacts.testers,
                          "pointed_to_web_at_cap": contacts.capped, "public_cap": contacts.cap},
        "daily": _daily(rows),
        "sources": _sources(rows),
        "feedback": _feedback(session),
        "player_records": _player_records(rows),
        "replay_stats": replay_stats.read_stats(session),
    }
