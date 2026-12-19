"""`/benchmark` (T20, WEB-9) and its publication gate (BENCH-5): results only with a passing point-in-time check and
≥ 3 hand-verified city-days that match; otherwise "In progress" and no numbers."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.services import benchmark as svc

BANNED = re.compile(r"\b(bet|bets|betting|odds|wager|wagers|wagering)\b", re.IGNORECASE)
PHONE = re.compile(r"(?<!\d)(?:\+?1[-.\s])?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)")
SCORE = re.compile(r"\b0\.\d{3}\b")  # how the page prints a score
TITLE = "Preliminary benchmark (G = 16 dates, Dec 1–16, 2026)"


@pytest.fixture(scope="module")
def committed() -> dict:
    return json.loads(svc.BENCHMARK_PATH.read_text(encoding="utf-8"))


def _audit(entries: list[tuple[str, str, str, int]]) -> str:
    parts = ["# Audit\n"]
    for station, day, verdict, high in entries:
        parts.append(f"### {station} {day}\n- Verdict: {verdict}\n- Official CLI high: {high} °F\n- notes\n")
    return "\n".join(parts)


def _rows(committed: dict, n: int) -> list[tuple[str, str, str, int]]:
    return [(r["station"], r["date"], "PASS", r["observed_high_f"]) for r in committed["rows"][:n]]


def _client(settings: Settings, changelog: Path, results: Path, audit: Path) -> TestClient:
    from app.main import create_app

    return TestClient(create_app(settings, changelog_path=changelog, benchmark_path=results, audit_path=audit))


@pytest.fixture
def page_for(settings: Settings, empty_changelog: Path) -> Iterator:
    clients: list[TestClient] = []

    def render(results: Path, audit: Path) -> str:
        client = _client(settings, empty_changelog, results, audit)
        clients.append(client)
        response = client.get("/benchmark")
        assert response.status_code == 200
        return response.text

    yield render
    for client in clients:
        client.close()


# ------------------------------------------------------------------------------------------- the committed page
def test_committed_benchmark_is_published(client: TestClient) -> None:
    page = client.app.state.benchmark
    assert page.published and page.reasons == [] and len(page.audited_ok) >= svc.MIN_AUDITED
    html = client.get("/benchmark").text
    assert TITLE in html and "In progress" not in html
    assert "Precomputed offline from stored NOAA data" in html  # 6-word precomputed label (I13)
    assert 'href="/benchmark" aria-current="page"' in html


def test_caveat_is_prominent_and_first(client: TestClient) -> None:
    html = client.get("/benchmark").text
    caveat = html.find("Read this first")
    assert 0 < caveat < html.find("<h2>Results</h2>")
    for text in ("G = 16 dates is small", "under-cover", "n_eff", "excludes zero"):
        assert text in html


def test_page_shows_the_2x2_with_missing_model_cells(client: TestClient, committed: dict) -> None:
    html = client.get("/benchmark").text
    for text in ("No-Info", "Info-Parity", "Nebius open models", "NOAA baselines", "ACIS station climatology",
                 "Statistical NWP baseline (bias-corrected)", "Statistical NWP baseline (raw, b = 0)",
                 "Not run yet: no Nebius model has answered these city-days.", "No Nebius model has answered"):
        assert text in html
    clim = next(a for a in committed["arms"] if a["id"] == "noinfo_climatology")
    assert f"RPS {clim['rps']['mean']:.3f}" in html and f"[{clim['rps']['ci_low']:.3f}, {clim['rps']['ci_high']:.3f}]" in html
    assert "64 of 64" in html and "run start + 6 h ≤ 13:00 UTC" in html
    assert "--models" not in html  # developer instructions stay in the JSON, off the public page


def test_page_lists_audited_days_and_verified_citations(client: TestClient) -> None:
    html = client.get("/benchmark").text
    for text in ("KNYC 2026-12-04 (59°F)", "KMDW 2026-12-08 (45°F)", "KMIA 2026-12-12 (79°F)", "KLAX 2026-12-16 (76°F)"):
        assert text in html
    for arxiv in ("2512.16030", "2510.17638", "2604.04220", "2609.23969"):
        assert f'href="https://arxiv.org/abs/{arxiv}"' in html


def test_comparison_verdicts_follow_the_interval(client: TestClient, committed: dict) -> None:
    html = client.get("/benchmark").text
    for comp in committed["comparisons"]:
        if comp.get("status") == "missing":
            continue
        assert comp["rps"]["verdict"] in html and comp["brier"]["verdict"] in html


def test_page_is_clean(client: TestClient) -> None:
    html = client.get("/benchmark").text
    assert not BANNED.search(html) and not PHONE.search(html)


def test_repo_links_when_the_repo_url_is_set(settings: Settings, empty_changelog: Path) -> None:
    settings = settings.model_copy(update={"github_repo_url": "https://github.com/example/called-it"})
    with _client(settings, empty_changelog, svc.BENCHMARK_PATH, svc.AUDIT_PATH) as client:
        html = client.get("/benchmark").text
    assert 'href="https://github.com/example/called-it/blob/main/data/reconciliation_audit.md"' in html
    assert 'href="https://github.com/example/called-it/blob/main/docs/benchmark_preregistration.md"' in html


# ----------------------------------------------------------------------------------------- the publication gate
def _in_progress(html: str) -> None:
    assert "In progress" in html and TITLE in html
    assert "Read this first" not in html and not SCORE.search(html)  # no numbers at all


def test_no_audit_means_in_progress(page_for, tmp_path: Path) -> None:
    html = page_for(svc.BENCHMARK_PATH, tmp_path / "missing.md")
    _in_progress(html)
    assert "The hand audit of 3 city-days isn&#39;t committed yet." in html


def test_two_audited_days_are_not_enough(page_for, tmp_path: Path, committed: dict) -> None:
    audit = tmp_path / "audit.md"
    audit.write_text(_audit(_rows(committed, 2)), encoding="utf-8")
    _in_progress(page_for(svc.BENCHMARK_PATH, audit))


def test_three_matching_audited_days_publish(page_for, tmp_path: Path, committed: dict) -> None:
    audit = tmp_path / "audit.md"
    audit.write_text(_audit(_rows(committed, 3)), encoding="utf-8")
    html = page_for(svc.BENCHMARK_PATH, audit)
    assert "Read this first" in html and "In progress" not in html


def test_a_failed_or_mismatching_audit_entry_does_not_count(page_for, tmp_path: Path, committed: dict) -> None:
    rows = _rows(committed, 4)
    rows[0] = (rows[0][0], rows[0][1], "FAIL", rows[0][3])
    rows[1] = (rows[1][0], rows[1][1], "PASS", rows[1][3] + 1)  # hand check disagrees with the JSON
    rows[2] = ("KSEA", rows[2][1], "PASS", rows[2][3])  # not a benchmark city-day
    audit = tmp_path / "audit.md"
    audit.write_text(_audit(rows), encoding="utf-8")
    _in_progress(page_for(svc.BENCHMARK_PATH, audit))
    page = svc.load_benchmark(svc.BENCHMARK_PATH, audit)
    assert [e.passed for e in page.audited] == [False, False, False, True]


def test_missing_results_mean_in_progress(page_for, tmp_path: Path) -> None:
    html = page_for(tmp_path / "none.json", svc.AUDIT_PATH)
    _in_progress(html)
    assert "The results haven&#39;t been built yet." in html


@pytest.mark.parametrize("mutate, reason", [
    (lambda d: d["point_in_time"].update(violations=1), "The point-in-time check didn&#39;t pass on every row."),
    (lambda d: d["point_in_time"].update(rows_checked=63), "The point-in-time check didn&#39;t pass on every row."),
    (lambda d: d["rows"][5].update(point_in_time_ok=False), "The point-in-time check didn&#39;t pass on every row."),
    (lambda d: d.update(schema="something/else"), "The results file is not in the expected format."),
])
def test_bad_results_mean_in_progress(page_for, tmp_path: Path, committed: dict, mutate, reason: str) -> None:
    doc = copy.deepcopy(committed)
    mutate(doc)
    path = tmp_path / "prelim.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    html = page_for(path, svc.AUDIT_PATH)
    _in_progress(html)
    assert reason in html


def test_unreadable_results_mean_in_progress(page_for, tmp_path: Path) -> None:
    path = tmp_path / "prelim.json"
    path.write_text("{not json", encoding="utf-8")
    _in_progress(page_for(path, svc.AUDIT_PATH))


def test_parse_audit_reads_the_committed_file() -> None:
    entries = svc.parse_audit(svc.AUDIT_PATH.read_text(encoding="utf-8"))
    assert [(e.station, e.date, e.passed, e.cli_high_f) for e in entries] == [
        ("KNYC", "2026-12-04", True, 59), ("KMDW", "2026-12-08", True, 45),
        ("KMIA", "2026-12-12", True, 79), ("KLAX", "2026-12-16", True, 76)]


def test_committed_audit_matches_the_committed_results(committed: dict) -> None:
    page = svc.load_benchmark()
    assert page.published and [e.passed for e in page.audited] == [True] * 4
    rows = {(r["station"], r["date"]): r for r in committed["rows"]}
    for entry in page.audited:
        row = rows[(entry.station, entry.date)]
        assert row["observed_high_f"] == entry.cli_high_f and row["point_in_time_ok"] is True
