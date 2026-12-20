"""Leaderboard, cohorts and scorecards (SPEC §5.8; SCORE-1, SCORE-2, USR-2, I15).

- **Players:** rank by mean edge vs the baseline (desc), ties → more settled forecasts; column 2 = mean Brier;
  **Provisional** until N ≥ 10 settled forecasts (`core.scoring.aggregate_leaderboard`). One cohort at a time:
  outside players (`is_tester=False`, the default) or testers. Every outside total excludes testers (USR-2); the
  counts of what was excluded come with it (`CohortCounts`).
- **Non-human rows**, one entry per settled live question, numbers as of the lock deadline (the last stored snapshot
  with `created_at ≤ lock_deadline`): **Baseline** (edge 0), **Raw sims** (`P_raw` of that snapshot), each **Nebius
  model** (its last snapshot with `model_ts ≤ lock_deadline`; edge vs the baseline at that `model_ts`, SCORE-1; a
  "no forecast" pick isn't scored), **Crowd** (mean `p` of the outside players' forecasts, questions with n ≥ 3).
- **Shadow questions (S0) and `admin_shadow` forecasts appear nowhere here** (I15): only settled, non-shadow
  questions and `origin=player` forecasts count. Their scores still exist (`/admin/shadow` shows them).
- `board_page(...)` (T18, WEB-6): players and the non-human rows ranked together for `/leaderboard`, the cohort
  counters and the configured models still waiting for a scored pick.
- `scorecard(...)`: one settled forecast as a channel-agnostic `Scorecard` (web `/me`, the SMS settlement text).

Numbers come from stored scores, snapshots and settlements only (NFR-7). Channels render; they never recompute.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.model_prompt import card_for
from app.core.scoring import ScoreEntry, aggregate_leaderboard, brier, edge
from app.models import Forecast, ForecastSnapshot, ModelSnapshot, Player, Question, Score, Settlement
from app.services import play, slate
from app.services.play import HiddenNumbers, ModelNames
from app.stations import get_station

COHORT_OUTSIDE, COHORT_TESTERS = "outside", "testers"
REF_BASELINE, REF_RAW, REF_CROWD, REF_MODEL_PREFIX = "baseline", "raw", "crowd", "model:"
SOURCE_LABELS = {"iem_cli": "NWS", "acis": "NOAA ACIS fallback", "nws_metar": "NWS METAR", "awc_metar": "NWS METAR"}


# ================================================================================================= dataclasses
@dataclass(frozen=True)
class PlayerRow:
    """One player's line on the board (player id + optional nickname; never a phone number or chat id)."""

    rank: int
    player_id: int
    nickname: str | None
    n: int
    mean_edge: float
    mean_brier: float
    provisional: bool

    @property
    def display_name(self) -> str:
        """The nickname, else `Player 12`."""
        return self.nickname or f"Player {self.player_id}"


@dataclass(frozen=True)
class ReferenceRow:
    """A non-human row: Baseline, Raw sims, one Nebius model, or Crowd (ranked among themselves)."""

    rank: int
    key: str  # baseline | raw | crowd | model:<id>
    label: str
    n: int
    mean_edge: float
    mean_brier: float
    provisional: bool


@dataclass(frozen=True)
class CohortCounts:
    """Who the totals cover: outside players vs testers (excluded from every outside total, USR-2)."""

    outside_players: int
    outside_forecasts: int
    tester_players: int
    tester_forecasts: int
    settled_questions: int


@dataclass(frozen=True)
class Leaderboard:
    """The board for one cohort plus the non-human rows and the cohort counts."""

    cohort: str
    players: tuple[PlayerRow, ...]
    references: tuple[ReferenceRow, ...]
    counts: CohortCounts


@dataclass(frozen=True)
class Scorecard:
    """One settled forecast, ready to render (web scorecard, SMS SETTLEMENT copy). Raw values; channels format."""

    forecast_id: int
    question_id: int
    player_id: int
    code: str
    is_shadow: bool
    station: str
    city: str
    station_label: str
    target_date: date
    threshold_f: int
    observed_f: float
    outcome: int
    source: str
    source_label: str  # "NWS", or "NOAA ACIS fallback" when the CLI was late (SPEC §5.7)
    p: float
    brier: float
    brier_ref: float
    brier_raw: float | None
    edge: float
    hidden: HiddenNumbers  # Baseline / Raw sims / AI picks / crowd as bound at the player's lock
    brier_models: dict[str, float | None]
    rank: int | None  # in the player's cohort; None while they have no settled live forecast
    n_players: int
    provisional: bool
    first_settlement: bool  # the player's first settled forecast (SMS adds the FEEDBACK line, SPEC §6.2)
    kind: str = "daily_high"  # daily_high | hourly_temp (H1: the reading at `target_time_utc`, T15)
    target_time_utc: datetime | None = None  # H1 target hour
    tz: str = "America/New_York"  # the station's zone, for the H1 hour and report time
    observed_at_utc: datetime | None = None  # H1: when the settling METAR was observed (`product_ts_utc`)


