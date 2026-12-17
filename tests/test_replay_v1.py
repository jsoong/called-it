"""Blind Replay v1 data (T03, SPEC §5.10): the committed JSON, its builder and the offline `--check` gate."""

from __future__ import annotations

import copy
import importlib.util
import json
import math
import sys
from dataclasses import replace
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("build_replay_v1", REPO / "scripts" / "build_replay_v1.py")
assert _spec and _spec.loader
br = importlib.util.module_from_spec(_spec)
sys.modules["build_replay_v1"] = br
_spec.loader.exec_module(br)

JSON_PATH = REPO / "data" / "replay" / "blind_replay_v1.json"
DOC_PATH = REPO / "docs" / "replay_v1_handcheck.md"


@pytest.fixture(scope="module")
def fx():
    return br.load_fixtures()


@pytest.fixture
def doc() -> dict:
    return json.loads(JSON_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def handcheck() -> str:
    return DOC_PATH.read_text(encoding="utf-8")


def phi(z: float) -> float:
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


# ------------------------------------------------------------------------------------------- the committed data
def test_committed_json_passes_check(doc, fx, handcheck) -> None:
    assert br.check_document(doc, fx, handcheck) == []


def test_committed_json_is_a_fresh_build(doc, fx) -> None:
    rebuilt, _ = br.build_document(fx)
    assert rebuilt == doc
    assert br.dump_json(rebuilt) == JSON_PATH.read_text(encoding="utf-8").replace("\r\n", "\n")


def test_shape_badge_and_coverage(doc) -> None:
    assert doc["badge"] == "Dec 14–16 settled NWS highs; NBM MOS"
    assert doc["method"]["raw_sims"] is False
    items = doc["items"]
    assert [i["id"] for i in items] == ["v1-1", "v1-2", "v1-3"]
    assert {i["band"] for i in items} == {"low", "mid", "high"}
    assert {i["station"] for i in items} == {"KNYC", "KMDW"}
    assert all(0.15 <= i["p_ref"] <= 0.85 for i in items)
    assert all(i["date"] in ("2026-12-14", "2026-12-15", "2026-12-16") for i in items)
    for key in ("id", "station", "city", "nbm_f", "nbm_run_label", "threshold_f", "p_ref", "sigma_floor",
                "observed_high_f", "outcome", "date", "cli_product", "sources"):
        assert all(key in i for i in items), key


def test_items_match_hand_computed_values(doc) -> None:
    """Hand check: x̂ from the 06Z NBS txn, T from §5.4, P = 1 − Φ((T − 0.5 − x̂)/2.5), outcome from the CLI high."""
    got = [(i["station"], i["date"], i["nbm_f"], i["threshold_f"], i["observed_high_f"], i["outcome"])
           for i in doc["items"]]
    assert got == [
        ("KNYC", "2026-12-14", 64, 66, 65, 0),  # band low: z = (66 − 0.5 − 64)/2.5 = 0.6
        ("KMDW", "2026-12-14", 40, 40, 38, 0),  # band mid: z = −0.2 (ties with T = 41 at |z| = 0.2 → lower T)
        ("KMDW", "2026-12-15", 34, 33, 33, 1),  # band high: z = −0.6
    ]
    # Normal table: Φ(0.6) = 0.7257, Φ(0.2) = 0.5793.
    assert [round(i["p_ref"], 4) for i in doc["items"]] == [0.2743, 0.5793, 0.7257]
    for item, z in zip(doc["items"], (0.6, -0.2, -0.6), strict=True):
        assert item["p_ref"] == pytest.approx(1 - phi(z), abs=1e-12)
    assert all(i["nbm_run_label"] == "run 06Z" for i in doc["items"])


def test_pre_answer_fields_reveal_no_date_baseline_or_outcome(doc) -> None:
    visible = doc["visible_before_answer"]
    assert set(visible).isdisjoint(br.HIDDEN_UNTIL_ANSWER)
    for item in doc["items"]:
        shown = json.dumps({k: item[k] for k in visible})
        assert "2026" not in shown and "Dec" not in shown
        assert str(item["p_ref"])[:6] not in shown
        assert "observed" not in shown and "outcome" not in shown


def test_handcheck_doc_lists_rows_urls_and_arithmetic(doc, handcheck) -> None:
    for item in doc["items"]:
        assert item["cli_product"] in handcheck
        for url in item["sources"].values():
            assert url in handcheck
        assert f"T = {item['threshold_f']}°F" in handcheck
    assert '"txn": 64.0' in handcheck and '"high": 65' in handcheck
    assert "1 − Φ" in handcheck and "toordinal" in handcheck


# ------------------------------------------------------------------------------------------- candidates + selection
def test_all_six_city_days_are_usable(fx) -> None:
    cands = br.build_candidates(fx)
    assert [(c.station.id, c.target.day) for c in cands] == [
        ("KNYC", 14), ("KMDW", 14), ("KNYC", 15), ("KMDW", 15), ("KNYC", 16), ("KMDW", 16)
    ]
    assert all(c.problem is None for c in cands)
    assert all(c.run_utc.hour == 6 for c in cands)  # 06Z, never the later 12Z run in the fixtures
    assert [c.band for c in cands] == ["low", "mid", "mid", "high", "high", "low"]


def test_selection_is_outcome_blind(fx) -> None:
    """Flip every outcome (move each high across its threshold): the same city-days are chosen."""
    cands = br.build_candidates(fx)
    flipped = [replace(c, observed_high_f=c.pick.threshold_f - 1 if c.outcome else c.pick.threshold_f) for c in cands]
    assert [c.outcome for c in flipped] == [1 - c.outcome for c in cands]
    picked = [(c.station.id, c.target) for c in br.select_items(cands)]
    assert [(c.station.id, c.target) for c in br.select_items(flipped)] == picked


def test_selection_needs_all_bands_and_both_stations(fx) -> None:
    cands = br.build_candidates(fx)
    only_knyc = [c for c in cands if c.station.id == "KNYC"]
    with pytest.raises(ValueError):
        br.select_items(only_knyc)
    no_high = [c for c in cands if c.band != "high"]
    with pytest.raises(ValueError):
        br.select_items(no_high)
    broken = [replace(c, problem="x") if c.band == "low" else c for c in cands]
    with pytest.raises(ValueError):
        br.select_items(broken)


def test_missing_06z_run_falls_back_to_00z(fx) -> None:
    rows = [r for r in fx.nbs_rows if not (r.runtime_utc.hour == 6 and r.runtime_utc.day == 14)]
    cand = br.build_candidate(replace(fx, nbs_rows=rows), br.STATIONS["KNYC"], br.TARGET_DATES[0])
    assert cand.problem is None and cand.run_utc.hour == 0


def test_only_later_runs_fail_closed(fx) -> None:
    rows = [r for r in fx.nbs_rows if r.runtime_utc.hour == 12]
    cand = br.build_candidate(replace(fx, nbs_rows=rows), br.STATIONS["KNYC"], br.TARGET_DATES[0])
    assert cand.problem is not None and "cutoff" in cand.problem


def test_preliminary_cli_is_not_used(fx) -> None:
    rows = [replace(r, product_ts_utc=r.product_ts_utc.replace(day=r.valid.day, hour=21)) for r in fx.cli_rows]
    cand = br.build_candidate(replace(fx, cli_rows=rows), br.STATIONS["KNYC"], br.TARGET_DATES[0])
    assert cand.problem == "CLI row is not final or has no high"


def test_bulletin_disagreement_fails_closed(fx) -> None:
    product = "202612150641-KOKX-CDUS41-CLINYC"
    texts = dict(fx.cli_text)
    texts[product] = texts[product].replace("MAXIMUM         65", "MAXIMUM         66")
    cand = br.build_candidate(replace(fx, cli_text=texts), br.STATIONS["KNYC"], br.TARGET_DATES[0])
    assert cand.problem and "bulletin" in cand.problem


# --------------------------------------------------------------------------------------------- --check catches it
def _mutate(doc: dict, index: int, key: str, value) -> dict:
    bad = copy.deepcopy(doc)
    bad["items"][index][key] = value
    return bad


@pytest.mark.parametrize(
    ("key", "value", "expect"),
    [
        ("p_ref", 0.30, "recomputed"),
        ("outcome", 1, "outcome"),
        ("observed_high_f", 66, "CLI fixture high"),
        ("threshold_f", 65, "§5.4 pick"),
        ("nbm_f", 63, "txn"),
        ("date", "2026-12-17", "outside"),
        ("band", "mid", "band"),
        ("sigma_floor", 2.0, "sigma_floor"),
        ("cli_product", "202612142130-KOKX-CDUS41-CLINYC", "cli_product"),
        ("nbm_run_label", "run 12Z", "point-in-time"),
        ("station", "KLAX", "unknown station"),
        ("p_ref", "0.27", "numbers"),
    ],
)
def test_check_rejects_tampered_item(doc, fx, handcheck, key, value, expect) -> None:
    problems = br.check_document(_mutate(doc, 0, key, value), fx, handcheck)
    assert any(expect in p for p in problems), problems


def test_check_rejects_document_level_problems(doc, fx, handcheck) -> None:
    leaky = copy.deepcopy(doc)
    leaky["visible_before_answer"].append("p_ref")
    assert any("hidden" in p for p in br.check_document(leaky, fx, handcheck))
    short = copy.deepcopy(doc)
    short["items"] = short["items"][:2]
    assert any("list of 3" in p for p in br.check_document(short, fx, handcheck))
    badge = dict(doc, badge="Dec 14–16 settled highs")
    assert any("badge" in p for p in br.check_document(badge, fx, handcheck))
    missing = copy.deepcopy(doc)
    del missing["items"][1]["sources"]
    assert any("missing keys" in p for p in br.check_document(missing, fx, handcheck))
    assert any("hand-check" in p for p in br.check_document(doc, fx, None))
    assert br.check_document([], fx, handcheck) == ["document is not a JSON object"]


def test_check_rejects_stale_json_even_if_self_consistent(doc, fx, handcheck) -> None:
    """A valid-looking item set that is not what the fixtures build (e.g. hand-picked by outcome) fails."""
    cands = br.build_candidates(fx)
    alt = [c for c in cands if (c.station.id, c.target.day) in {("KNYC", 15), ("KMDW", 15), ("KMDW", 16)}]
    other = dict(doc, items=[br.item_dict(c, i) for i, c in enumerate(alt, start=1)])
    problems = br.check_document(other, fx, handcheck)
    assert any("fresh build" in p for p in problems), problems


# ------------------------------------------------------------------------------------------------------- CLI main
def test_main_check_ok_and_fail(tmp_path, doc, capsys) -> None:
    assert br.main(["--check"]) == 0
    assert "OK" in capsys.readouterr().out
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(_mutate(doc, 2, "outcome", 0)), encoding="utf-8")
    assert br.main(["--check", "--output", str(bad), "--handcheck", str(DOC_PATH)]) == 1
    assert "FAIL" in capsys.readouterr().out
    assert br.main(["--check", "--output", str(tmp_path / "missing.json")]) == 1


