"""A player's own calls for the returning-visitor page (WEB-3, SPEC §6.1 `GET /me`). Channel-agnostic.

`player_history(session, player, models)` groups the player's locked forecasts on live questions:
- **waiting**: locked, not settled yet — the reveal as bound at their lock (they locked it, so the blind gate is open
  for them) plus when results should arrive;
- **settled**: a `Scorecard` per settled, scored forecast (official reading, outcome, Brier, edge, rank);
- **void**: settled without an outcome (no official reading, T15) — no score, the reason shown.

Shadow questions (S0) never appear here (I15). Every number comes from `services/play.py` (`reveal`, the single blind
gate) and `services/leaderboard.py` (`scorecard`, the player's standing); nothing is recomputed (NFR-7).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Forecast, Player, Question, Settlement
from app.services import leaderboard, play, slate
from app.services.leaderboard import Scorecard
from app.services.play import ModelNames, Reveal
from app.stations import get_station


@dataclass(frozen=True)
class WaitingCall:
    """A locked call whose official reading hasn't settled it yet (or whose score is still missing)."""

    reveal: Reveal
    status: str  # open | closed | settled (settled but not scored: fail-closed scoring, D-024)
    results_eta_utc: datetime


@dataclass(frozen=True)
class VoidCall:
    """A locked call on a question settled without an outcome: nobody is scored on it."""

    forecast_id: int
    code: str
    city: str
    station_label: str
    tz: str
    target_date: date
    threshold_f: int
    p: float
    reason: str
    kind: str = "daily_high"  # hourly_temp → an H1 call (shown with its target hour, T15)
    target_time_utc: datetime | None = None


@dataclass(frozen=True)
class PlayerHistory:
    """Everything `/me` shows, newest first within each group."""

    player_id: int
    nickname: str | None
    waiting: tuple[WaitingCall, ...]
    settled: tuple[Scorecard, ...]
    void: tuple[VoidCall, ...]
    rank: int | None  # in the player's cohort; None until a live forecast settles
    n_players: int
    provisional: bool
    n_settled: int
    mean_edge: float | None
    mean_brier: float | None

    @property
    def empty(self) -> bool:
        """True when the player has no locked live call yet."""
        return not (self.waiting or self.settled or self.void)


def live_forecasts(session: Session, player: Player) -> list[tuple[Forecast, Question]]:
    """The player's own (`origin=player`) forecasts on non-shadow questions, newest target first."""
    query = (select(Forecast, Question).join(Question, Question.id == Forecast.question_id)
             .where(Forecast.player_id == player.id, Forecast.origin == play.ORIGIN_PLAYER,
                    Question.is_shadow.is_(False))
             .order_by(Question.target_date.desc(), Question.lock_deadline.desc(), Forecast.id.desc()))
    return [(forecast, question) for forecast, question in session.execute(query)]


def _void_call(forecast: Forecast, question: Question, settlement: Settlement | None) -> VoidCall:
    station = get_station(question.station)
    reason = (settlement.void_reason if settlement is not None else None) or "no official reading"
    return VoidCall(forecast_id=forecast.id, code=question.code, city=station.city, station_label=station.label,
                    tz=station.tz, target_date=question.target_date, threshold_f=question.threshold_f, p=forecast.p,
                    reason=reason, kind=question.kind, target_time_utc=question.target_time_utc)


def player_history(session: Session, player: Player, models: ModelNames = ()) -> PlayerHistory:
    """The player's locked live calls, grouped (see the module docstring), plus their standing."""
    waiting: list[WaitingCall] = []
    settled: list[Scorecard] = []
    void: list[VoidCall] = []
    for forecast, question in live_forecasts(session, player):
        settlement = session.scalars(select(Settlement).where(Settlement.question_id == question.id)).first()
        is_void = question.status == slate.STATUS_VOID or (settlement is not None and settlement.outcome is None)
        if is_void:
            void.append(_void_call(forecast, question, settlement))
            continue
        card = leaderboard.scorecard(session, forecast, models) if settlement is not None else None
        if card is not None:
            settled.append(card)
            continue
        waiting.append(WaitingCall(reveal=play.reveal(session, forecast, models), status=question.status,
                                   results_eta_utc=slate.expected_settlement_utc(question)))
    row, n_players = leaderboard.player_standing(session, player)
    return PlayerHistory(
        player_id=player.id, nickname=player.nickname, waiting=tuple(waiting), settled=tuple(settled),
        void=tuple(void), rank=row.rank if row else None, n_players=n_players,
        provisional=row.provisional if row else True, n_settled=row.n if row else 0,
        mean_edge=row.mean_edge if row else None, mean_brier=row.mean_brier if row else None)
