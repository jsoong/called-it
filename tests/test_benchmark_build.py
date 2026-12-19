"""Benchmark build (T20, BENCH-1…BENCH-6): the committed JSON, the point-in-time contract in the build, the 2 × 2
arms (populated or explicitly missing), fail-closed inputs and the Nebius arm runner (offline fakes only)."""

from __future__ import annotations

import copy
import importlib.util
import json
import re
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from app.core import benchmark as bm

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("build_benchmark", REPO / "scripts" / "build_benchmark.py")
assert _spec and _spec.loader
bb = importlib.util.module_from_spec(_spec)
sys.modules["build_benchmark"] = bb
_spec.loader.exec_module(bb)

D1 = date(2026, 12, 1)


@pytest.fixture(scope="module")
def stored_inputs():
    return bb.load_inputs()


@pytest.fixture()
def inputs(stored_inputs):
    return copy.deepcopy(stored_inputs)


@pytest.fixture(scope="module")
def committed() -> dict:
    return json.loads(bb.RESULTS_PATH.read_text(encoding="utf-8"))


def _uniform_answer() -> str:
    return json.dumps({"probabilities": [0.05] * 20})


# --------------------------------------------------------------------------------------------- committed files
def test_committed_results_rebuild_exactly_and_pass_point_in_time() -> None:
    assert bb.check() == []


def test_committed_results_cover_g16_and_four_stations(committed) -> None:
    assert committed["schema"] == bb.SCHEMA and committed["title"] == "Preliminary benchmark (G = 16 dates, Dec 1–16, 2026)"
    rows = committed["rows"]
    assert len(rows) == 64 and {r["station"] for r in rows} == {"KNYC", "KMDW", "KMIA", "KLAX"}
    assert sorted({r["date"] for r in rows}) == [(D1 + timedelta(days=n)).isoformat() for n in range(16)]
    assert committed["design"]["g"] == 16 and committed["design"]["bootstrap_resamples"] == 10_000


def test_every_committed_row_uses_the_00z_run_and_the_13z_evaluation(committed) -> None:
    for row in committed["rows"]:
        target = date.fromisoformat(row["date"])
        assert row["eval_ts_utc"] == f"{row['date']}T13:00Z"
        assert row["nbs_run_utc"] == f"{row['date']}T00:00Z" and row["point_in_time_ok"] is True
        run = datetime.fromisoformat(row["nbs_run_utc"].replace("Z", "+00:00"))
        bm.assert_point_in_time(run, bm.eval_ts_utc(target))
    assert committed["point_in_time"] == {**committed["point_in_time"], "rows_checked": 64, "violations": 0}


def test_all_four_arms_are_populated_or_explicitly_missing(committed) -> None:
    arms = {(a["row"], a["column"]): a for a in committed["arms"]}
    assert set(arms) == {("no_info", "baselines"), ("info", "baselines"), ("no_info", "models"), ("info", "models")}
    by_id = {a["id"]: a for a in committed["arms"]}
    for arm_id in ("noinfo_climatology", "info_stat_bc", "info_stat_raw"):
        assert by_id[arm_id]["status"] == "ok" and by_id[arm_id]["rps"]["n"] == 64 and by_id[arm_id]["rps"]["g"] == 16
    assert by_id["info_stat_bc"]["primary"] is True
    for arm_id in ("noinfo_models", "info_models"):
        assert by_id[arm_id]["status"] == "missing" and by_id[arm_id]["reason"] and by_id[arm_id]["rps"] is None
    assert committed["models"] == []  # no Nebius model ran: nothing to flag, nothing invented
    assert not any(k.startswith(("noinfo_model:", "info_model:")) for r in committed["rows"] for k in r["arms"])


def test_committed_row_scores_recompute_from_their_stored_probabilities(committed) -> None:
    for row in committed["rows"]:
        for arm in row["arms"].values():
            assert sum(arm["probs"]) == pytest.approx(1.0, abs=2e-3)  # rounded to 4 places
            assert bm.rps(arm["probs"], row["outcome_bin"]) == pytest.approx(arm["rps"], abs=2e-3)
            assert bm.brier(arm["p_ge_center"], row["outcome_ge_center"]) == pytest.approx(arm["brier"], abs=1e-3)
        bins = bm.Bins(row["center_f"])
        assert bins.index_of(row["observed_high_f"]) == row["outcome_bin"]
        assert row["outcome_ge_center"] == int(row["observed_high_f"] >= row["center_f"])