def test_main_build_is_deterministic(tmp_path) -> None:
    out, hc = tmp_path / "replay.json", tmp_path / "handcheck.md"
    assert br.main(["--output", str(out), "--handcheck", str(hc)]) == 0
    assert out.read_text(encoding="utf-8") == JSON_PATH.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert hc.read_text(encoding="utf-8") == DOC_PATH.read_text(encoding="utf-8").replace("\r\n", "\n")


# ---------------------------------------------------------------------------------------------- fixture trimming
def test_trim_helpers() -> None:
    from datetime import UTC, date, datetime

    when = datetime(2026, 12, 17, 14, tzinfo=UTC)
    cli = br.trim_cli_payload(
        {"results": [{"valid": "2026-12-09"}, {"valid": "2026-12-10"}, {"valid": "2026-12-16"},
                     {"valid": "2026-12-17"}], "generated_at": "g"},
        "u", when,
    )
    assert [r["valid"] for r in cli["results"]] == ["2026-12-10", "2026-12-16"]
    assert cli["_fixture"]["fetched_utc"] == "2026-12-17T14:00:00Z"
    nbs = br.trim_nbs_payload(
        {"schema": {"fields": [{"name": "txn"}, {"name": "wdr"}]},
         "data": [{"model": "NBS", "ftime_utc": "2026-12-15T12:00:00.000", "txn": 1, "wdr": 2},
                  {"model": "NBS", "ftime_utc": "2026-12-15T15:00:00.000", "txn": 3}]},
        "u", when, date(2026, 12, 14),
    )
    assert len(nbs["data"]) == 1 and "wdr" not in nbs["data"][0]
    assert nbs["schema"]["fields"] == [{"name": "txn"}]
    text = br.trim_cli_text("HEAD  \nTEMPERATURE (F)\n  MAXIMUM 50\n\nPRECIPITATION (IN)\n  YESTERDAY 0.1\n")
    assert text == "HEAD\nTEMPERATURE (F)\n  MAXIMUM 50\n"
