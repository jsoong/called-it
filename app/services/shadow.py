"""S0 tester forecasts (SPEC §5.1, §6.3; I15): prove the live settlement and scoring path before the first real
settlement, without touching anything players see.

- `ensure_autopilot_tester`: the built-in tester player `autopilot-tester` (channel `web`, `is_tester=True`, no web
  token, so nobody can browse as it).
- `add_shadow_forecast`: one `origin=admin_shadow` forecast for a tester on a **shadow** question, linked to that
  question's latest snapshot (S0 always has one: live inputs or the threshold-anchored fallback). These are the only
  forecasts allowed after a question's lock, and only on shadow questions: anything else is refused. If the question
  is already settled, its `scores` row is written at once (so a forced resend can send the scorecard).
- `attach_testers`: the same for every tester player without a forecast on that date's shadow question(s).

Shadow questions and their forecasts never reach players, leaderboards, crowd numbers or evidence counts (I15):
`services/play.py` and `services/leaderboard.py` filter them; tests prove it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Forecast, Player, Question
from app.services import play, settlement, slate
from app.timeutil import as_utc

log = logging.getLogger(__name__)

ORIGIN_ADMIN_SHADOW = "admin_shadow"
AUTOPILOT_TESTER = "autopilot-tester"  # source tag and nickname of the built-in tester player
ADDED, EXISTS, REFUSED = "added", "exists", "refused"


@dataclass(frozen=True)
class ShadowForecastResult:
    """Outcome of adding a tester forecast: `added`, `exists` (first one stands) or `refused` (with the reason)."""

    status: str
    question_id: int
    player_id: int
    forecast_id: int | None = None
    p: float | None = None
    score_id: int | None = None  # set when the question is settled and the forecast is scored
    reason: str = ""

    def as_json(self) -> dict[str, object]:
        """Admin JSON (player ids only)."""
        return {"status": self.status, "question_id": self.question_id, "player_id": self.player_id,
                "forecast_id": self.forecast_id, "p": self.p, "score_id": self.score_id, "reason": self.reason}


def find_autopilot_tester(session: Session) -> Player | None:
    """The built-in `autopilot-tester` player, if it exists."""
    query = select(Player).where(Player.source_tag == AUTOPILOT_TESTER, Player.is_tester.is_(True))
    return session.scalars(query.order_by(Player.id).limit(1)).first()


def ensure_autopilot_tester(session: Session, now: datetime) -> Player:
    """The built-in tester player (created once): web channel, `is_tester=True`, no cookie token."""
    player = find_autopilot_tester(session)
    if player is not None:
        return player
    player = Player(created_at=as_utc(now), channel="web", web_token=None, nickname=AUTOPILOT_TESTER,
                    source_tag=AUTOPILOT_TESTER, is_tester=True, status="active")
    session.add(player)
    session.flush()
    log.info("created the %s player (id %s)", AUTOPILOT_TESTER, player.id)
    return player


def _score_if_settled(session: Session, question: Question, forecast: Forecast, now: datetime) -> int | None:
    if question.status != slate.STATUS_SETTLED:
        return None
    row = settlement.settlement_for(session, question.id)
    if row is None or row.outcome is None:
        return None
    score = settlement.score_forecast_row(session, forecast, int(row.outcome), now)
    return score.id if score is not None else None


def add_shadow_forecast(session: Session, question: Question, player: Player, p: float,
                        now: datetime) -> ShadowForecastResult:
    """Add a tester's `admin_shadow` forecast on a shadow question at `now` (see the module docstring).

    Refused for a non-shadow question, a non-tester player, a void question, or no snapshot at `now`. `p` must be a
    probability in [0, 1] (`ValueError`). A tester who already has a forecast keeps it (scored now if settled).
    """
    value = play.valid_probability(p)
    if value is None:
        raise ValueError(f"p must be a probability in [0, 1], got {p!r}")
    now = as_utc(now)

    def refuse(reason: str) -> ShadowForecastResult:
        return ShadowForecastResult(REFUSED, question.id, player.id, reason=reason)

    if not question.is_shadow:
        return refuse("admin_shadow forecasts are allowed on shadow questions only")
    if not player.is_tester:
        return refuse("only tester players get admin_shadow forecasts")
    if question.status == slate.STATUS_VOID:
        return refuse("question is void")
    existing = play.forecast_for(session, player.id, question.id)
    if existing is not None:
        return ShadowForecastResult(EXISTS, question.id, player.id, existing.id, existing.p,
                                    _score_if_settled(session, question, existing, now), "first forecast stands")
    snapshot = slate.latest_snapshot(session, question.id, at=now)
    if snapshot is None:
        return refuse("no forecast snapshot exists for this shadow question yet")
    forecast = Forecast(created_at=now, player_id=player.id, question_id=question.id, p=value, locked_at=now,
                        channel=player.channel, origin=ORIGIN_ADMIN_SHADOW, prompt_snapshot_id=snapshot.id,
                        snapshot_id=snapshot.id,
                        model_snapshot_ids=[s.id for s in play.latest_model_snapshots(session, question.id, now)],
                        crowd_p_at_lock=None, crowd_n_at_lock=None)
    try:
        with session.begin_nested():
            session.add(forecast)
            session.flush()
    except IntegrityError:
        winner = play.forecast_for(session, player.id, question.id)
        if winner is None:
            raise
        return ShadowForecastResult(EXISTS, question.id, player.id, winner.id, winner.p, None, "first forecast stands")
    return ShadowForecastResult(ADDED, question.id, player.id, forecast.id, forecast.p,
                                _score_if_settled(session, question, forecast, now), "added")


def shadow_questions_on(session: Session, day: date, station: str | None = None) -> list[Question]:
    """Shadow questions for `day` (optionally one station), by id."""
    query = select(Question).where(Question.is_shadow.is_(True), Question.target_date == day)
    if station:
        query = query.where(Question.station == station.upper())
    return list(session.scalars(query.order_by(Question.id)))


def attach_testers(session: Session, day: date, p: float, now: datetime,
                   station: str | None = None) -> list[ShadowForecastResult]:
    """Add an `admin_shadow` forecast with `p` for every tester (not stopped) who has none on `day`'s shadow
    question(s); scores at once where the question is already settled. Returns one result per new forecast."""
    testers = list(session.scalars(select(Player).where(Player.is_tester.is_(True), Player.status != "stopped")
                                   .order_by(Player.id)))
    results = []
    for question in shadow_questions_on(session, day, station):
        for tester in testers:
            if play.forecast_for(session, tester.id, question.id) is not None:
                continue
            results.append(add_shadow_forecast(session, question, tester, p, now))
    return results
