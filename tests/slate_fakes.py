"""Test helpers for the live slate and play service (T07): store weather inputs directly (no HTTP) from the recorded
T01 fixtures, optionally reshaped, plus small factories for players, questions, snapshots and model snapshots.

The Open-Meteo fixtures cover Dec 17–19, 2026 local time (72 hourly values from local midnight Dec 17) for KNYC and
KMDW, so slate tests target those days. Freshness depends only on the `FetchState` times written here.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.data import openmeteo as om
from app.data.freshness import FetchState, save_state
from app.data.inputs import NBM_SOURCE, RAW_ENSEMBLE, RAW_FORECAST, family_source
from app.data.metar import make_metar
from app.data.observations import ObservationRecord, save_observation
from app.data.raw_store import store_raw_payload
from app.models import ForecastSnapshot, ModelSnapshot, Player, Question
from tests.weather_fakes import load_fixture

DEC17, DEC18, DEC19 = date(2026, 12, 17), date(2026, 12, 18), date(2026, 12, 19)
FAMILY_FILES = {"ECMWF": "ecmwf_ifs025", "GEFS": "gfs025"}

Transform = Callable[[str, float], float]  # (local time stamp "2026-12-18T06:00", °F) → °F


def utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=UTC)


def _reshape(series: list[Any], times: list[str], transform: Transform | None) -> list[Any]:
    if transform is None:
        return series
    return [v if v is None else round(transform(t, float(v)), 1) for t, v in zip(times, series)]


def seed_nbm(session: Session, station: str, at: datetime, *, run_utc: datetime | None | str = "auto",
             transform: Transform | None = None, model: str = om.NBM_MODEL) -> int:
    """Store the station's NBM fixture (optionally reshaped) as a successful fetch at `at`; returns the payload id.
    `run_utc="auto"` labels it with the hour two hours before `at` (a settled run)."""
    rel = f"openmeteo/nbm_{station}.json" if model == om.NBM_MODEL else f"openmeteo/fallback_{model}_{station}.json"
    payload = copy.deepcopy(load_fixture(rel))
    hourly = payload["hourly"]
    hourly["temperature_2m"] = _reshape(hourly["temperature_2m"], hourly["time"], transform)
    row = store_raw_payload(session, source=RAW_FORECAST, url=om.FORECAST_URL, body=payload, fetched_at=at,
                            http_status=200, params={"station": station, "model": model, "at": at.isoformat()})
    if run_utc == "auto":
        run_utc = (at - timedelta(hours=2)).replace(minute=0, second=0, microsecond=0) if model == om.NBM_MODEL \
            else None
    save_state(session, FetchState(NBM_SOURCE, station, at, row.id, model=model, run_utc=run_utc), at)
    return row.id


def seed_family(session: Session, station: str, family: str, at: datetime, *, cycle_utc: datetime | None | str = "auto",
                transform: Transform | None = None, member_transform: Callable[[str, str, float], float] | None = None
                ) -> int:
    """Store one ensemble family fixture as a successful fetch at `at`. `cycle_utc="auto"` = 6 h before `at`.
    `member_transform(column, local time, °F)` reshapes individual members."""
    payload = copy.deepcopy(load_fixture(f"openmeteo/ensemble_{FAMILY_FILES[family]}_{station}.json"))
    hourly = payload["hourly"]
    columns = [k for k in hourly if k.startswith("temperature_2m")]
    for column in columns:
        values = _reshape(hourly[column], hourly["time"], transform)
        if member_transform is not None:
            values = [v if v is None else round(member_transform(column, t, float(v)), 1)
                      for t, v in zip(hourly["time"], values)]
        hourly[column] = values
    row = store_raw_payload(session, source=RAW_ENSEMBLE, url=om.ENSEMBLE_URL, body=payload, fetched_at=at,
                            http_status=200, params={"station": station, "family": family, "at": at.isoformat()})
    if cycle_utc == "auto":
        cycle_utc = (at - timedelta(hours=6)).replace(minute=0, second=0, microsecond=0)
    fam = om.family_by_label(family)
    save_state(session, FetchState(family_source(fam), station, at, row.id, model=fam.api_model, run_utc=cycle_utc,
                                   members=len(columns)), at)
    return row.id


def seed_weather(session: Session, station: str, at: datetime, *, families: tuple[str, ...] = ("ECMWF", "GEFS"),
                 nbm_transform: Transform | None = None, run_utc: datetime | None | str = "auto",
                 nbm_model: str = om.NBM_MODEL) -> None:
    """NBM + the given ensemble families for `station`, all fetched at `at`."""
    seed_nbm(session, station, at, run_utc=run_utc, transform=nbm_transform, model=nbm_model)
    for family in families:
        seed_family(session, station, family, at)


def seed_all(session: Session, at: datetime, **kwargs: Any) -> None:
    """`seed_weather` for both game stations."""
    for station in ("KNYC", "KMDW"):
        seed_weather(session, station, at, **kwargs)


def tgroup(temp_c_tenths: int) -> str:
    """The temperature-only T-group for tenths of °C: `22` → `T0022`, `-6` → `T1006`."""
    return f"T{1 if temp_c_tenths < 0 else 0}{abs(temp_c_tenths):03d}"


def metar_body(obs_time: datetime, temp_c_tenths: int, *, routine: bool = True, dew: str = "1050") -> str:
    """A KNYC-style report body after the station id: `171351Z AUTO … RMK AO2 SLP261 T00221050` (a special has no SLP
    group; `dew=""` leaves the T-group without its dew point)."""
    slp = " SLP261" if routine else ""
    return (f"{obs_time.astimezone(UTC):%d%H%M}Z AUTO 24005KT 10SM CLR 02/M04 A3032 RMK AO2{slp} "
            f"{tgroup(temp_c_tenths)}{dew}")


def seed_obs(session: Session, at: datetime, *, temp_c_tenths: int = 22, obs_time: datetime | None = None,
             station: str = "KNYC") -> ObservationRecord:
    """Store a routine KNYC observation fetched at `at` (observed 30 min earlier unless `obs_time` is given) as the
    station's latest observation, with its AWC raw payload."""
    obs_time = obs_time or at - timedelta(minutes=30)
    raw = f"METAR {station} {metar_body(obs_time, temp_c_tenths)}"
    payload = [{"icaoId": station, "obsTime": int(obs_time.timestamp()), "metarType": "METAR", "rawOb": raw}]
    row = store_raw_payload(session, source="awc_metar", url="https://aviationweather.gov/api/data/metar",
                            body=payload, fetched_at=at, http_status=200, params={"ids": station, "at": at.isoformat()})
    record = ObservationRecord.of(make_metar(station, obs_time, raw, "awc_metar"), row.id, at)
    save_observation(session, record, at)
    return record