# ================================================================================================== queries
def settled_live_questions(session: Session) -> list[tuple[Question, Settlement]]:
    """Settled, non-shadow questions with a real outcome (void ones have none), oldest first."""
    query = (select(Question, Settlement).join(Settlement, Settlement.question_id == Question.id)
             .where(Question.status == slate.STATUS_SETTLED, Question.is_shadow.is_(False),
                    Settlement.outcome.is_not(None))
             .order_by(Question.target_date, Question.id))
    return [(q, s) for q, s in session.execute(query)]


def _player_scores(session: Session, testers: bool | None) -> list[tuple[Player, Score]]:
    """Scores of `origin=player` forecasts on settled live questions (`testers`: True/False cohort, None both)."""
    query = (select(Player, Score)
             .join(Forecast, Forecast.player_id == Player.id)
             .join(Score, Score.forecast_id == Forecast.id)
             .join(Question, Question.id == Forecast.question_id)
             .where(Question.status == slate.STATUS_SETTLED, Question.is_shadow.is_(False),
                    Forecast.origin == play.ORIGIN_PLAYER)
             .order_by(Score.id))
    if testers is not None:
        query = query.where(Player.is_tester.is_(testers))
    return [(player, score) for player, score in session.execute(query)]


def player_rows(session: Session, cohort: str = COHORT_OUTSIDE) -> tuple[PlayerRow, ...]:
    """The ranked player rows of one cohort (`outside` or `testers`)."""
    if cohort not in (COHORT_OUTSIDE, COHORT_TESTERS):
        raise ValueError(f"unknown cohort {cohort!r}")
    pairs = _player_scores(session, testers=(cohort == COHORT_TESTERS))
    nicknames = {player.id: player.nickname for player, _ in pairs}
    entries = [ScoreEntry(participant=str(player.id), brier=score.brier, edge=score.edge) for player, score in pairs]
    return tuple(PlayerRow(rank=row.rank, player_id=int(row.participant), nickname=nicknames[int(row.participant)],
                           n=row.n, mean_edge=row.mean_edge, mean_brier=row.mean_brier, provisional=row.provisional)
                 for row in aggregate_leaderboard(entries))


def _deadline_snapshot(session: Session, question: Question) -> ForecastSnapshot | None:
    return slate.latest_snapshot(session, question.id, at=question.lock_deadline)


def reference_entries(session: Session, models: ModelNames = ()) -> tuple[list[ScoreEntry], dict[str, str]]:
    """One `ScoreEntry` per settled live question for Baseline, Raw sims, each model and Crowd, plus row labels."""
    labels = {REF_BASELINE: "Baseline (NBM-centered)", REF_RAW: "Raw sims", REF_CROWD: "Crowd"}
    labels.update({REF_MODEL_PREFIX + model_id: name for model_id, name in models})
    entries: list[ScoreEntry] = []
    raw_sizes: set[int] = set()
    for question, settlement in settled_live_questions(session):
        y = int(settlement.outcome)  # type: ignore[arg-type]  # settled_live_questions filters NULL
        snapshot = _deadline_snapshot(session, question)
        if snapshot is None:  # fail closed: no stored baseline, no reference rows for this question
            continue
        bs_ref = brier(snapshot.p_ref, y)
        entries.append(ScoreEntry(REF_BASELINE, bs_ref, 0.0))
        if snapshot.p_raw is not None:
            bs_raw = brier(snapshot.p_raw, y)
            entries.append(ScoreEntry(REF_RAW, bs_raw, edge(bs_ref, bs_raw)))
            raw_sizes.add(snapshot.m_raw)
        for row in play.latest_model_snapshots(session, question.id, question.lock_deadline):
            p = play.valid_probability(row.p)
            if p is None:  # "no forecast" is not scored (and never invented)
                continue
            at_model_ts = slate.latest_snapshot(session, question.id, at=row.model_ts) or snapshot
            bs_model = brier(p, y)
            entries.append(ScoreEntry(REF_MODEL_PREFIX + row.model_id, bs_model,
                                      edge(brier(at_model_ts.p_ref, y), bs_model)))
            labels.setdefault(REF_MODEL_PREFIX + row.model_id, row.model_id)
        crowd_p, crowd_n = play.crowd_stats(session, question, question.lock_deadline)
        if crowd_p is not None and crowd_n >= play.CROWD_MIN_N:
            bs_crowd = brier(crowd_p, y)
            entries.append(ScoreEntry(REF_CROWD, bs_crowd, edge(bs_ref, bs_crowd)))
    if raw_sizes == {82}:
        labels[REF_RAW] = "Raw 82 sims"
    return entries, labels


