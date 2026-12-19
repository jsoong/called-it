"""Live checks against Nebius Token Factory (T08 card: "one live test passes against Nebius"). Run by hand:
`python -m pytest -m live tests/test_nebius_live.py` with `NEBIUS_API_KEY` in `.env` or the environment.

Read-only `GET /models`, then one real completion per configured model through the same code the background job
uses (`models_llm.refresh_models` on a throwaway SQLite database): each must return a valid probability. Costs a few
hundred tokens per model (well under $0.01)."""

from __future__ import annotations

import asyncio

import pytest

from app.config import get_settings
from app.core import model_prompt as mp
from app.data import nebius
from app.data.http import make_client
from app.db import session_scope
from app.models import ModelSnapshot
from app.services import models_llm
from tests.slate_fakes import add_question, add_snapshot
from tests.weather_fakes import make_factory

pytestmark = pytest.mark.live


@pytest.fixture
def live_settings():
    get_settings.cache_clear()
    settings = get_settings()
    if not models_llm.api_key(settings):
        pytest.skip("NEBIUS_API_KEY is not set")
    return settings


def test_token_factory_lists_the_picked_models(live_settings) -> None:
    async def main():
        async with make_client() as client:
            return await nebius.list_models(client, live_settings.nebius_base_url, models_llm.api_key(live_settings))

    listed = {m["id"] for m in asyncio.run(main())}
    assert {model_id for model_id, _ in live_settings.nebius_model_list} <= listed


def test_each_picked_model_returns_a_valid_probability(live_settings, tmp_path) -> None:
    engine, factory = make_factory(tmp_path)
    now = models_llm.utcnow()
    with session_scope(factory) as session:
        question = add_question(session, threshold=42, opens_at=now, deadline=now.replace(year=now.year + 1))
        add_snapshot(session, question, now, nbm=41.0, run_utc=now.replace(minute=0, second=0, microsecond=0))

    async def main():
        async with make_client() as client:
            return await models_llm.refresh_models(client, factory, live_settings)

    report = asyncio.run(main())
    with session_scope(factory) as session:
        rows = list(session.query(ModelSnapshot).order_by(ModelSnapshot.id))
        summary = [(r.model_id, r.p, r.latency_ms, r.tokens_in, r.tokens_out, r.error) for r in rows]
    engine.dispose()
    print(report.summary(), summary)
    assert report.errors == [], report.summary()
    for model_id, _ in live_settings.nebius_model_list:
        answers = [s for s in summary if s[0] == model_id and s[1] is not None]
        assert answers, f"{model_id}: no valid probability: {summary}"
        _, p, latency_ms, tokens_in, tokens_out, _ = answers[-1]
        assert 0.0 <= p <= 1.0 and latency_ms and latency_ms > 0 and tokens_in and tokens_out is not None
        assert mp.card_for(model_id).known
