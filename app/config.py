"""Application settings (SPEC §8.5). `.env` is read in dev; Railway passes real environment variables.

Secrets are `SecretStr` so they never show up in reprs, logs or tracebacks. Read them with `.get_secret_value()`
only at the point of use.
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

# The open-weight models T08 picked (D-032, docs/api-notes/nebius.md): two families, both released before Dec 2026.
# Used when NEBIUS_MODELS is unset but NEBIUS_API_KEY is set; NEBIUS_MODELS overrides it.
DEFAULT_NEBIUS_MODELS = "Qwen/Qwen3-30B-A3B-Instruct-2507|Qwen3 30B,openai/gpt-oss-120b|gpt-oss 120B"


class Settings(BaseSettings):
    """Every environment variable the app reads. Optional ones default to `None`."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,  # `KEY=` in .env means "unset", so defaults apply
        extra="ignore",  # .env also holds autopilot-only keys
        case_sensitive=False,
    )

    # --- app ---
    app_env: str = "dev"
    public_base_url: str | None = None
    database_url: str = "sqlite:///./local.db"
    admin_token: SecretStr | None = None
    phone_hash_salt: SecretStr | None = None
    nws_user_agent: str = "called-it/1.0"
    github_repo_url: str | None = None
    public_player_cap: int = 70
    sms_quiet_hours: str = "23:00-07:30"
    alert_webhook_url: SecretStr | None = None
    judge_keyword: SecretStr = SecretStr("JUDGE")
    # Background jobs (SPEC §8.1) start in the FastAPI lifespan; tests turn this off (tests/conftest.py).
    scheduler_enabled: bool = True

    # --- Linq ---
    linq_api_key: SecretStr | None = None
    linq_api_base: str = "https://api.linqapp.com/api/partner/v3"
    linq_phone_number: str | None = None
    linq_webhook_secret: SecretStr | None = None
    linq_sandbox_expires_at: str | None = None

    # --- Nebius Token Factory ---
    nebius_api_key: SecretStr | None = None
    nebius_base_url: str = "https://api.tokenfactory.nebius.com/v1/"
    nebius_models: str | None = None
    nebius_daily_spend_limit_usd: float = 5.0

    @property
    def is_prod(self) -> bool:
        """True when running as the deployed app (`APP_ENV=prod` or `production`)."""
        return self.app_env.strip().lower() in {"prod", "production"}

    @property
    def nebius_model_list(self) -> list[tuple[str, str]]:
        """`NEBIUS_MODELS` parsed from `id|Display Name,id2|Name 2` into `(id, display name)` pairs. Unset with a
        Nebius key set → `DEFAULT_NEBIUS_MODELS`; no key and no list → no models."""
        raw = self.nebius_models
        if raw is None and self.nebius_api_key is not None and self.nebius_api_key.get_secret_value().strip():
            raw = DEFAULT_NEBIUS_MODELS
        pairs: list[tuple[str, str]] = []
        for chunk in (raw or "").split(","):
            chunk = chunk.strip()
            if not chunk:
                continue
            model_id, _, name = chunk.partition("|")
            model_id = model_id.strip()
            if model_id:
                pairs.append((model_id, name.strip() or model_id))
        return pairs


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide settings, read once from the environment (and `.env` in dev)."""
    return Settings()