def reference_rows(session: Session, models: ModelNames = ()) -> tuple[ReferenceRow, ...]:
    """The ranked non-human rows (SPEC §5.8)."""
    entries, labels = reference_entries(session, models)
    return tuple(ReferenceRow(rank=row.rank, key=row.participant, label=labels.get(row.participant, row.participant),
                              n=row.n, mean_edge=row.mean_edge, mean_brier=row.mean_brier,
                              provisional=row.provisional)
                 for row in aggregate_leaderboard(entries))


def cohort_counts(session: Session) -> CohortCounts:
    """Players and settled forecasts per cohort (live questions, `origin=player` only), and settled live questions."""
    outside = _player_scores(session, testers=False)
    testers = _player_scores(session, testers=True)
    return CohortCounts(outside_players=len({p.id for p, _ in outside}), outside_forecasts=len(outside),
                        tester_players=len({p.id for p, _ in testers}), tester_forecasts=len(testers),
                        settled_questions=len(settled_live_questions(session)))


def leaderboard(session: Session, models: ModelNames = (), cohort: str = COHORT_OUTSIDE) -> Leaderboard:
    """The full board for one cohort: ranked players, ranked non-human rows, and the cohort counts."""
    return Leaderboard(cohort=cohort, players=player_rows(session, cohort),
                       references=reference_rows(session, models), counts=cohort_counts(session))


# ================================================================================================ public board
KIND_PLAYER = "player"
PLAYER_KEY_PREFIX = "player:"


@dataclass(frozen=True)
class BoardRow:
    """One line of the public board (WEB-6): a player or a non-human forecaster, ranked together."""

    rank: int
    key: str  # player:<id> | baseline | raw | crowd | model:<id>
    label: str
    kind: str  # player | baseline | raw | model | crowd
    n: int
    mean_edge: float
    mean_brier: float
    provisional: bool


@dataclass(frozen=True)
class JoinedCounts:
    """People with at least one locked live call, by cohort and channel (all questions, any status; one total per
    cohort, never per question, so no open question's crowd size can be read off it)."""

    outside_web: int
    outside_text: int
    testers: int

    @property
    def outside(self) -> int:
        """Outside players on either channel."""
        return self.outside_web + self.outside_text


@dataclass(frozen=True)
class ModelFacts:
    """MOD-6 beside a model's name: its public release date (catalog, `None` when unknown) and the average logged cost
    of one call (`None` before any call with token counts)."""

    release_date: date | None
    avg_cost_usd: float | None


@dataclass(frozen=True)
class BoardPage:
    """Everything `/leaderboard` shows for one cohort."""

    cohort: str
    rows: tuple[BoardRow, ...]
    counts: CohortCounts
    joined: JoinedCounts
    waiting_models: tuple[str, ...]  # configured models with no scored pick yet
    model_facts: dict[str, ModelFacts] | None = None  # by row key `model:<id>` (T08 catalog + call log)


def _kind_of(key: str) -> str:
    if key.startswith(PLAYER_KEY_PREFIX):
        return KIND_PLAYER
    if key.startswith(REF_MODEL_PREFIX):
        return "model"
    return key


def board_rows(session: Session, models: ModelNames = (), cohort: str = COHORT_OUTSIDE) -> tuple[BoardRow, ...]:
    """Players of one cohort and the non-human rows (Baseline, Raw sims, each model, Crowd) ranked together by mean
    edge, ties → more settled (WEB-6, SCORE-2); one aggregation, so a model and a player sort by the same rule."""
    if cohort not in (COHORT_OUTSIDE, COHORT_TESTERS):
        raise ValueError(f"unknown cohort {cohort!r}")
    pairs = _player_scores(session, testers=(cohort == COHORT_TESTERS))
    labels = {f"{PLAYER_KEY_PREFIX}{player.id}": (player.nickname or f"Player {player.id}") for player, _ in pairs}
    entries = [ScoreEntry(f"{PLAYER_KEY_PREFIX}{player.id}", score.brier, score.edge) for player, score in pairs]
    references, reference_labels = reference_entries(session, models)
    labels.update(reference_labels)
    return tuple(BoardRow(rank=row.rank, key=row.participant, label=labels.get(row.participant, row.participant),
                          kind=_kind_of(row.participant), n=row.n, mean_edge=row.mean_edge,
                          mean_brier=row.mean_brier, provisional=row.provisional)
                 for row in aggregate_leaderboard([*entries, *references]))