def test_caveats_citations_and_edge_rule(committed) -> None:
    text = " ".join(committed["caveats"])
    assert "G = 16" in text and "under-cover" in text and "n_eff" in text and "excludes zero" in text
    assert [c["arxiv"] for c in committed["citations"]] == ["2512.16030", "2510.17638", "2604.04220", "2609.23969"]
    assert all(c["url"] == f"https://arxiv.org/abs/{c['arxiv']}" for c in committed["citations"])
    for comp in committed["comparisons"]:
        if comp.get("status") == "missing":
            continue
        for metric in ("rps", "brier"):
            m = comp[metric]
            claimed = m["verdict"] != "no clear difference"
            assert claimed == (m["ci_low"] > 0 or m["ci_high"] < 0)


def test_inputs_file_is_trimmed_and_attributed() -> None:
    raw = bb.INPUTS_PATH.read_text(encoding="utf-8")
    assert len(raw.encode()) < 300_000
    doc = json.loads(raw)
    assert set(doc["stations"]) == set(bb.BENCH_STATIONS) and "NOAA" in doc["_about"]["attribution"]
    for block in doc["stations"].values():
        for d in block["acis_maxt"]:  # climatology windows (Nov 24 – Dec 23, 1996–2025) or Nov 1 – Dec 16, 2026
            assert ("1996" <= d[:4] <= "2025" and "11-24" <= d[5:] <= "12-23") or "2026-11-01" <= d <= "2026-12-16"
        assert max(block["acis_maxt"]) == "2026-12-16" and min(block["nbs_00z"]) == "2026-11-01"
        assert sorted(block["cli"]) == [(D1 + timedelta(days=n)).isoformat() for n in range(16)]


def test_results_have_no_phone_shaped_text() -> None:
    text = bb.RESULTS_PATH.read_text(encoding="utf-8") + bb.INPUTS_PATH.read_text(encoding="utf-8")
    assert not re.search(r"\+1\d{10}", text)
    assert not re.search(r"(?<!\d)(?:\+?1[-.\s])?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)", text)


# --------------------------------------------------------------------------------- point in time in the build
def test_build_stops_when_the_target_run_is_not_the_00z_run(inputs) -> None:
    nbs = inputs.nbs["KNYC"][D1]
    inputs.nbs["KNYC"][D1] = bb.NbsMax(datetime(2026, 12, 1, 12, 0, tzinfo=UTC), nbs.txn_f)  # the 12Z run
    with pytest.raises(bm.PointInTimeError):
        bb.build_row(inputs, bb.ModelAnswers(), "KNYC", D1)


@pytest.mark.parametrize("run", [datetime(2026, 12, 1, 6, 0, tzinfo=UTC),  # passes the 6 h rule, not pre-registered
                                 datetime(2026, 11, 30, 18, 0, tzinfo=UTC)])  # an older run
def test_build_uses_only_the_preregistered_00z_run(inputs, run: datetime) -> None:
    inputs.nbs["KNYC"][D1] = bb.NbsMax(run, inputs.nbs["KNYC"][D1].txn_f)
    with pytest.raises(bm.PointInTimeError, match="not the 00Z run"):
        bb.build_row(inputs, bb.ModelAnswers(), "KNYC", D1)


def test_build_stops_when_a_window_run_is_too_late(inputs) -> None:
    past = date(2026, 11, 20)
    nbs = inputs.nbs["KMDW"][past]
    inputs.nbs["KMDW"][past] = bb.NbsMax(datetime(2026, 12, 1, 8, 0, tzinfo=UTC), nbs.txn_f)  # issued 08Z Dec 1
    with pytest.raises(bm.PointInTimeError, match="after the evaluation time"):
        bb.build_row(inputs, bb.ModelAnswers(), "KMDW", D1)


def test_check_reports_a_rebuild_failure(tmp_path, inputs) -> None:
    doc = json.loads(bb.INPUTS_PATH.read_text(encoding="utf-8"))
    doc["stations"]["KLAX"]["nbs_00z"]["2026-12-05"]["runtime_utc"] = "2026-12-05T12:00:00Z"
    bad = tmp_path / "inputs.json"
    bad.write_text(json.dumps(doc), encoding="utf-8")
    problems = bb.check(inputs_path=bad, answers_path=tmp_path / "none.json")
    assert problems and "rebuild failed" in problems[0]


def test_check_notices_an_edited_result(tmp_path, committed) -> None:
    edited = copy.deepcopy(committed)
    edited["arms"][0]["rps"]["mean"] = 0.01
    path = tmp_path / "prelim.json"
    path.write_text(json.dumps(edited), encoding="utf-8")
    assert bb.check(results_path=path, answers_path=tmp_path / "none.json") == [
        "prelim.json differs from a rebuild of the stored inputs"]


