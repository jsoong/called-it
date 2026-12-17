"""T06 HTTP plumbing and the IEM / NWS / AWC / ACIS adapters, offline (`respx`; fixtures from T01/T03)."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
import respx
from sqlalchemy import func, select

from app.data import acis, awc, iem, nws
from app.data.freshness import load_state
from app.data.http import BACKOFF_SECONDS, TIMEOUT, FetchError, fetch, make_client
from app.data.raw_store import fetch_and_store
from app.db import session_scope
from app.models import RawPayload
from tests.weather_fakes import FIXTURES, SPIKE_TIME, FakeClock, load_fixture, make_factory, no_sleep, run_async

URL = "https://example.test/data"


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


@pytest.fixture
def db(tmp_path):
    engine, factory = make_factory(tmp_path)
    yield factory
    engine.dispose()


def raw_count(factory, source: str | None = None) -> int:
    with session_scope(factory) as session:
        query = select(func.count()).select_from(RawPayload)
        if source:
            query = query.where(RawPayload.source == source)
        return session.scalar(query)


# ======================================================================================================== HTTP
def test_client_uses_spec_timeouts() -> None:
    assert TIMEOUT.connect == 5.0 and TIMEOUT.read == 20.0
    client = make_client()
    assert client.timeout.connect == 5.0 and client.timeout.read == 20.0
    assert client.headers["User-Agent"] == "called-it/1.0" and client.follow_redirects
    asyncio.run(client.aclose())


def test_retries_5xx_with_backoff_then_succeeds() -> None:
    waits: list[float] = []

    async def record_sleep(seconds: float) -> None:
        waits.append(seconds)

    with respx.mock() as router:
        route = router.get(URL).mock(side_effect=[httpx.Response(503), httpx.Response(502),
                                                  httpx.Response(200, json={"ok": True})])
        result = run_async(lambda c: fetch(c, URL, clock=FakeClock(), sleep=record_sleep))
    assert route.call_count == 3 and result.ok and result.json() == {"ok": True} and result.attempts == 3
    assert waits == list(BACKOFF_SECONDS)


def test_5xx_after_all_retries_comes_back_as_a_result() -> None:
    with respx.mock() as router:
        route = router.get(URL).mock(return_value=httpx.Response(500, text="boom"))
        result = run_async(lambda c: fetch(c, URL, sleep=no_sleep))
    assert route.call_count == 3 and result.status == 500 and not result.ok
    with pytest.raises(FetchError) as info:
        result.raise_for_status()
    assert info.value.status == 500 and info.value.result is result


@pytest.mark.parametrize("status", [400, 403, 404, 429])
def test_4xx_is_never_retried(status: int) -> None:
    with respx.mock() as router:
        route = router.get(URL).mock(return_value=httpx.Response(status))
        result = run_async(lambda c: fetch(c, URL, sleep=no_sleep))
    assert route.call_count == 1 and result.status == status


@pytest.mark.parametrize("error", [httpx.ConnectTimeout("t"), httpx.ReadTimeout("t"), httpx.ConnectError("c"),
                                   httpx.RemoteProtocolError("r")])
def test_timeouts_and_dropped_connections_retry_then_raise(error: Exception) -> None:
    with respx.mock() as router:
        route = router.get(URL).mock(side_effect=error)
        with pytest.raises(FetchError) as info:
            run_async(lambda c: fetch(c, URL, sleep=no_sleep))
    assert route.call_count == 3 and info.value.attempts == 3 and info.value.status is None


def test_timeout_then_success() -> None:
    with respx.mock() as router:
        router.get(URL).mock(side_effect=[httpx.ReadTimeout("slow"), httpx.Response(200, text="fine")])
        result = run_async(lambda c: fetch(c, URL, sleep=no_sleep))
    assert result.text == "fine" and result.attempts == 2


def test_result_records_times_url_and_headers() -> None:
    clock = FakeClock()
    with respx.mock() as router:
        router.get(URL, params={"a": "1"}).mock(return_value=httpx.Response(200, text="x",
                                                                            headers={"X-RateLimit-Cost": "5.1"}))
        result = run_async(lambda c: fetch(c, URL, params={"a": 1}, clock=clock))
    assert result.url == URL + "?a=1" and result.started_at == result.fetched_at == SPIKE_TIME
    assert result.header("x-ratelimit-cost") == "5.1" and result.header("nope") is None


def test_fetch_and_store_keeps_every_answer_and_serves_the_cache(db) -> None:
    clock = FakeClock()
    with respx.mock() as router:
        route = router.get(URL).mock(side_effect=[httpx.Response(404, text="gone"), httpx.Response(200, text="{}"),
                                                  httpx.Response(200, text='{"n": 2}')])
        missing = run_async(lambda c: fetch_and_store(c, db, source="test", url=URL, clock=clock, max_age=None))
        first = run_async(lambda c: fetch_and_store(c, db, source="test", url=URL, clock=clock,
                                                    max_age=timedelta(minutes=15)))
        clock.advance(minutes=14)
        cached = run_async(lambda c: fetch_and_store(c, db, source="test", url=URL, clock=clock,
                                                     max_age=timedelta(minutes=15)))
        clock.advance(minutes=2)
        fresh = run_async(lambda c: fetch_and_store(c, db, source="test", url=URL, clock=clock,
                                                    max_age=timedelta(minutes=15)))
    assert route.call_count == 3
    assert missing.result.status == 404 and not missing.from_cache  # stored, but never served as a cache hit
    assert cached.from_cache and cached.raw_payload_id == first.raw_payload_id and cached.result.text == "{}"
    assert fresh.json() == {"n": 2} and not fresh.from_cache
    assert raw_count(db, "test") == 3


# ========================================================================================================= IEM
def _cli_row(product: str, valid: date, high: int | None = 57) -> iem.CliRow:
    return iem.CliRow(station="KNYC", valid=valid, high_f=high, high_time="12:11 AM", product=product,
                      product_ts_utc=iem.cli_product_time(product))


@pytest.mark.parametrize(("product", "valid", "tz", "final"), [
    ("202612162156-KOKX-CDUS41-CLINYC", date(2026, 12, 16), "America/New_York", False),  # 4:56 PM preliminary
    ("202612162234-KLOT-CDUS43-CLIMDW", date(2026, 12, 16), "America/Chicago", False),  # 4:34 PM preliminary
    ("202612170618-KOKX-CDUS41-CLINYC", date(2026, 12, 16), "America/New_York", True),  # overnight final
    ("202612170639-KLOT-CDUS43-CLIMDW", date(2026, 12, 16), "America/Chicago", True),
    ("202612170500-KOKX-CDUS41-CLINYC", date(2026, 12, 16), "America/New_York", True),  # exactly local midnight
    ("202612170459-KOKX-CDUS41-CLINYC", date(2026, 12, 16), "America/New_York", False),  # one minute before
    ("202612170559-KLOT-CDUS43-CLIMDW", date(2026, 12, 16), "America/Chicago", False),  # Chicago midnight = 06Z
])
def test_cli_final_product_rule(product: str, valid: date, tz: str, final: bool) -> None:
    row = _cli_row(product, valid)
    assert row.is_final_for(valid, tz) is final
    assert row.product_id == product and row.high == 57


def test_is_final_for_checks_the_day() -> None:
    row = _cli_row("202612170618-KOKX-CDUS41-CLINYC", date(2026, 12, 16))
    assert not row.is_final_for(date(2026, 12, 15), "America/New_York")


def test_real_preliminary_bulletin_is_not_final_but_the_json_final_is() -> None:
    prelim = iem.cli_product_time("202612162156-KOKX-CDUS41-CLINYC")
    text = iem.parse_cli_text((FIXTURES / "iem" / "cli_prelim_202612162156-KOKX-CDUS41-CLINYC.txt")
                              .read_text(encoding="utf-8"))
    assert text.summary_date == date(2026, 12, 16) and prelim < utc(2026, 12, 17, 5)
    rows = iem.parse_cli_payload(load_fixture("iem/cli_KNYC_2026.json"))
    dec16 = iem.find_cli_row(rows, "KNYC", date(2026, 12, 16))
    assert dec16.is_final_for(date(2026, 12, 16), "America/New_York") and dec16.high == 57


def test_nbs_runs_group_rows_and_give_the_daytime_max() -> None:
    runs = iem.parse_nbs_runs(load_fixture("iem/nbs_2026-12-14T06Z.json"))
    assert [(r.station, r.runtime_utc) for r in runs] == [("KMDW", utc(2026, 12, 14, 6)), ("KNYC", utc(2026, 12, 14, 6))]
    by_station = {r.station: r for r in runs}
    assert by_station["KNYC"].daytime_max(date(2026, 12, 14)) == 64.0
    assert by_station["KMDW"].daytime_max(date(2026, 12, 14)) == 40.0
    assert by_station["KNYC"].daytime_max(date(2026, 12, 25)) is None
    rows = by_station["KNYC"].rows
    assert all(a.ftime_utc < b.ftime_utc for a, b in zip(rows, rows[1:]))


def test_iem_params() -> None:
    assert iem.cli_params("KNYC", 2026) == {"station": "KNYC", "year": 2026}
    assert iem.nbs_params(["KNYC", "KMDW"], utc(2026, 12, 14, 6)) == {
        "station": ["KNYC", "KMDW"], "model": "NBS", "runtime": "2026-12-14T06:00Z"}
    with pytest.raises(ValueError):
        iem.nbs_params([], utc(2026, 12, 14, 6))


def test_cli_fetch_is_cached_15_minutes_per_station(db) -> None:
    clock = FakeClock(utc(2026, 12, 17, 7))
    payload = load_fixture("iem/cli_KNYC_2026.json")
    with respx.mock() as router:
        route = router.get(iem.CLI_ENDPOINT).mock(return_value=httpx.Response(200, json=payload))
        first = run_async(lambda c: iem.fetch_cli_rows(c, db, "KNYC", 2026, clock=clock, sleep=no_sleep))
        clock.advance(minutes=10)
        second = run_async(lambda c: iem.fetch_cli_rows(c, db, "KNYC", 2026, clock=clock, sleep=no_sleep))
        other = run_async(lambda c: iem.fetch_cli_rows(c, db, "KMDW", 2026, clock=clock, sleep=no_sleep))
        clock.advance(minutes=6)
        third = run_async(lambda c: iem.fetch_cli_rows(c, db, "KNYC", 2026, clock=clock, sleep=no_sleep))
    assert route.call_count == 3  # KNYC, KMDW, KNYC after 16 min
    assert not first.from_cache and second.from_cache and not third.from_cache and not other.from_cache
    assert second.raw_payload_id == first.raw_payload_id and len(second.rows) == len(first.rows) == 7
    assert route.calls[0].request.url.params["station"] == "KNYC"
    with session_scope(db) as session:
        state = load_state(session, "iem_cli", "KNYC")
    assert state.raw_payload_id == third.raw_payload_id and state.fetched_at == clock.now


def test_cli_fetch_error_is_stored_and_raised(db) -> None:
    with respx.mock() as router:
        router.get(iem.CLI_ENDPOINT).mock(return_value=httpx.Response(503, text="busy"))
        with pytest.raises(FetchError):
            run_async(lambda c: iem.fetch_cli_rows(c, db, "KNYC", 2026, clock=FakeClock(), sleep=no_sleep))
    assert raw_count(db, "iem_cli") == 1
    with session_scope(db) as session:
        assert load_state(session, "iem_cli", "KNYC") is None


def test_nbs_fetch(db) -> None:
    with respx.mock() as router:
        route = router.get(iem.MOS_ENDPOINT).mock(return_value=httpx.Response(
            200, json=load_fixture("iem/nbs_2026-12-15T06Z.json")))
        fetched = run_async(lambda c: iem.fetch_nbs_runs(c, db, ["KNYC", "KMDW"], utc(2026, 12, 15, 6),
                                                         clock=FakeClock(), sleep=no_sleep))
    assert str(route.calls[0].request.url).count("station=") == 2
    assert {r.station: r.daytime_max(date(2026, 12, 15)) for r in fetched.runs} == {"KNYC": 64.0, "KMDW": 34.0}


# ===================================================================================================== NWS/AWC
def test_nws_fetch_sends_user_agent_and_parses(db) -> None:
    clock = FakeClock()
    with respx.mock() as router:
        route = router.get(nws.OBSERVATIONS_URL.format(station="KNYC")).mock(
            return_value=httpx.Response(200, json=load_fixture("nws/observations_KNYC.json")))
        fetched = run_async(lambda c: nws.fetch_observations(
            c, db, "KNYC", SPIKE_TIME - timedelta(hours=3), SPIKE_TIME, user_agent="called-it-test/1.0",
            clock=clock, sleep=no_sleep))
    request = route.calls[0].request
    assert request.headers["User-Agent"] == "called-it-test/1.0" and request.headers["Accept"] == nws.ACCEPT
    assert request.url.params["start"] == "2026-12-17T11:38:48Z" and request.url.params["end"] == "2026-12-17T14:38:48Z"
    assert len(fetched.reports) == 28 and raw_count(db, "nws_obs") == 1


def test_nws_requires_a_user_agent() -> None:
    with pytest.raises(ValueError):
        nws.nws_headers("  ")


def test_awc_fetch(db) -> None:
    with respx.mock() as router:
        route = router.get(awc.AWC_METAR_URL).mock(
            return_value=httpx.Response(200, json=load_fixture("awc/metar_KNYC_KMDW.json")))
        fetched = run_async(lambda c: awc.fetch_metars(c, db, ["knyc", "KMDW"], hours=30, clock=FakeClock(),
                                                       sleep=no_sleep))
    params = route.calls[0].request.url.params
    assert (params["ids"], params["format"], params["hours"]) == ("KNYC,KMDW", "json", "30")
    assert len(fetched.reports) == 65
    with session_scope(db) as session:
        assert load_state(session, "awc_metar", "KNYC,KMDW").raw_payload_id == fetched.raw_payload_id


# ======================================================================================================== ACIS
def test_parse_acis_fixture() -> None:
    maxt = acis.parse_maxt(load_fixture("acis/stndata_KNYC_2026-12.json"), "KNYC")
    assert maxt.name == "NY CITY CENTRAL PARK" and maxt.maxt(date(2026, 12, 14)) == 65
    assert maxt.maxt(date(2026, 12, 17)) is None  # "M": today isn't over
    assert maxt.maxt(date(2026, 11, 30)) is None and len(maxt.values) == 17
    cli = {r.valid: r.high for r in iem.parse_cli_payload(load_fixture("iem/cli_KNYC_2026.json"))}
    assert all(maxt.maxt(day) == high for day, high in cli.items())


@pytest.mark.parametrize(("payload", "station"), [
    ({"error": "no data available"}, "KNYC"),
    ({"meta": {"sids": ["MDW 3", "KMDW 5"]}, "data": []}, "KNYC"),
    ({"meta": {"sids": ["KNYC 5"]}, "data": [["2026-12-01", "4x"]]}, "KNYC"),
    ({"meta": {"sids": ["KNYC 5"]}, "data": [["2026-12-01"]]}, "KNYC"),
    ({"meta": {"sids": ["KNYC 5"]}}, "KNYC"),
    ([], "KNYC"),
])
def test_parse_acis_rejects_bad_answers(payload, station: str) -> None:
    with pytest.raises(ValueError):
        acis.parse_maxt(payload, station)


def test_acis_fetch(db) -> None:
    with respx.mock() as router:
        route = router.get(acis.ACIS_URL).mock(
            return_value=httpx.Response(200, json=load_fixture("acis/stndata_KMDW_2026-12.json")))
        fetched = run_async(lambda c: acis.fetch_maxt(c, db, "KMDW", date(2026, 12, 1), date(2026, 12, 17),
                                                      clock=FakeClock(), sleep=no_sleep))
    params = route.calls[0].request.url.params
    assert (params["sid"], params["elems"], params["sdate"], params["edate"]) == ("KMDW", "maxt", "2026-12-01",
                                                                                "2026-12-17")
    assert fetched.maxt.maxt(date(2026, 12, 15)) == 33
    with pytest.raises(ValueError):
        acis.stndata_params("KMDW", date(2026, 12, 2), date(2026, 12, 1))
