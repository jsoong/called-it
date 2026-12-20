"""T08 Nebius models (SPEC §5.9; MOD-1…MOD-6): prompt and input hash, strict parsing, the HTTP adapter, the
input-hash-gated refresh (valid, malformed → retry → no forecast, unchanged hash → no call, HTTP errors retried next
run, spend cap), the jobs and post-snapshot trigger, reveal alignment (`model_ts ≤ lock_ts`) with response times,
zero calls on user requests, and the `/proof` data (answers masked until settlement). All offline (`respx`)."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, timedelta

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select, text

from app.channels.linq import messages
from app.config import DEFAULT_NEBIUS_MODELS, Settings
from app.core import model_prompt as mp
from app.data import nebius
from app.data.http import make_client
from app.db import init_db, make_engine, schema_version, session_scope
from app.jobs import tasks
from app.main import create_app
from app.models import Forecast, ModelSnapshot, Question
from app.services import models_llm, play, proof
from tests.nebius_fakes import MODELS, OSS, QWEN, FakeNebius, FakeTimer, completion, dummy_key, nebius_settings
from tests.settle_fakes import job_ctx, run
from tests.slate_fakes import add_model_snapshot, add_player, add_question, add_snapshot, utc
from tests.test_blind_routes import find_leaks, probability_patterns
from tests.weather_fakes import FakeClock, FakeOpenMeteo, load_fixture, make_factory, no_sleep

NOW = utc(2026, 12, 18, 13)  # 08:00 ET: D1 (KNYC, Dec 18, locks 17:00Z) is open
RUN_06Z = utc(2026, 12, 18, 6)


def usage(model: str) -> tuple[int, int]:
    """(prompt, completion) tokens of the recorded response the fake returns for `model`."""
    body = load_fixture(f"nebius/chat_completion_{'qwen' if model == QWEN else 'gpt_oss'}.json")
    return body["usage"]["prompt_tokens"], body["usage"]["completion_tokens"]


@pytest.fixture
def db(tmp_path):
    engine, factory = make_factory(tmp_path, now=NOW)
    yield factory
    engine.dispose()


def seed_d1(factory, *, nbm: float = 41.0, run_utc=RUN_06Z, threshold: int = 42, created=None, **question_kw) -> int:
    with session_scope(factory) as session:
        question = add_question(session, threshold=threshold, **question_kw)
        add_snapshot(session, question, created or utc(2026, 12, 18, 11), nbm=nbm, run_utc=run_utc)
        return question.id


def add_version(factory, question_id: int, at, **kw) -> None:
    with session_scope(factory) as session:
        add_snapshot(session, session.get(Question, question_id), at, **kw)


def refresh(factory, fake: FakeNebius, clock, settings: Settings | None = None, *, latency_s: float = 0.42,
            **kw) -> models_llm.ModelsReport:
    async def main() -> models_llm.ModelsReport:
        async with make_client() as client:
            return await models_llm.refresh_models(client, factory, settings or nebius_settings(), clock=clock,
                                                   sleep=no_sleep, timer=FakeTimer(latency_s), **kw)

    with fake.mock():
        return asyncio.run(main())


def rows(factory, model: str | None = None) -> list[ModelSnapshot]:
    with session_scope(factory) as session:
        query = select(ModelSnapshot).order_by(ModelSnapshot.id)
        if model is not None:
            query = query.where(ModelSnapshot.model_id == model)
        result = list(session.scalars(query))
        session.expunge_all()
        return result


def facts(**overrides) -> mp.ModelFacts:
    values = dict(question_id=7, kind="daily_high", station_id="KNYC", station_label="Central Park", city="New York",
                  tz="America/New_York", target_date=date(2026, 12, 18), target_time_utc=None, threshold_f=42,
                  anchor_name="NBM", nbm_value_f=41.0, nbm_run_utc=RUN_06Z)
    values.update(overrides)
    return mp.ModelFacts(**values)


# ================================================================================================ core: prompt
def test_daily_prompt_is_the_spec_template_with_the_players_facts() -> None:
    assert mp.build_prompt(facts()) == "\n".join([
        "You are forecasting a weather outcome. Answer with a probability only.",
        "Station: KNYC (Central Park, New York). Quantity: the official NWS daily high temperature (°F) for "
        "Fri Dec 18, 2026 (local standard time day).",
        "Morning NBM forecast of the daily high: 41°F (NBM run 2026-12-18T06Z).",
        "Question: what is the probability that the official daily high is at least 42°F?",
        'Reply with JSON only: {"probability": <number between 0 and 1>}',
    ])


def test_prompt_shows_decimals_like_players_and_names_the_anchor_honestly() -> None:
    assert "forecast of the daily high: 41.3°F (NBM run" in mp.build_prompt(facts(nbm_value_f=41.3))
    unknown = mp.build_prompt(facts(nbm_run_utc=None))
    assert "41°F (latest NBM run; run time not published)" in unknown and "fetched" not in unknown
    gfs = mp.build_prompt(facts(anchor_name="GFS", nbm_run_utc=None))
    assert "Morning GFS forecast of the daily high: 41°F (latest GFS run" in gfs and "NBM" not in gfs


def test_h1_prompt_adds_the_target_hour_and_latest_routine_observation() -> None:
    text_ = mp.build_prompt(facts(kind="hourly_temp", target_time_utc=utc(2026, 12, 18, 20), threshold_f=40,
                                  obs_time_utc=utc(2026, 12, 18, 18, 51), obs_temp_f=38.5))
    assert "temperature (°F) at 3:00 PM EST on Fri Dec 18, 2026." in text_
    assert "Latest routine observation: 38.5°F at 1:51 PM EST." in text_
    assert "temperature at that hour is at least 40°F?" in text_


def test_prompt_never_mentions_ensemble_or_hidden_numbers() -> None:
    text_ = mp.build_prompt(facts()).lower()
    assert not any(word in text_ for word in ("ensemble", "member", "sims", "baseline", "crowd"))


# ============================================================================================ core: input hash
def test_input_hash_is_stable_and_changes_with_every_fact_the_model_sees() -> None:
    base = mp.input_hash(facts())
    assert base == mp.input_hash(facts()) and len(base) == 64
    changed = [facts(threshold_f=43), facts(nbm_value_f=41.4), facts(nbm_run_utc=utc(2026, 12, 18, 7)),
               facts(nbm_run_utc=None), facts(question_id=8), facts(station_id="KMDW"), facts(anchor_name="GFS"),
               facts(target_date=date(2026, 12, 19)), facts(obs_time_utc=utc(2026, 12, 18, 12), obs_temp_f=38.0),
               facts(kind="hourly_temp", target_time_utc=utc(2026, 12, 18, 20))]
    assert len({mp.input_hash(f) for f in changed} | {base}) == len(changed) + 1
    # float noise and the label/city wording don't change the hash
    assert mp.input_hash(facts(nbm_value_f=41.0000000001)) == base
    assert mp.input_hash(facts(station_label="CP", city="NYC")) == base


# ================================================================================================ core: parser
@pytest.mark.parametrize(("reply", "expected"), [
    ('{"probability": 0.35}', 0.35),
    ('  {"probability":0}\n', 0.0),
    ('{"probability": 1}', 1.0),
    ('{"probability": 1.0}', 1.0),
    ('```json\n{"probability": 0.6}\n```', 0.6),
    ('```\n{"probability": 0.6}\n```', 0.6),
    ('{"probability": "0.6"}', None),
    ('{"probability": 60}', None),
    ('{"probability": 1.2}', None),
    ('{"probability": -0.1}', None),
    ('{"probability": NaN}', None),
    ('{"probability": true}', None),
    ('{"probability": null}', None),
    ('{"probability": 0.6, "reason": "warm"}', None),
    ('{"p": 0.6}', None),
    ("[0.6]", None),
    ("0.6", None),
    ("60%", None),
    ("I think about 60%.", None),
    ("", None),
    (None, None),
])
def test_parser_accepts_only_a_probability_object(reply, expected) -> None:
    parsed = mp.parse_answer(reply)
    assert parsed.p == expected
    assert (parsed.reason is None) == (expected is not None)


def test_request_body_temperature_zero_json_mode_and_room_to_reason() -> None:
    qwen = mp.request_body(mp.card_for(QWEN), "hi")
    assert qwen == {"model": QWEN, "messages": [{"role": "user", "content": "hi"}], "temperature": 0,
                    "max_tokens": 64, "response_format": {"type": "json_object"}}
    oss = mp.request_body(mp.card_for(OSS), "hi")
    assert oss["reasoning_effort"] == "low" and oss["max_tokens"] >= 512 and oss["temperature"] == 0


def test_catalog_has_two_families_released_before_december_2026_and_prices() -> None:
    cards = [mp.card_for(model_id) for model_id, _ in Settings(_env_file=None, nebius_models=DEFAULT_NEBIUS_MODELS)
             .nebius_model_list]
    assert len(cards) == 2 and len({c.family for c in cards}) == 2 and len({c.developer for c in cards}) == 2
    assert all(c.known and c.release_date and c.release_date < date(2026, 12, 1) for c in cards)
    assert mp.estimate_cost_usd(mp.card_for(QWEN), 1_000_000, 1_000_000) == pytest.approx(0.40)
    assert mp.estimate_cost_usd(mp.card_for(OSS), 160, 74) == pytest.approx((160 * 0.15 + 74 * 0.60) / 1e6)
    assert mp.estimate_cost_usd(mp.card_for(QWEN), None, None) is None
    unknown = mp.card_for("someone/new-model")
    assert not unknown.known and unknown.release_date is None and unknown.price_out_per_m >= cards[1].price_out_per_m


def test_picked_models_are_listed_by_token_factory_with_json_mode() -> None:
    listed = {m["id"] for m in load_fixture("nebius/models.json")["data"]}
    assert {QWEN, OSS} <= listed
    verbose = {m["id"]: m for m in load_fixture("nebius/models_verbose_picked.json")["data"]}
    for model_id in (QWEN, OSS):
        card = mp.card_for(model_id)
        assert "json_mode" in verbose[model_id]["supported_features"] and card.json_mode
        assert float(verbose[model_id]["pricing"]["prompt"]) * 1e6 == pytest.approx(card.price_in_per_m)
        assert float(verbose[model_id]["pricing"]["completion"]) * 1e6 == pytest.approx(card.price_out_per_m)
    assert "reasoning" in verbose[OSS]["supported_features"] and mp.card_for(OSS).reasoning_effort


def test_default_models_apply_only_with_a_key_and_env_overrides(clean_env) -> None:
    assert Settings(_env_file=None).nebius_model_list == []
    assert Settings(_env_file=None, nebius_api_key=dummy_key()).nebius_model_list == [
        (QWEN, "Qwen3 30B"), (OSS, "gpt-oss 120B")]
    assert Settings(_env_file=None, nebius_api_key=dummy_key(), nebius_models="a/b|B").nebius_model_list == [
        ("a/b", "B")]


# ================================================================================================ adapter
def test_adapter_reads_content_tokens_and_ignores_reasoning_text() -> None:
    body = load_fixture("nebius/chat_completion_gpt_oss.json")  # recorded live: thinking in `message.reasoning`
    assert body["choices"][0]["message"]["reasoning"]
    content, tokens_in, tokens_out, error = nebius.read_completion(json.dumps(body))
    assert (content, tokens_in, tokens_out, error) == ('{"probability": 0.38}', 183, 37, None)
    assert mp.parse_answer(content).p == 0.38
    qwen = load_fixture("nebius/chat_completion_qwen.json")
    assert mp.parse_answer(nebius.read_completion(json.dumps(qwen))[0]).p is not None
    assert nebius.read_completion("not json")[3] == "response body is not JSON"
    assert nebius.read_completion('{"choices": []}')[3] == "response has no choices"


def _post(fake: FakeNebius, **kw) -> nebius.ChatResult:
    async def main() -> nebius.ChatResult:
        async with make_client() as client:
            return await nebius.chat_completion(client, "https://api.tokenfactory.nebius.com/v1/", dummy_key(),
                                                {"model": QWEN, "messages": []}, sleep=no_sleep,
                                                timer=FakeTimer(0.25), clock=lambda: NOW, **kw)

    with fake.mock():
        return asyncio.run(main())


def test_adapter_retries_5xx_and_timeouts_but_never_4xx() -> None:
    fake = FakeNebius(script={QWEN: [503, httpx.ReadTimeout("slow"), '{"probability": 0.5}']})
    result = _post(fake)
    assert result.ok and result.attempts == 3 and result.content == '{"probability": 0.5}' and fake.count() == 3
    assert result.latency_ms == 250  # the last attempt's request → answer time
    fake = FakeNebius(script={QWEN: [402]})
    result = _post(fake)
    assert not result.ok and result.status == 402 and fake.count() == 1
    assert result.error.startswith("HTTP 402 credit_balance_exhausted: Payment Required")
    fake = FakeNebius(script={QWEN: [httpx.ConnectError("down")] * 3})
    result = _post(fake)
    assert result.status is None and result.error == "ConnectError after 3 attempts" and fake.count() == 3


def test_adapter_sends_the_key_only_in_the_authorization_header() -> None:
    fake = FakeNebius()
    result = _post(fake)
    assert fake.calls[0][2] and fake.headers_seen[0]["authorization"] == f"Bearer {dummy_key()}"
    assert dummy_key() not in json.dumps(fake.calls[0][1]) and dummy_key() not in (result.raw or "")


# ================================================================================================ refresh
def test_valid_answers_are_stored_with_the_full_call_log(db) -> None:
    qid = seed_d1(db)
    clock = FakeClock(NOW)
    fake = FakeNebius(script={OSS: ['{"probability": 0.4}']})
    report = refresh(db, fake, clock)
    assert (report.calls, report.answers, report.unchanged, report.errors) == (2, 2, 0, [])
    by_model = {r.model_id: r for r in rows(db)}
    qwen, oss = by_model[QWEN], by_model[OSS]
    assert (qwen.p, oss.p) == (0.35, 0.4)
    prompt = fake.bodies(QWEN)[0]["messages"][0]["content"]
    assert "41°F (NBM run 2026-12-18T06Z)" in prompt and "at least 42°F" in prompt
    for row, model in ((qwen, QWEN), (oss, OSS)):
        assert row.question_id == qid and row.model_ts == NOW and row.created_at == NOW
        assert row.latency_ms == 420 and row.error is None
        assert row.prompt_hash == mp.sha256_text(prompt) and len(row.input_hash) == 64
        assert json.loads(row.request_body) == fake.bodies(model)[0]
        assert json.loads(row.raw_response)["model"] == model
        assert dummy_key() not in row.request_body + row.raw_response
    (q_in, q_out), (o_in, o_out) = usage(QWEN), usage(OSS)
    assert (qwen.tokens_in, qwen.tokens_out) == (q_in, q_out) and (oss.tokens_in, oss.tokens_out) == (o_in, o_out)
    assert qwen.cost_usd == pytest.approx((q_in * 0.10 + q_out * 0.30) / 1e6)
    assert oss.cost_usd == pytest.approx((o_in * 0.15 + o_out * 0.60) / 1e6)


def test_unchanged_inputs_make_no_call(db) -> None:
    seed_d1(db)
    clock = FakeClock(NOW)
    fake = FakeNebius()
    refresh(db, fake, clock)
    assert fake.count() == 2
    for _ in range(3):
        clock.advance(minutes=20)
        report = refresh(db, fake, clock)
        assert (report.calls, report.unchanged) == (0, 2)
    assert fake.count() == 2 and len(rows(db)) == 2


def test_a_new_snapshot_with_new_facts_asks_again_but_a_same_facts_version_does_not(db) -> None:
    qid = seed_d1(db)
    clock = FakeClock(NOW)
    fake = FakeNebius()
    refresh(db, fake, clock)
    add_version(db, qid, utc(2026, 12, 18, 13, 5), nbm=41.0, run_utc=RUN_06Z, p_ref=0.61)  # ensembles moved only
    clock.advance(minutes=20)
    assert refresh(db, fake, clock).calls == 0
    add_version(db, qid, utc(2026, 12, 18, 13, 30), nbm=43.2, run_utc=utc(2026, 12, 18, 12))
    clock.advance(minutes=20)
    fake.default = '{"probability": 0.7}'
    report = refresh(db, fake, clock)
    assert (report.calls, report.answers) == (2, 2)
    assert "43.2°F (NBM run 2026-12-18T12Z)" in fake.bodies(QWEN)[-1]["messages"][0]["content"]
    assert len({r.input_hash for r in rows(db, QWEN)}) == 2


def test_malformed_answer_is_retried_once_then_kept(db) -> None:
    seed_d1(db)
    fake = FakeNebius(script={QWEN: ["about 35%", '{"probability": 0.35}']})
    report = refresh(db, fake, FakeClock(NOW))
    first, second = rows(db, QWEN)
    assert first.p is None and first.error == "invalid answer: reply is not JSON (retrying)"
    assert second.p == 0.35 and second.error is None and fake.count(QWEN) == 2
    assert (report.calls, report.answers, report.invalid) == (3, 2, 0)


def test_two_malformed_answers_mean_no_forecast_and_no_more_calls_for_those_facts(db) -> None:
    qid = seed_d1(db)
    clock = FakeClock(NOW)
    fake = FakeNebius(script={QWEN: ['{"probability": 1.4}', '{"probability": "high"}']})
    report = refresh(db, fake, clock)
    last = rows(db, QWEN)[-1]
    assert last.p is None and last.error == "invalid answer: probability is not a number"
    assert report.invalid == 1 and not report.needs_attention  # the model's fault: recorded, no alert
    clock.advance(minutes=20)
    assert refresh(db, fake, clock).calls == 0 and fake.count(QWEN) == 2  # never a filler value, never re-asked
    with session_scope(db) as session:
        player = add_player(session)
        lock_ts = clock.now
        result = play.lock(session, player=player, question=session.get(Question, qid), p=0.5, lock_ts=lock_ts)
        shown = play.reveal(session, session.get(Forecast, result.forecast_id), [(QWEN, "Qwen3 30B"),
                                                                                (OSS, "gpt-oss 120B")])
    assert [(m.name, m.p) for m in shown.hidden.models] == [("Qwen3 30B", None), ("gpt-oss 120B", 0.35)]
    assert messages.ai_line(shown.hidden.models, "America/New_York") == \
        "AI: Qwen3 30B no forecast · gpt-oss 120B 35% in 420 ms (8:00 AM EST)"


def test_empty_content_or_missing_choices_counts_as_a_malformed_answer(db) -> None:
    seed_d1(db)
    no_choices = httpx.Response(200, json={"id": "x", "choices": [], "usage": {"prompt_tokens": 5,
                                                                              "completion_tokens": 0}})
    fake = FakeNebius(script={QWEN: [None, no_choices]})
    refresh(db, fake, FakeClock(NOW))
    first, second = rows(db, QWEN)
    assert first.error == "invalid answer: empty reply (retrying)"
    assert second.error == "invalid answer: response has no choices" and second.p is None


def test_http_errors_are_logged_and_retried_on_the_next_run(db) -> None:
    seed_d1(db)
    clock = FakeClock(NOW)
    fake = FakeNebius(script={QWEN: [402], OSS: [402]})
    report = refresh(db, fake, clock)
    assert report.calls == 2 and report.answers == 0 and report.needs_attention
    assert all(r.p is None and r.error.startswith("HTTP 402 credit_balance_exhausted") for r in rows(db))
    assert all(r.cost_usd is None and r.tokens_in is None for r in rows(db))
    clock.advance(minutes=20)
    report = refresh(db, fake, clock)  # same facts, but no answer yet → ask again
    assert (report.calls, report.answers) == (2, 2) and fake.count() == 4


def test_spend_cap_skips_calls_for_the_rest_of_the_utc_day(db) -> None:
    qid = seed_d1(db)
    with session_scope(db) as session:
        spent = add_model_snapshot(session, session.get(Question, qid), "other/model", 0.5, utc(2026, 12, 18, 1))
        spent.cost_usd = 2.0
    clock = FakeClock(NOW)
    fake = FakeNebius()
    report = refresh(db, fake, clock, nebius_settings(nebius_daily_spend_limit_usd=2.0))
    assert fake.count() == 0 and report.capped == 2 and report.needs_attention and report.calls == 0
    clock.now = utc(2026, 12, 19, 0, 5)  # a new UTC day; keep the question open past it
    with session_scope(db) as session:
        session.get(Question, qid).lock_deadline = utc(2026, 12, 19, 17)
    report = refresh(db, fake, clock, nebius_settings(nebius_daily_spend_limit_usd=2.0))
    assert fake.count() == 2 and report.answers == 2


def test_spend_counts_the_same_calls_as_status(db) -> None:
    qid = seed_d1(db)
    with session_scope(db) as session:
        q = session.get(Question, qid)
        for hour, cost in ((0, 0.5), (12, None), (23, 0.25)):
            add_model_snapshot(session, q, QWEN, 0.4, utc(2026, 12, 18, hour)).cost_usd = cost
        add_model_snapshot(session, q, QWEN, 0.4, utc(2026, 12, 19, 0)).cost_usd = 9.0
        assert models_llm.nebius_usage(session, date(2026, 12, 18)) == (3, pytest.approx(0.75))
        assert not models_llm.spend_cap_reached(session, 0.76, NOW)
        assert models_llm.spend_cap_reached(session, 0.75, NOW)
        assert models_llm.spend_cap_reached(session, 0.0, utc(2026, 12, 20))  # a zero limit stops calls


def test_only_open_live_questions_are_asked_and_ids_limit_the_run(db) -> None:
    d1 = seed_d1(db)
    d2 = seed_d1(db, code="D2", station="KMDW", threshold=34)
    seed_d1(db, code="S0", status="closed", shadow=True)
    seed_d1(db, code="D1", target=date(2026, 12, 17), status="closed", deadline=utc(2026, 12, 17, 17))
    fake = FakeNebius()
    refresh(db, fake, FakeClock(NOW), question_ids=[d2])
    assert {r.question_id for r in rows(db)} == {d2} and fake.count() == 2
    refresh(db, fake, FakeClock(NOW))
    assert {r.question_id for r in rows(db)} == {d1, d2} and fake.count() == 4
    assert "KMDW (Midway, Chicago)" in fake.bodies(QWEN)[0]["messages"][0]["content"]


def test_no_key_or_no_models_means_no_calls(db) -> None:
    seed_d1(db)
    fake = FakeNebius()
    assert refresh(db, fake, FakeClock(NOW), Settings(_env_file=None, nebius_models=MODELS)).disabled == \
        "NEBIUS_API_KEY is not set"
    assert refresh(db, fake, FakeClock(NOW), Settings(_env_file=None)).disabled == "NEBIUS_MODELS is empty"
    assert fake.count() == 0 and rows(db) == []


def test_concurrent_refreshes_ask_each_model_once(db) -> None:
    seed_d1(db)
    fake = FakeNebius()
    settings = nebius_settings()

    async def main() -> None:
        async with make_client() as client:
            await asyncio.gather(*(models_llm.refresh_models(client, db, settings, clock=lambda: NOW, sleep=no_sleep)
                                   for _ in range(3)))

    with fake.mock():
        asyncio.run(main())
    assert fake.count() == 2 and len(rows(db)) == 2


def test_key_and_raw_answers_never_reach_the_logs(db, caplog) -> None:
    seed_d1(db)
    caplog.set_level(logging.DEBUG)
    refresh(db, FakeNebius(script={QWEN: [402]}), FakeClock(NOW))
    assert dummy_key() not in caplog.text and "0.35" not in caplog.text


# ================================================================================================ jobs
def test_refresh_models_job_is_registered_every_20_minutes_leader_only() -> None:
    spec = tasks.REGISTRY.get("refresh_models")
    assert spec.every == timedelta(minutes=20) and spec.leader_only and spec.start_after == timedelta(seconds=60)


def test_refresh_models_job_runs_ok_and_fails_on_http_errors_so_alerts_fire(db) -> None:
    seed_d1(db)
    clock = FakeClock(NOW)
    key_settings = {"nebius_api_key": dummy_key(), "nebius_models": MODELS}
    with FakeNebius(script={QWEN: [402]}).mock():
        assert run("refresh_models", job_ctx(db, clock, **key_settings)) == "failed"
    clock.advance(minutes=20)
    with FakeNebius().mock():
        assert run("refresh_models", job_ctx(db, clock, **key_settings)) == "ok"
    assert run("refresh_models", job_ctx(db, clock)) == "ok"  # no key: off, nothing to alert about
    assert [r.p for r in rows(db, QWEN)] == [None, 0.35]


def test_refresh_forecasts_asks_the_models_right_after_writing_new_snapshots(db) -> None:
    open_meteo, nebius_fake = FakeOpenMeteo(), FakeNebius()
    clock = FakeClock()  # 14:38Z Dec 17, the T01 fixtures' fetch time
    ctx = job_ctx(db, clock, nebius_api_key=dummy_key(), nebius_models=MODELS)
    with open_meteo.mock(), nebius_fake.mock():
        assert run("refresh_forecasts", ctx) == "ok"
    with session_scope(db) as session:
        open_ids = {q.id for q in session.scalars(select(Question).where(Question.status == "open"))}
    assert len(open_ids) == 2 and nebius_fake.count() == 4  # D1 + D2, both models, in the same run
    assert {r.question_id for r in rows(db)} == open_ids and all(r.p == 0.35 for r in rows(db))
    assert any("43.1°F (NBM run 2026-12-17T12Z)" in b["messages"][0]["content"] for b in nebius_fake.bodies())
    clock.advance(minutes=20)
    ctx = job_ctx(db, clock, nebius_api_key=dummy_key(), nebius_models=MODELS)
    with open_meteo.mock(), nebius_fake.mock():
        assert run("refresh_forecasts", ctx) == "ok"
        assert run("refresh_models", ctx) == "ok"
    assert nebius_fake.count() == 4  # nothing new upstream → no snapshot → no model call


def test_model_trouble_never_fails_the_weather_job(db, monkeypatch) -> None:
    open_meteo, nebius_fake = FakeOpenMeteo(), FakeNebius(script={QWEN: [429, 429], OSS: [402, 402]})
    clock = FakeClock()
    with open_meteo.mock(), nebius_fake.mock():
        assert run("refresh_forecasts", job_ctx(db, clock, nebius_api_key=dummy_key(), nebius_models=MODELS)) == "ok"
    assert len(rows(db)) == 4 and all(r.p is None and r.error.startswith(("HTTP 429", "HTTP 402")) for r in rows(db))

    async def broken(*args, **kwargs):
        raise RuntimeError("nebius client exploded")

    monkeypatch.setattr(models_llm, "refresh_models", broken)
    ctx = job_ctx(db, clock, nebius_api_key=dummy_key(), nebius_models=MODELS)
    asyncio.run(tasks.trigger_refresh_models(ctx, [1, 2]))  # logged, never raised into refresh_forecasts


# =============================================================================================== reveal + paths
def test_lock_binds_only_picks_made_before_lock_and_reveal_shows_response_times(db) -> None:
    qid = seed_d1(db)
    clock = FakeClock(NOW)
    refresh(db, FakeNebius(script={OSS: ['{"probability": 0.4}']}), clock, latency_s=1.84)
    add_version(db, qid, utc(2026, 12, 18, 13, 30), nbm=44.0, run_utc=utc(2026, 12, 18, 12))
    clock.now = utc(2026, 12, 18, 13, 40)
    refresh(db, FakeNebius(default='{"probability": 0.8}'), clock)  # newer picks, after the lock below
    models = [(QWEN, "Qwen3 30B"), (OSS, "gpt-oss 120B")]
    with session_scope(db) as session:
        player = add_player(session)
        result = play.lock(session, player=player, question=session.get(Question, qid), p=0.5,
                           lock_ts=utc(2026, 12, 18, 13, 35))
        shown = play.reveal(session, session.get(Forecast, result.forecast_id), models)
    picks = {m.model_id: m for m in shown.hidden.models}
    assert (picks[QWEN].p, picks[OSS].p) == (0.35, 0.4)  # the 13:00 picks; the 13:40 ones came after the lock
    assert picks[QWEN].model_ts == NOW and picks[QWEN].latency_ms == 1840
    assert messages.ai_line(shown.hidden.models, "America/New_York") == \
        "AI: Qwen3 30B 35% in 1.8 s · gpt-oss 120B 40% in 1.8 s (8:00 AM EST)"


def test_web_reveal_shows_model_name_time_and_response_time_and_no_call_on_the_request_path(tmp_path, clean_env,
                                                                                          empty_changelog) -> None:
    settings = Settings(_env_file=None, database_url=f"sqlite:///{(tmp_path / 'web.db').as_posix()}",
                        nebius_models=MODELS, nebius_api_key=dummy_key())
    app = create_app(settings, changelog_path=empty_changelog, clock=lambda: NOW)
    with TestClient(app) as client:
        factory = app.state.session_factory
        qid = seed_d1(factory)
        refresh(factory, FakeNebius(), FakeClock(utc(2026, 12, 18, 12, 20)))
        with respx.mock(assert_all_called=False) as router:
            nebius_route = router.route(host="api.tokenfactory.nebius.com").mock(return_value=httpx.Response(500))
            router.route(host="testserver").pass_through()
            page = client.get("/live")
            snap_id = int(page.text.split('name="prompt_snapshot_id" value="')[1].split('"')[0])
            answer = client.post("/live/answer", data={"question_id": qid, "prompt_snapshot_id": snap_id, "p": "60"})
            assert nebius_route.call_count == 0  # zero LLM calls on the user request path (MOD-2)
    html = answer.text
    assert answer.status_code == 200
    assert 'Qwen3 30B <span class="muted">(open AI, 7:20 AM EST, answered in 420 ms)</span>' in html
    assert 'gpt-oss 120B <span class="muted">(open AI, 7:20 AM EST, answered in 420 ms)</span>' in html


# ================================================================================================ /proof
def proof_app(tmp_path, empty_changelog, **kw):
    settings = Settings(_env_file=None, database_url=f"sqlite:///{(tmp_path / 'proof.db').as_posix()}",
                        nebius_models=MODELS, nebius_api_key=dummy_key(), **kw)
    return create_app(settings, changelog_path=empty_changelog, clock=lambda: NOW)


def test_proof_lists_models_calls_latency_and_masks_open_answers(tmp_path, clean_env, empty_changelog) -> None:
    app = proof_app(tmp_path, empty_changelog)
    with TestClient(app) as client:
        factory = app.state.session_factory
        seed_d1(factory)
        refresh(factory, FakeNebius(script={QWEN: ["oops"], OSS: ['{"probability": 0.6421}']}), FakeClock(NOW))
        page, data = client.get("/proof"), client.get("/proof.json").json()["nebius"]
    assert page.status_code == 200
    for needle in ("Qwen3 30B", QWEN, "gpt-oss 120B", OSS, "Jul 30, 2025", "Aug 5, 2025", "Apache-2.0",
                   "$0.10 in / $0.30 out per 1M tokens", "420 ms", "POST /v1/chat/completions",
                   "&#34;temperature&#34;: 0", "hidden until this question settles", "/proof.json"):
        assert needle in page.text, needle
    leaks = find_leaks(page.text, {"oss": probability_patterns(0.6421), "qwen": probability_patterns(0.35)})
    leaks += find_leaks(json.dumps(data), {"oss": probability_patterns(0.6421), "qwen": probability_patterns(0.35)})
    assert leaks == []
    models = {m["model_id"]: m for m in data["models"]}
    assert (models[QWEN]["calls"], models[QWEN]["answers"], models[QWEN]["no_forecast"]) == (2, 1, 0)
    assert models[OSS]["median_response_ms"] == 420 and models[OSS]["release_date"] == "2025-08-05"
    assert models[QWEN]["price_usd_per_million_tokens"] == {"input": 0.1, "output": 0.3}
    assert data["total_calls"] == 3 and data["sample"]["answer_masked"] is True
    assert json.loads(data["sample"]["request"])["temperature"] == 0
    assert dummy_key() not in page.text and dummy_key() not in json.dumps(data)


def test_proof_sample_shows_the_answer_once_its_question_settled(tmp_path, clean_env, empty_changelog) -> None:
    app = proof_app(tmp_path, empty_changelog)
    with TestClient(app) as client:
        factory = app.state.session_factory
        qid = seed_d1(factory)
        refresh(factory, FakeNebius(default='{"probability": 0.6421}'), FakeClock(NOW))
        with session_scope(factory) as session:
            session.get(Question, qid).status = "settled"
        sample = client.get("/proof.json").json()["nebius"]["sample"]
        page = client.get("/proof").text
    assert sample["answer_masked"] is False and json.loads(sample["answer"]) == {"probability": 0.6421}
    assert sample["response_ms"] == 420 and sample["tokens_in"] == usage(sample["model_id"])[0]
    assert "&#34;probability&#34;: 0.6421" in page


def test_proof_without_models_says_not_running(client) -> None:
    page = client.get("/proof").text
    assert "Not running yet: no Nebius models are configured on this server." in page
    assert client.get("/proof.json").json()["nebius"] == {
        "base_url": "https://api.tokenfactory.nebius.com/v1/", "configured": False, "total_calls": 0, "models": [],
        "sample": None}


def test_proof_service_counts_no_forecasts_and_skips_rows_without_a_request(db) -> None:
    qid = seed_d1(db)
    with session_scope(db) as session:
        q = session.get(Question, qid)
        add_model_snapshot(session, q, QWEN, 0.5, NOW)  # legacy row without request_body/latency
        bad = add_model_snapshot(session, q, QWEN, None, NOW)
        bad.error, bad.latency_ms = "invalid answer: reply is not JSON", 300
        add_model_snapshot(session, q, QWEN, None, NOW).error = "HTTP 402 credit_balance_exhausted"
        result = proof.nebius_proof(session, nebius_settings())
    qwen = result.models[0]
    assert (qwen.calls, qwen.answers, qwen.no_forecast, qwen.p50_latency_ms) == (3, 1, 1, 300)
    assert result.sample is None


# ================================================================================================ migration
def test_migration_5_adds_request_body_to_an_older_database_once(tmp_path) -> None:
    engine = make_engine(f"sqlite:///{(tmp_path / 'old.db').as_posix()}")
    init_db(engine, now=NOW)
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE model_snapshots DROP COLUMN request_body"))
        conn.execute(schema_version.delete().where(schema_version.c.version == 5))
    assert "request_body" not in {c["name"] for c in inspect(engine).get_columns("model_snapshots")}
    assert init_db(engine, now=NOW) == 5 and init_db(engine, now=NOW) == 5
    assert "request_body" in {c["name"] for c in inspect(engine).get_columns("model_snapshots")}
    engine.dispose()


def test_completion_fixture_helper_keeps_the_schema() -> None:
    body = completion(OSS, '{"probability": 0.1}', tokens=(10, 2))
    assert body["usage"]["total_tokens"] == 12 and "_fixture" not in body


# ================================================================================================ leaderboard (MOD-6)
def test_leaderboard_model_rows_show_release_date_and_cost_per_call(db) -> None:
    from app.services import leaderboard

    qid = seed_d1(db)
    with session_scope(db) as session:
        q = session.get(Question, qid)
        add_model_snapshot(session, q, QWEN, 0.3, utc(2026, 12, 18, 12)).cost_usd = 0.00002
        add_model_snapshot(session, q, QWEN, 0.4, utc(2026, 12, 18, 12, 30)).cost_usd = 0.00004
        add_model_snapshot(session, q, OSS, 0.6, utc(2026, 12, 18, 12))  # no cost logged
        facts_qwen = leaderboard.model_facts(session, QWEN)
        facts_oss = leaderboard.model_facts(session, OSS)
        facts_unknown = leaderboard.model_facts(session, "someone/else")
    assert facts_qwen.release_date == date(2025, 7, 30) and facts_qwen.avg_cost_usd == pytest.approx(0.00003)
    assert facts_oss.release_date == date(2025, 8, 5) and facts_oss.avg_cost_usd is None
    assert facts_unknown.release_date is None and facts_unknown.avg_cost_usd is None


def test_leaderboard_page_prints_the_model_facts_once_a_pick_settled(tmp_path, clean_env, empty_changelog) -> None:
    app = proof_app(tmp_path, empty_changelog)
    with TestClient(app) as client:
        factory = app.state.session_factory
        qid = seed_d1(factory)
        refresh(factory, FakeNebius(), FakeClock(NOW))
        before = client.get("/leaderboard").text
        with session_scope(factory) as session:
            from app.services import settlement
            question = session.get(Question, qid)
            question.status = "closed"
            settlement.settle_question(session, question, settlement.Reading(44, "iem_cli", "p", None, None),
                                       utc(2026, 12, 19, 6, 5))
        after = client.get("/leaderboard").text
    assert "Qwen3 30B, gpt-oss 120B: no settled pick yet" in before
    assert "released Wed Jul 30, 2025 · about $0.00002 per call" in after
    assert "released Tue Aug 5, 2025 · about $0.00005 per call" in after
    assert "no settled pick yet" not in after