# ------------------------------------------------------------------------------------------------ fail closed
def test_cli_and_acis_disagreeing_stops_the_build(inputs) -> None:
    inputs.acis["KMIA"][D1] = (inputs.acis["KMIA"][D1] or 0) + 1
    with pytest.raises(bb.BuildError, match="ACIS"):
        bb.build_row(inputs, bb.ModelAnswers(), "KMIA", D1)


def test_a_preliminary_cli_is_dropped_not_scored(inputs) -> None:
    row = inputs.cli["KNYC"][D1]
    inputs.cli["KNYC"][D1] = bb.CliHigh(row.high_f, "202612012156-KOKX-CDUS41-CLINYC")  # 4:56 PM, same day
    built = bb.build_row(inputs, bb.ModelAnswers(), "KNYC", D1)
    assert built["observed_high_f"] is None and built["dropped"] == "no final CLI high" and built["arms"] == {}
    doc = bb.build_document(inputs, bb.ModelAnswers())
    assert doc["dropped"] == [{"station": "KNYC", "date": "2026-12-01", "reason": "no final CLI high"}]
    assert doc["point_in_time"]["rows_scored"] == 63 and doc["arms"][0]["rps"]["n"] == 63


def test_missing_nbs_leaves_only_climatology_for_that_row(inputs) -> None:
    inputs.nbs["KLAX"][D1] = None
    built = bb.build_row(inputs, bb.ModelAnswers(), "KLAX", D1)
    assert set(built["arms"]) == {"noinfo_climatology"} and built["point_in_time_ok"] is None
    doc = bb.build_document(inputs, bb.ModelAnswers())
    assert doc["point_in_time"]["rows_checked"] == 63 and doc["point_in_time"]["rows_scored"] == 64


def test_too_few_error_pairs_leave_the_statistical_arm_missing(inputs) -> None:
    for d in bm.error_window(D1)[:11]:  # 30 − 11 = 19 pairs left (one day may already be missing)
        inputs.acis["KNYC"][d] = None
    built = bb.build_row(inputs, bb.ModelAnswers(), "KNYC", D1)
    assert built["error_pairs"] < bm.MIN_ERROR_PAIRS and set(built["arms"]) == {"noinfo_climatology"}


def test_center_and_bins_come_from_climatology_not_the_forecast(inputs) -> None:
    before = bb.build_row(inputs, bb.ModelAnswers(), "KMDW", D1)
    inputs.nbs["KMDW"][D1] = bb.NbsMax(inputs.nbs["KMDW"][D1].runtime_utc, 99.0)
    after = bb.build_row(inputs, bb.ModelAnswers(), "KMDW", D1)
    assert before["center_f"] == after["center_f"] and before["outcome_bin"] == after["outcome_bin"]
    assert before["arms"]["noinfo_climatology"] == after["arms"]["noinfo_climatology"]
    assert before["arms"]["info_stat_bc"] != after["arms"]["info_stat_bc"]


# -------------------------------------------------------------------------------------------- Nebius arms
def _answers_for(models, answer_text: str, *, skip=()) -> bb.ModelAnswers:
    answers = bb.ModelAnswers(models=list(models))
    for model in models:
        for kind in ("no_info", "info"):
            for target in bb.TARGET_DATES:
                for station in bb.BENCH_STATIONS:
                    if (kind, station, target) in skip:
                        continue
                    answers.answers[(kind, model.id, station, target)] = bm.parse_bin_answer(answer_text)
    return answers


def test_model_arms_fill_the_grid_and_compare(inputs) -> None:
    models = [bb.ModelInfo("meta/llama-x", "Llama X", date(2025, 4, 1)),
              bb.ModelInfo("qwen/qwen-y", "Qwen Y", date(2026, 12, 3))]
    answers = _answers_for(models, _uniform_answer(), skip={("info", "KNYC", D1)})
    doc = bb.build_document(inputs, answers)
    ids = {a["id"]: a for a in doc["arms"]}
    assert "noinfo_models" not in ids and ids["noinfo_model:meta/llama-x"]["rps"]["n"] == 64
    assert ids["info_model:meta/llama-x"]["rps"]["n"] == 63  # no answer → no forecast, never filled in
    assert ids["info_model:qwen/qwen-y"]["column"] == "models" and ids["info_model:qwen/qwen-y"]["row"] == "info"
    flags = {m["id"]: m["released_after_cutoff"] for m in doc["models"]}
    assert flags == {"meta/llama-x": False, "qwen/qwen-y": True}
    questions = [c["question"] for c in doc["comparisons"]]
    assert "Llama X (No-Info) vs climatology" in questions and "Qwen Y (Info-Parity) vs statistical baseline" in questions
    llama_info = next(c for c in doc["comparisons"] if c["a"] == "info_model:meta/llama-x")
    assert llama_info["rps"]["n"] == 63  # paired on the city-days both arms have


