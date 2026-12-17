"""T05 raw payload store (DATA-5) and the salted phone hash (NFR-4)."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.config import Settings
from app.core.privacy import normalize_e164, phone_hash
from app.data.raw_store import latest_raw_payload, params_hash, payload_json, store_raw_payload
from app.db import init_db, make_engine, make_session_factory, session_scope
from app.models import RawPayload
from app.services.players import phone_hash_for

T0 = datetime(2026, 12, 18, 14, 0, tzinfo=UTC)
CLI_URL = "https://mesonet.agron.iastate.edu/json/cli.py?station=KNYC&year=2026"

# Fictional 555-01xx number, assembled at runtime so no phone-shaped literal sits in the repo.
AREA, EXCHANGE, LINE = "212", "555", "01" + "42"
E164 = "+1" + AREA + EXCHANGE + LINE


@pytest.fixture
def factory(tmp_path: Path):
    engine = make_engine(f"sqlite:///{(tmp_path / 'raw.db').as_posix()}")
    init_db(engine, now=T0)
    yield make_session_factory(engine)
    engine.dispose()


# ---------------------------------------------------------------------------------------------------- raw store
def test_store_text_and_json_bodies(factory) -> None:
    with session_scope(factory) as session:
        text_row = store_raw_payload(session, source="iem_cli", url=CLI_URL, body='{"results": []}',
                                     fetched_at=T0, http_status=200, params={"station": "KNYC", "year": 2026})
        json_row = store_raw_payload(session, source="openmeteo_nbm", url="https://api.open-meteo.com/v1/forecast",
                                     body={"hourly": {"temperature_2m": [41.5, 42.0]}, "unit": "°F"},
                                     fetched_at=T0, http_status=200)
        bytes_row = store_raw_payload(session, source="nws_obs", url="https://api.weather.gov/x",
                                      body="ok °".encode(), fetched_at=T0)
        ids = (text_row.id, json_row.id, bytes_row.id)
    assert all(isinstance(i, int) for i in ids)
    with factory() as session:
        text_row, json_row, bytes_row = (session.get(RawPayload, i) for i in ids)
        assert text_row.body == '{"results": []}' and text_row.bytes == 15 and text_row.http_status == 200
        assert payload_json(json_row) == {"hourly": {"temperature_2m": [41.5, 42.0]}, "unit": "°F"}
        assert json_row.bytes == len(json_row.body.encode("utf-8"))
        assert bytes_row.body == "ok °" and bytes_row.bytes == 5 and bytes_row.http_status is None
        assert text_row.fetched_at == T0 and text_row.fetched_at.tzinfo == UTC


def test_params_hash_is_order_independent() -> None:
    assert params_hash({"station": "KNYC", "year": 2026}) == params_hash({"year": 2026, "station": "KNYC"})
    assert params_hash({"station": "KNYC"}) != params_hash({"station": "KMDW"})
    assert params_hash(None) == params_hash({}) == hashlib.sha256(b"{}").hexdigest()


def test_latest_raw_payload_for_caching(factory) -> None:
    params = {"station": "KNYC", "year": 2026}
    with session_scope(factory) as session:
        for minutes, status in ((0, 200), (10, 200), (20, 503)):
            store_raw_payload(session, source="iem_cli", url=CLI_URL, body=f"v{minutes}",
                              fetched_at=T0 + timedelta(minutes=minutes), http_status=status, params=params)
        store_raw_payload(session, source="iem_cli", url=CLI_URL, body="other station",
                          fetched_at=T0 + timedelta(minutes=30), http_status=200, params={"station": "KMDW"})
    with factory() as session:
        assert latest_raw_payload(session, "iem_cli", params).body == "v10"  # the 503 never stands in for data
        assert latest_raw_payload(session, "iem_cli", params, ok_only=False).body == "v20"
        assert latest_raw_payload(session, "iem_cli", params, fetched_since=T0 + timedelta(minutes=11)) is None
        assert latest_raw_payload(session, "iem_cli", params, fetched_since=T0 + timedelta(minutes=10)).body == "v10"
        assert latest_raw_payload(session, "nws_obs", params) is None


@pytest.mark.parametrize(
    ("url", "params"),
    [
        ("https://api.example.com/v1?apikey=abc", None),
        ("https://api.example.com/v1?station=KNYC&token=abc", None),
        ("https://api.example.com/v1", {"api_key": "abc"}),
        ("https://api.example.com/v1", {"client_secret": "abc"}),
    ],
)
def test_refuses_payloads_whose_request_carries_credentials(factory, url, params) -> None:
    with session_scope(factory) as session:
        with pytest.raises(ValueError, match="credentials"):
            store_raw_payload(session, source="x", url=url, params=params, body="{}", fetched_at=T0)
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(RawPayload)) == 0


def test_rejects_naive_fetch_time(factory) -> None:
    with session_scope(factory) as session:
        with pytest.raises(ValueError, match="naive"):
            store_raw_payload(session, source="x", url=CLI_URL, body="{}", fetched_at=datetime(2026, 12, 18, 14))


# ----------------------------------------------------------------------------------------------------- privacy
@pytest.mark.parametrize(
    "raw",
    [
        E164,
        f"({AREA}) {EXCHANGE}-{LINE}",
        f"{AREA}.{EXCHANGE}.{LINE}",
        f"1 {AREA} {EXCHANGE} {LINE}",
        f"  +1-{AREA}-{EXCHANGE}-{LINE} ",
        AREA + EXCHANGE + LINE,
    ],
)
def test_normalize_e164_us_formats(raw: str) -> None:
    assert normalize_e164(raw) == E164


def test_normalize_e164_keeps_other_country_codes() -> None:
    uk = "+44" + "20" + "7946" + "0018"  # Ofcom drama range
    assert normalize_e164(uk) == uk


@pytest.mark.parametrize("raw", ["", "+", "PLAY", f"{EXCHANGE}-{LINE}", f"+1 {AREA} {EXCHANGE} 01x2",
                                 "0" + AREA + EXCHANGE + LINE, "+" + "1" * 16, "2" * 12])
def test_normalize_e164_rejects_non_numbers(raw: str) -> None:
    with pytest.raises(ValueError):
        normalize_e164(raw)


def test_phone_hash_is_salted_sha256_of_e164() -> None:
    salt = "s" * 24
    expected = hashlib.sha256((salt + E164).encode("utf-8")).hexdigest()
    assert phone_hash(E164, salt) == expected
    assert phone_hash(f"({AREA}) {EXCHANGE}-{LINE}", salt) == expected  # format doesn't matter
    assert phone_hash(E164, "t" * 24) != expected  # salt does
    assert len(expected) == 64 and LINE not in expected


def test_phone_hash_refuses_an_empty_salt() -> None:
    with pytest.raises(ValueError, match="PHONE_HASH_SALT"):
        phone_hash(E164, "")


def test_phone_hash_for_uses_the_setting(clean_env) -> None:
    salt = "pepper" + "9" * 12
    settings = Settings(_env_file=None, phone_hash_salt=salt)
    assert phone_hash_for(settings, E164) == phone_hash(E164, salt)
    with pytest.raises(ValueError):
        phone_hash_for(Settings(_env_file=None), E164)