def morning_max(day: date, hour: int = 7, value: float = 70.0) -> Transform:
    """NBM reshaper: a spike of `value` °F at `hour` local on `day` (trips the cold-front guard)."""
    stamp = f"{day.isoformat()}T{hour:02d}:00"
    return lambda t, v: value if t == stamp else v


def shift(delta_f: float) -> Transform:
    """Reshaper: every value moved by `delta_f` °F."""
    return lambda t, v: v + delta_f


# ------------------------------------------------------------------------------------------------- row factories
def add_player(session: Session, *, channel: str = "web", tester: bool = False, token: str | None = None) -> Player:
    player = Player(channel=channel, is_tester=tester, status="active",
                    web_token=token if channel == "web" else None)
    session.add(player)
    session.flush()
    return player


def add_question(session: Session, *, code: str = "D1", station: str = "KNYC", target: date = DEC18,
                 threshold: int = 46, opens_at: datetime | None = None, deadline: datetime | None = None,
                 status: str = "open", shadow: bool = False, band: str = "mid") -> Question:
    """A daily question with explicit times (default: opened Dec 17 17:00Z, locks Dec 18 noon ET = 17:00Z)."""
    question = Question(code=code, kind="daily_high", station=station, target_date=target, target_time_utc=None,
                        threshold_f=threshold, band=band, opens_at=opens_at or utc(2026, 12, 17, 17),
                        lock_deadline=deadline or utc(2026, 12, 18, 17), status=status, is_shadow=shadow,
                        continuity=0.5, created_at=opens_at or utc(2026, 12, 17, 17))
    session.add(question)
    session.flush()
    return question


def add_snapshot(session: Session, question: Question, created_at: datetime, *, nbm: float = 41.0,
                 p_ref: float = 0.5, k: int | None = 41, m: int = 82, families: str = "ECMWF+GEFS",
                 run_utc: datetime | None = None, model: str | None = "ncep_nbm_conus",
                 argmax_utc: datetime | None = None) -> ForecastSnapshot:
    """A snapshot with hand-picked numbers (`k=None` → no raw members, Normal form)."""
    count = session.query(ForecastSnapshot).filter_by(question_id=question.id).count()
    snapshot = ForecastSnapshot(
        created_at=created_at, question_id=question.id, version=count + 1, nbm_run_utc=run_utc,
        nbm_fetched_at=created_at, nbm_value_f=nbm, nbm_model=model, nbm_argmax_utc=argmax_utc,
        ens_families=families if k is not None else "NONE", ens_cycles=None, ens_fetched_at=None,
        members_used=m if k is not None else 0, method="members" if k is not None else "normal", p_ref=p_ref,
        p_raw=(k / m) if k is not None else None, k_raw=k, m_raw=m if k is not None else 0, sigma_a=1.0,
        sigma_floor=2.5, inter_model_gap_f=None, input_hash=f"hash-{question.id}-{count + 1}", raw_payload_ids=None)
    session.add(snapshot)
    session.flush()
    return snapshot


def add_model_snapshot(session: Session, question: Question, model_id: str, p: float | None,
                       model_ts: datetime) -> ModelSnapshot:
    row = ModelSnapshot(question_id=question.id, model_id=model_id, input_hash="h", p=p, model_ts=model_ts,
                        created_at=model_ts)
    session.add(row)
    session.flush()
    return row
