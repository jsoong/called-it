"""IEM parsing (`app/data/iem.py`) and local-midnight helpers against the recorded T03 fixtures (offline)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from app.data import iem
from app.timeutil import as_utc, iso_utc, local_midnight_utc, next_local_midnight_utc

FIX = Path(__file__).parent / "fixtures" / "iem"


def load(name: str) -> dict:
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


# ------------------------------------------------------------------------------------------------ fixtures sanity
def test_fixture_files_are_small_and_present() -> None:
    names = {p.name for p in FIX.iterdir()}
    assert {"cli_KNYC_2026.json", "cli_KMDW_2026.json"} <= names
    assert {f"nbs_2026-12-{d}T{h}Z.json" for d in (14, 15, 16) for h in ("00", "06", "12")} <= names
    assert sum(1 for n in names if n.startswith("cli_text_")) == 6
    for path in FIX.iterdir():
        assert path.stat().st_size < 300_000, path.name


# ------------------------------------------------------------------------------------------------------- timeutil
def test_next_local_midnight_in_december() -> None:
    assert next_local_midnight_utc(date(2026, 12, 14), "America/New_York") == utc(2026, 12, 15, 5)
    assert next_local_midnight_utc(date(2026, 12, 14), "America/Chicago") == utc(2026, 12, 15, 6)
    assert local_midnight_utc(date(2026, 12, 14), "America/New_York") == utc(2026, 12, 14, 5)


def test_as_utc_rejects_naive_and_iso_format() -> None:
    with pytest.raises(ValueError):
        as_utc(datetime(2026, 12, 14, 6))
    assert iso_utc(utc(2026, 12, 14, 6)) == "2026-12-14T06:00:00Z"


# ------------------------------------------------------------------------------------------------------------ CLI
def test_cli_product_time_parses_utc_prefix() -> None:
    assert iem.cli_product_time("202612150641-KOKX-CDUS41-CLINYC") == utc(2026, 12, 15, 6, 41)


@pytest.mark.parametrize("bad", ["", "KOKX-CLINYC", "2026121506-KOKX", "20261215064X-KOKX"])
def test_cli_product_time_rejects_malformed(bad: str) -> None:
    with pytest.raises(ValueError):
        iem.cli_product_time(bad)


def test_parse_cli_fixture_rows() -> None:
    rows = iem.parse_cli_payload(load("cli_KNYC_2026.json"))
    row = iem.find_cli_row(rows, "KNYC", date(2026, 12, 14))
    assert row is not None
    assert (row.high_f, row.high_time, row.product) == (65, "1141 PM", "202612150641-KOKX-CDUS41-CLINYC")
    assert row.product_ts_utc == utc(2026, 12, 15, 6, 41)
    assert iem.find_cli_row(rows, "KMDW", date(2026, 12, 14)) is None
    highs = {r.valid: r.high_f for r in rows if r.valid >= date(2026, 12, 14)}
    assert highs == {date(2026, 12, 14): 65, date(2026, 12, 15): 65, date(2026, 12, 16): 57}
    kmdw = {r.valid: r.high_f for r in iem.parse_cli_payload(load("cli_KMDW_2026.json"))}
    assert [kmdw[date(2026, 12, d)] for d in (14, 15, 16)] == [38, 33, 32]


def _row(product: str, valid: str = "2026-12-14", high: object = 50) -> iem.CliRow:
    payload = {"results": [{"station": "KNYC", "valid": valid, "high": high, "product": product}]}
    return iem.parse_cli_payload(payload)[0]


def test_missing_high_is_none_never_guessed() -> None:
    assert _row("202612150641-KOKX-CDUS41-CLINYC", high="M").high_f is None
    assert _row("202612150641-KOKX-CDUS41-CLINYC", high=None).high_f is None
    assert _row("202612150641-KOKX-CDUS41-CLINYC", high=True).high_f is None


@pytest.mark.parametrize(
    ("product", "tz", "final"),
    [
        ("202612142130-KOKX-CDUS41-CLINYC", "America/New_York", False),  # afternoon preliminary
        ("202612150459-KOKX-CDUS41-CLINYC", "America/New_York", False),  # one minute before midnight EST
        ("202612150500-KOKX-CDUS41-CLINYC", "America/New_York", True),  # exactly midnight EST
        ("202612150641-KOKX-CDUS41-CLINYC", "America/New_York", True),
        ("202612150559-KLOT-CDUS43-CLIMDW", "America/Chicago", False),  # 23:59 CST
        ("202612150600-KLOT-CDUS43-CLIMDW", "America/Chicago", True),
    ],
)
def test_final_cli_rule(product: str, tz: str, final: bool) -> None:
    row = _row(product)
    assert iem.is_final_cli(row, tz) is final
    assert iem.settled_high(row, tz) == (50 if final else None)


def test_settled_high_waits_for_missing_value() -> None:
    assert iem.settled_high(_row("202612150641-KOKX-CDUS41-CLINYC", high="M"), "America/New_York") is None


def test_parse_cli_text_fixtures() -> None:
    text = (FIX / "cli_text_202612150641-KOKX-CDUS41-CLINYC.txt").read_text(encoding="utf-8")
    assert iem.parse_cli_text(text) == iem.CliText(summary_date=date(2026, 12, 14), maximum_f=65)
    text = (FIX / "cli_text_202612160635-KLOT-CDUS43-CLIMDW.txt").read_text(encoding="utf-8")
    assert iem.parse_cli_text(text) == iem.CliText(summary_date=date(2026, 12, 15), maximum_f=33)


def test_parse_cli_text_missing_values() -> None:
    assert iem.parse_cli_text("nothing here") == iem.CliText(None, None)
    text = "SUMMARY FOR DECEMBER 14 2026...\nTEMPERATURE (F)\n YESTERDAY\n  MAXIMUM         MM\n"
    assert iem.parse_cli_text(text).maximum_f is None
    assert iem.parse_cli_text("CLIMATE SUMMARY FOR DECEMBER 1 2026\nTEMPERATURE (F)\n  MAXIMUM   -3  6:00 AM\n") \
        == iem.CliText(date(2026, 12, 1), -3)


# ------------------------------------------------------------------------------------------------------------ NBS
def all_nbs_rows() -> list[iem.NbsRow]:
    rows: list[iem.NbsRow] = []
    for path in sorted(FIX.glob("nbs_*.json")):
        rows.extend(iem.parse_nbs_payload(json.loads(path.read_text(encoding="utf-8"))))
    return rows


def test_nbs_runs_and_daytime_max() -> None:
    rows = all_nbs_rows()
    runs = sorted({r.runtime_utc for r in rows if r.station == "KNYC"})
    assert [r.hour for r in runs] == [0, 6, 12] * 3
    row = iem.nbs_daytime_max(rows, "KNYC", utc(2026, 12, 14, 6), date(2026, 12, 14))
    assert row is not None
    assert (row.ftime_utc, row.txn_f, row.xnd_f) == (utc(2026, 12, 15), 64.0, 1.0)
    got = {
        (s, d): iem.nbs_daytime_max(rows, s, utc(2026, 12, d, 6), date(2026, 12, d)).txn_f
        for s in ("KNYC", "KMDW") for d in (14, 15, 16)
    }
    assert got == {
        ("KNYC", 14): 64.0, ("KNYC", 15): 64.0, ("KNYC", 16): 46.0,
        ("KMDW", 14): 40.0, ("KMDW", 15): 34.0, ("KMDW", 16): 33.0,
    }
    assert iem.nbs_daytime_max(rows, "KNYC", utc(2026, 12, 14, 7), date(2026, 12, 14)) is None


def test_nbs_n_x_is_null_and_txn_alternates_max_min() -> None:
    rows = iem.parse_nbs_payload(load("nbs_2026-12-14T06Z.json"))
    raw = load("nbs_2026-12-14T06Z.json")["data"]
    assert all(r["n_x"] is None for r in raw)
    with_txn = [r for r in rows if r.txn_f is not None and r.station == "KNYC"]
    assert [r.ftime_utc.hour for r in with_txn] == [0, 12]
    assert with_txn[0].txn_f > with_txn[1].txn_f  # 00Z = daytime max, 12Z = overnight min


def test_parse_nbs_skips_other_models_and_non_numbers() -> None:
    payload = {"data": [
        {"model": "GFS", "station": "KNYC", "runtime_utc": "2026-12-14T06:00:00.000",
         "ftime_utc": "2026-12-15T00:00:00.000", "txn": 50},
        {"model": "NBS", "station": "KNYC", "runtime_utc": "2026-12-14T06:00:00.000",
         "ftime_utc": "2026-12-15T00:00:00.000", "txn": "M", "tmp": None},
    ]}
    rows = iem.parse_nbs_payload(payload)
    assert len(rows) == 1 and rows[0].txn_f is None and rows[0].tmp_f is None


@pytest.mark.parametrize(
    ("hours", "expected"),
    [
        ([0, 6, 12], 6),  # the later 12Z run is lookahead: never used
        ([0, 12], 0),
        ([7, 8], 7),  # cutoff is inclusive (13:00 − 6 h)
        ([12, 18], None),
        ([], None),
    ],
)
def test_select_replay_run_point_in_time(hours: list[int], expected: int | None) -> None:
    runs = [utc(2026, 12, 14, h) for h in hours]
    got = iem.select_replay_run(runs, date(2026, 12, 14))
    assert got == (utc(2026, 12, 14, expected) if expected is not None else None)


def test_select_replay_run_rejects_stale_runs() -> None:
    target = date(2026, 12, 14)
    assert iem.replay_run_cutoff_utc(target) == utc(2026, 12, 14, 7)
    assert iem.select_replay_run([utc(2026, 12, 13, 19)], target) == utc(2026, 12, 13, 19)  # 12 h: ok
    assert iem.select_replay_run([utc(2026, 12, 13, 18)], target) is None  # 13 h: too old


def test_urls() -> None:
    assert iem.cli_json_url("KNYC", 2026) == "https://mesonet.agron.iastate.edu/json/cli.py?station=KNYC&year=2026"
    assert iem.nbs_mos_url(["KNYC", "KMDW"], utc(2026, 12, 14, 6)) == (
        "https://mesonet.agron.iastate.edu/api/1/mos.json?station=KNYC&station=KMDW&model=NBS"
        "&runtime=2026-12-14T06:00Z"
    )
    assert iem.nwstext_url("X").endswith("/api/1/nwstext/X")
    with pytest.raises(ValueError):
        iem.nbs_mos_url([f"K{i:03d}" for i in range(7)], utc(2026, 12, 14, 6))
