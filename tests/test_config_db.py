"""Settings cover every SPEC §8.5 variable; DB URL normalization and `SELECT 1` ping."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config import Settings
from app.db import make_engine, normalize_database_url, ping

REPO = Path(__file__).resolve().parent.parent
SPEC_8_5_VARS = (
    "APP_ENV", "PUBLIC_BASE_URL", "DATABASE_URL", "ADMIN_TOKEN", "PHONE_HASH_SALT", "NWS_USER_AGENT",
    "LINQ_API_KEY", "LINQ_API_BASE", "LINQ_PHONE_NUMBER", "LINQ_WEBHOOK_SECRET", "LINQ_SANDBOX_EXPIRES_AT",
    "JUDGE_KEYWORD", "NEBIUS_API_KEY", "NEBIUS_BASE_URL", "NEBIUS_MODELS", "NEBIUS_DAILY_SPEND_LIMIT_USD",
    "ALERT_WEBHOOK_URL", "PUBLIC_PLAYER_CAP", "SMS_QUIET_HOURS", "GITHUB_REPO_URL",
)


def test_every_spec_variable_is_a_setting_and_in_env_example() -> None:
    example = (REPO / ".env.example").read_text(encoding="utf-8")
    example_keys = {line.split("=", 1)[0] for line in example.splitlines() if "=" in line and not line.startswith("#")}
    for name in SPEC_8_5_VARS:
        assert name.lower() in Settings.model_fields, name
        assert name in example_keys, name


def test_every_setting_is_listed_in_env_example() -> None:
    example = (REPO / ".env.example").read_text(encoding="utf-8")
    example_keys = {line.split("=", 1)[0] for line in example.splitlines() if "=" in line and not line.startswith("#")}
    assert {name.upper() for name in Settings.model_fields} <= example_keys


def test_defaults_without_env(clean_env) -> None:
    s = Settings(_env_file=None)
    assert s.app_env == "dev" and not s.is_prod
    assert s.database_url == "sqlite:///./local.db"
    assert s.public_player_cap == 70
    assert s.sms_quiet_hours == "23:00-07:30"
    assert s.nebius_daily_spend_limit_usd == 5.0
    assert s.judge_keyword.get_secret_value() == "JUDGE"
    for optional in ("public_base_url", "admin_token", "phone_hash_salt", "github_repo_url", "alert_webhook_url",
                     "linq_api_key", "linq_phone_number", "linq_webhook_secret", "linq_sandbox_expires_at",
                     "nebius_api_key", "nebius_models"):
        assert getattr(s, optional) is None, optional


def test_blank_env_values_fall_back_to_defaults(clean_env) -> None:
    clean_env.setenv("ADMIN_TOKEN", "")
    clean_env.setenv("PUBLIC_PLAYER_CAP", "")
    clean_env.setenv("JUDGE_KEYWORD", "")
    clean_env.setenv("APP_ENV", "production")
    s = Settings(_env_file=None)
    assert s.admin_token is None
    assert s.public_player_cap == 70
    assert s.judge_keyword.get_secret_value() == "JUDGE"
    assert s.is_prod


def test_secrets_never_appear_in_repr(clean_env) -> None:
    token = "tok" + "x9" * 12
    s = Settings(_env_file=None, admin_token=token, nebius_api_key=token, linq_api_key=token)
    assert token not in repr(s) and token not in str(s.model_dump())
    assert s.admin_token is not None and s.admin_token.get_secret_value() == token


def test_nebius_model_list_parses_id_and_display_name(clean_env) -> None:
    s = Settings(_env_file=None, nebius_models=" org/model-a|Model A , org/model-b ,, |Nameless")
    assert s.nebius_model_list == [("org/model-a", "Model A"), ("org/model-b", "org/model-b")]
    assert Settings(_env_file=None).nebius_model_list == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("postgres://u:p@h:5432/db", "postgresql+psycopg://u:p@h:5432/db"),
        ("postgresql://u:p@h/db", "postgresql+psycopg://u:p@h/db"),
        ("postgresql+psycopg://u:p@h/db", "postgresql+psycopg://u:p@h/db"),
        (" sqlite:///./local.db ", "sqlite:///./local.db"),
    ],
)
def test_normalize_database_url(raw: str, expected: str) -> None:
    assert normalize_database_url(raw) == expected


def test_postgres_url_uses_psycopg_driver() -> None:
    engine = make_engine("postgres://user:pw@localhost:5432/called_it")  # no connection is made
    assert engine.dialect.driver == "psycopg"


def test_ping_sqlite(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite:///{(tmp_path / 'x.db').as_posix()}")
    assert ping(engine) is True
    engine.dispose()