def joined_counts(session: Session) -> JoinedCounts:
    """Distinct players with ≥ 1 `origin=player` forecast on a live (non-shadow) question, per cohort and channel."""
    query = (select(Player.channel, Player.is_tester, func.count(func.distinct(Player.id)))
             .join(Forecast, Forecast.player_id == Player.id).join(Question, Question.id == Forecast.question_id)
             .where(Question.is_shadow.is_(False), Forecast.origin == play.ORIGIN_PLAYER)
             .group_by(Player.channel, Player.is_tester))
    web = text = testers = 0
    for channel, is_tester, n in session.execute(query):
        if is_tester:
            testers += int(n)
        elif channel == "sms":
            text += int(n)
        else:
            web += int(n)
    return JoinedCounts(outside_web=web, outside_text=text, testers=testers)


def model_facts(session: Session, model_id: str) -> ModelFacts:
    """A model's public release date (T08 catalog) and average logged cost per call (MOD-6)."""
    card = card_for(model_id)
    avg = session.scalar(select(func.avg(ModelSnapshot.cost_usd))
                         .where(ModelSnapshot.model_id == model_id, ModelSnapshot.cost_usd.is_not(None)))
    return ModelFacts(release_date=card.release_date if card.known else None,
                      avg_cost_usd=float(avg) if avg is not None else None)


def board_page(session: Session, models: ModelNames = (), cohort: str = COHORT_OUTSIDE) -> BoardPage:
    """The public board for one cohort, its counters, which configured models have no scored pick yet, and each
    model row's release date and cost per call."""
    rows = board_rows(session, models, cohort)
    scored = {row.key for row in rows if row.kind == "model"}
    waiting = tuple(name for model_id, name in models if REF_MODEL_PREFIX + model_id not in scored)
    facts = {key: model_facts(session, key.removeprefix(REF_MODEL_PREFIX)) for key in scored}
    return BoardPage(cohort=cohort, rows=rows, counts=cohort_counts(session), joined=joined_counts(session),
                     waiting_models=waiting, model_facts=facts)


def player_standing(session: Session, player: Player) -> tuple[PlayerRow | None, int]:
    """`(row, players in the cohort)` for `player` in their own cohort (testers rank among testers); the row is
    `None` while they have no settled live forecast."""
    rows = player_rows(session, COHORT_TESTERS if player.is_tester else COHORT_OUTSIDE)
    return next((row for row in rows if row.player_id == player.id), None), len(rows)


def player_rank(session: Session, player: Player) -> tuple[int | None, int, bool]:
    """`(rank, players in the cohort, provisional)` for `player` in their own cohort (testers rank among testers);
    rank `None` (provisional) while they have no settled live forecast."""
    mine, n_players = player_standing(session, player)
    if mine is None:
        return None, n_players, True
    return mine.rank, n_players, mine.provisional


# ================================================================================================== scorecard
def _first_settled_forecast_id(session: Session, player_id: int) -> int | None:
    query = (select(Forecast.id).join(Score, Score.forecast_id == Forecast.id)
             .join(Settlement, Settlement.question_id == Forecast.question_id)
             .where(Forecast.player_id == player_id, Settlement.outcome.is_not(None))
             .order_by(Settlement.settled_at, Settlement.question_id, Forecast.id))
    return session.scalars(query.limit(1)).first()


def scorecard(session: Session, forecast: Forecast, models: ModelNames = ()) -> Scorecard | None:
    """The scorecard of a settled, scored forecast, or `None` (not settled, void, or not scored)."""
    question = session.get(Question, forecast.question_id)
    player = session.get(Player, forecast.player_id)
    settlement = session.scalars(select(Settlement).where(Settlement.question_id == forecast.question_id)).first()
    score = session.scalars(select(Score).where(Score.forecast_id == forecast.id)).first()
    if (question is None or player is None or settlement is None or score is None or settlement.outcome is None
            or settlement.observed_f is None):
        return None
    hidden = play.visible_numbers(session, question, player, models)  # the single blind gate (player holds it)
    if hidden is None:
        return None
    rank, n_players, provisional = player_rank(session, player)
    station = get_station(question.station)
    return Scorecard(
        forecast_id=forecast.id, question_id=question.id, player_id=player.id, code=question.code,
        is_shadow=question.is_shadow, station=station.station_id, city=station.city, station_label=station.label,
        target_date=question.target_date, threshold_f=question.threshold_f,
        observed_f=float(settlement.observed_f), outcome=int(settlement.outcome), source=settlement.source or "",
        source_label=SOURCE_LABELS.get(settlement.source or "", settlement.source or ""),
        p=forecast.p, brier=score.brier, brier_ref=score.brier_ref, brier_raw=score.brier_raw, edge=score.edge,
        hidden=hidden, brier_models=dict(score.brier_models or {}), rank=rank, n_players=n_players,
        provisional=provisional, first_settlement=_first_settled_forecast_id(session, player.id) == forecast.id,
        kind=question.kind, target_time_utc=question.target_time_utc, tz=station.tz,
        observed_at_utc=settlement.product_ts_utc if question.kind == slate.KIND_HOURLY else None)
