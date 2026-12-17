"""T06 live smoke tests: one real read-only GET (or a few) per weather source through the production adapters.

Not part of the default run (`-m "not live"`). Run by hand before a live round:
    python -m pytest -m live tests/test_weather_live.py -q
They write only to a throwaway SQLite file and send a generic User-Agent (NWS accepts any non-empty one).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.data import acis, awc, iem, nws
from app.data.inputs import refresh_inputs, usable_inputs
from app.data.metar import latest_routine, merge_reports
from app.db import session_scope
from app.stations import get_station
from tests.weather_fakes import make_factory, run_async

pytestmark = pytest.mark.live
USER_AGENT = "called-it-live-test/1.0"


@pytest.fixture
def db(tmp_path):
    engine, factory = make_factory(tmp_path, datetime.now(UTC))
    yield factory
    engine.dispose()


def test_open_meteo_nbm_and_ensembles_are_usable(db) -> None:
    report = run_async(lambda c: refresh_inputs(c, db, stations=("KNYC", "KMDW")))
    assert report.ok, report.errors
    now = datetime.now(UTC)
    for sid in ("KNYC", "KMDW"):
        tomorrow = now.astimezone(ZoneInfo(get_station(sid).tz)).date() + timedelta(days=1)
        with session_scope(db) as session:
            inputs = usable_inputs(session, sid, tomorrow, now)
        assert inputs.usable, inputs.reasons
        assert inputs.ens_families in ("ECMWF+GEFS", "GEFS", "ECMWF")
        assert -40 < inputs.nbm.value_f < 110 and inputs.members_used >= 28


def test_iem_cli_rows(db) -> None:
    now = datetime.now(UTC)
    fetched = run_async(lambda c: iem.fetch_cli_rows(c, db, "KNYC", now.year))
    assert fetched.rows and all(r.station == "KNYC" for r in fetched.rows)
    final = [r for r in fetched.rows if r.is_final_for(r.valid, "America/New_York")]
    assert final and final[-1].valid >= (now - timedelta(days=3)).date()


def test_iem_nbs_run(db) -> None:
    runtime = (datetime.now(UTC) - timedelta(days=1)).replace(hour=6, minute=0, second=0, microsecond=0)
    fetched = run_async(lambda c: iem.fetch_nbs_runs(c, db, ["KNYC", "KMDW"], runtime))
    assert {r.station for r in fetched.runs} == {"KNYC", "KMDW"}
    assert all(r.daytime_max(runtime.date()) is not None for r in fetched.runs)


def test_nws_and_awc_routine_observations(db) -> None:
    now = datetime.now(UTC)
    from_nws = run_async(lambda c: nws.fetch_observations(c, db, "KNYC", now - timedelta(hours=3), now,
                                                          user_agent=USER_AGENT))
    from_awc = run_async(lambda c: awc.fetch_metars(c, db, ["KNYC"], hours=3))
    assert from_nws.reports and from_awc.reports
    latest = latest_routine(merge_reports(from_awc.reports, from_nws.reports), "KNYC", now)
    assert latest is not None and latest.usable and now - latest.obs_time_utc < timedelta(hours=2)
    assert -40 < latest.temp_f < 110


def test_acis_maxt(db) -> None:
    today = datetime.now(UTC).date()
    fetched = run_async(lambda c: acis.fetch_maxt(c, db, "KMDW", today - timedelta(days=5), today))
    assert fetched.maxt.name and any(v is not None for v in fetched.maxt.values.values())