def test_a_bad_model_answer_is_no_forecast(inputs) -> None:
    models = [bb.ModelInfo("m", "M", None)]
    doc = bb.build_document(inputs, _answers_for(models, "I think around 50 degrees"))
    ids = {a["id"]: a for a in doc["arms"]}
    assert ids["noinfo_model:m"]["status"] == "missing" and ids["info_model:m"]["status"] == "missing"
    assert doc["models"][0]["released_after_cutoff"] is None


def test_ask_models_retries_once_and_keeps_raw_text(stored_inputs) -> None:
    calls: list[tuple[str, str]] = []
    replies = iter(["not json", _uniform_answer()] + [_uniform_answer()] * 1000)

    def complete(model_id: str, prompt: str) -> str:
        calls.append((model_id, prompt))
        return next(replies)

    doc = bb.ask_models(stored_inputs, [bb.ModelInfo("m", "M", date(2025, 1, 1))], complete)
    assert len(doc["answers"]) == 128 and len(calls) == 129  # 64 city-days × 2 arms, one retry
    first = doc["answers"][0]
    assert first["tries"] == 2 and first["reason"] == "ok" and first["arm"] == "no_info"
    no_info = [p for _, p in calls if "NBM" not in p]
    info = [p for _, p in calls if "Morning NBM forecast" in p]
    assert len(no_info) == 65 and len(info) == 64


def test_ask_models_gives_up_after_one_retry(stored_inputs) -> None:
    def complete(model_id: str, prompt: str) -> str:
        if "KNYC" in prompt and "Dec 1," in prompt:
            raise httpx.ConnectError("down")
        return "{}"

    doc = bb.ask_models(stored_inputs, [bb.ModelInfo("m", "M", None)], complete)
    assert all(a["tries"] == 2 and a["reason"] in ("wrong_shape", "not_json") for a in doc["answers"])
    assert doc["answers"][0]["raw"] == "(error: ConnectError)"


def test_load_answers_reparses_raw_text(tmp_path) -> None:
    path = tmp_path / "answers.json"
    path.write_text(json.dumps({
        "models": [{"id": "m", "name": "M", "release_date": "2025-06-01"}],
        "answers": [{"arm": "no_info", "model_id": "m", "station": "KNYC", "date": "2026-12-01",
                     "raw": _uniform_answer()},
                    {"arm": "info", "model_id": "m", "station": "KNYC", "date": "2026-12-01", "raw": "nope"}]}))
    loaded = bb.load_answers(path)
    assert loaded.models[0].release_date == date(2025, 6, 1)
    assert loaded.answers[("no_info", "m", "KNYC", D1)].probs is not None
    assert loaded.answers[("info", "m", "KNYC", D1)].probs is None
    assert bb.load_answers(tmp_path / "missing.json").models == []


def test_nebius_complete_posts_a_json_mode_request() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers["Authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": _uniform_answer()}}]})

    complete = bb.nebius_complete("test-key", "https://nebius.example/v1", transport=httpx.MockTransport(handler))
    assert bm.parse_bin_answer(complete("org/model", "hello")).reason == "ok"
    assert seen["url"] == "https://nebius.example/v1/chat/completions" and seen["auth"] == "Bearer test-key"
    assert seen["body"]["temperature"] == 0 and seen["body"]["response_format"] == {"type": "json_object"}
    assert seen["body"]["messages"] == [{"role": "user", "content": "hello"}]


def test_models_flag_refuses_without_a_key(monkeypatch, capsys) -> None:
    from app import config

    monkeypatch.setattr(config, "get_settings", lambda: config.Settings(nebius_api_key=None))
    assert bb.main(["--models", "--model", "m|M|2025-01-01"]) == 2
    assert "NEBIUS_API_KEY" in capsys.readouterr().err


def test_parse_model_spec() -> None:
    spec = bb.parse_model_spec("org/m | Model M | 2026-12-02 | https://example.org/card")
    assert spec == bb.ModelInfo("org/m", "Model M", date(2026, 12, 2), "https://example.org/card")
    assert spec.released_after_cutoff is True
    assert bb.parse_model_spec("a|A|unknown").release_date is None
    with pytest.raises(Exception):
        bb.parse_model_spec("only-id")


def test_dump_document_round_trips(committed) -> None:
    text = bb.dump_document(committed)
    assert json.loads(text) == committed and text.count("\n  {\"station\"") == 64
