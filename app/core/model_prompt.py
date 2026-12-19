"""Nebius model forecasts, the pure part (SPEC §5.9; MOD-1…MOD-3, MOD-6): the model catalog, the facts a model sees,
the input hash that gates calls, the prompt, the request body, the strict answer parser and the cost estimate.

No I/O, no clock: `app/services/models_llm.py` reads the database and calls Nebius; `app/data/nebius.py` does HTTP.
The prompt carries exactly the facts players see before they lock (city, station, target, threshold, the NBM value
and its run; H1 adds the latest routine observation) and never an ensemble number (MOD-2).
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

PROMPT_VERSION = 1  # part of the input hash: changing the template below re-asks every model once

KIND_DAILY = "daily_high"
KIND_HOURLY = "hourly_temp"


# ================================================================================================= catalog
@dataclass(frozen=True)
class ModelCard:
    """What we know about one Nebius model from its public model card and Token Factory's catalog (MOD-6).

    Prices are USD per million tokens (Token Factory "base" flavor). `json_mode` → we ask for a JSON object;
    `reasoning_effort` (reasoning models only) and `max_tokens` leave room to think before the answer."""

    model_id: str
    family: str
    developer: str
    release_date: date | None
    license: str
    price_in_per_m: float
    price_out_per_m: float
    json_mode: bool
    max_tokens: int
    reasoning_effort: str | None = None
    card_url: str = ""
    known: bool = True  # False → an unlisted model: conservative prices, no release date


# Verified 2026-12-19 (T08): IDs from `GET /v1/models`, prices and features from `GET /v1/models?verbose=true`,
# release dates from the vendors' announcements (docs/api-notes/nebius.md).
MODEL_CATALOG: dict[str, ModelCard] = {
    card.model_id: card
    for card in (
        ModelCard("Qwen/Qwen3-30B-A3B-Instruct-2507", family="Qwen3", developer="Alibaba Qwen team",
                  release_date=date(2025, 7, 30), license="Apache-2.0", price_in_per_m=0.10, price_out_per_m=0.30,
                  json_mode=True, max_tokens=64,
                  card_url="https://huggingface.co/Qwen/Qwen3-30B-A3B-Instruct-2507"),
        ModelCard("openai/gpt-oss-120b", family="gpt-oss", developer="OpenAI", release_date=date(2025, 8, 5),
                  license="Apache-2.0", price_in_per_m=0.15, price_out_per_m=0.60, json_mode=True, max_tokens=1024,
                  reasoning_effort="low", card_url="https://huggingface.co/openai/gpt-oss-120b"),
    )
}

# An unlisted model (set through NEBIUS_MODELS) is priced like the dearest model we considered (Hermes-4-405B), so
# the daily spend cap errs on the safe side; it gets room to reason and no JSON mode (support unknown).
UNKNOWN_PRICE_IN_PER_M = 1.00
UNKNOWN_PRICE_OUT_PER_M = 3.00


def card_for(model_id: str) -> ModelCard:
    """The catalog card for `model_id`, or a conservative stand-in for a model we haven't checked."""
    card = MODEL_CATALOG.get(model_id)
    if card is not None:
        return card
    return ModelCard(model_id, family=model_id.split("/")[0], developer="", release_date=None, license="",
                     price_in_per_m=UNKNOWN_PRICE_IN_PER_M, price_out_per_m=UNKNOWN_PRICE_OUT_PER_M, json_mode=False,
                     max_tokens=1024, known=False)


def estimate_cost_usd(card: ModelCard, tokens_in: int | None, tokens_out: int | None) -> float | None:
    """Cost of one call from its token counts (`None` when the response had no usage block)."""
    if tokens_in is None and tokens_out is None:
        return None
    return ((tokens_in or 0) * card.price_in_per_m + (tokens_out or 0) * card.price_out_per_m) / 1_000_000


# =================================================================================================== facts
@dataclass(frozen=True)
class ModelFacts:
    """The facts a player sees before locking, as given to a model (SPEC §5.9 "Prompt = exactly the facts players
    see"). `anchor_name` is "NBM" (or "GFS" for the `gfs_seamless` fallback, never called NBM)."""

    question_id: int
    kind: str
    station_id: str
    station_label: str
    city: str
    tz: str
    target_date: date
    target_time_utc: datetime | None
    threshold_f: int
    anchor_name: str
    nbm_value_f: float
    nbm_run_utc: datetime | None
    obs_time_utc: datetime | None = None
    obs_temp_f: float | None = None


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat() if value is not None else None


def _rounded(value: float | None) -> float | None:
    return round(float(value), 2) if value is not None else None


def input_hash(facts: ModelFacts) -> str:
    """sha256 of the canonical JSON of what the model is told (SPEC §5.9 input-hash gate): question, threshold, kind,
    station, target, NBM run and value, observation time and temperature — plus the anchor name and the prompt
    version, which also change the prompt (D-032). Same facts → same hash → no new call."""
    target = facts.target_time_utc if facts.kind == KIND_HOURLY and facts.target_time_utc else facts.target_date
    payload: dict[str, Any] = {
        "prompt_version": PROMPT_VERSION,
        "question_id": facts.question_id,
        "threshold": facts.threshold_f,
        "kind": facts.kind,
        "station": facts.station_id,
        "target": _iso(target) if isinstance(target, datetime) else target.isoformat(),
        "anchor": facts.anchor_name,
        "nbm_run_utc": _iso(facts.nbm_run_utc),
        "nbm_value_f": _rounded(facts.nbm_value_f),
        "obs_time": _iso(facts.obs_time_utc),
        "obs_temp": _rounded(facts.obs_temp_f),
    }
    return sha256_text(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True))


def sha256_text(text: str) -> str:
    """Hex sha256 of a UTF-8 string (input hash, prompt hash)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ================================================================================================== prompt
def temp_text(value: float) -> str:
    """°F as players see it: `41.0` → `"41°F"`, `41.3` → `"41.3°F"` (same rule as `channels/formatting.temp_f`)."""
    number = str(int(value)) if float(value).is_integer() else f"{value:g}"
    return f"{number}°F"


def _day_text(day: date) -> str:
    return f"{day:%a} {day:%b} {day.day}, {day.year}"


def _clock_text(moment: datetime, tz: str) -> str:
    local = moment.astimezone(ZoneInfo(tz))
    hour = local.hour % 12 or 12
    return f"{hour}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'} {local.tzname()}"


def _run_text(facts: ModelFacts) -> str:
    if facts.nbm_run_utc is None:
        return f"latest {facts.anchor_name} run; run time not published"
    return f"{facts.anchor_name} run {facts.nbm_run_utc.astimezone(UTC):%Y-%m-%dT%H}Z"


def build_prompt(facts: ModelFacts) -> str:
    """The SPEC §5.9 prompt for a daily high, or its H1 variant (target hour + latest routine observation)."""
    station = f"Station: {facts.station_id} ({facts.station_label}, {facts.city})."
    anchor = f"{temp_text(facts.nbm_value_f)} ({_run_text(facts)})"
    threshold = temp_text(facts.threshold_f)
    lines = ["You are forecasting a weather outcome. Answer with a probability only."]
    if facts.kind == KIND_HOURLY and facts.target_time_utc is not None:
        when = f"{_clock_text(facts.target_time_utc, facts.tz)} on {_day_text(facts.target_date)}"
        lines.append(f"{station} Quantity: the official NWS routine hourly temperature (°F) at {when}.")
        lines.append(f"Morning {facts.anchor_name} forecast of the temperature at that hour: {anchor}.")
        if facts.obs_temp_f is not None and facts.obs_time_utc is not None:
            lines.append(f"Latest routine observation: {temp_text(facts.obs_temp_f)} at "
                         f"{_clock_text(facts.obs_time_utc, facts.tz)}.")
        lines.append(f"Question: what is the probability that the temperature at that hour is at least {threshold}?")
    else:
        lines.append(f"{station} Quantity: the official NWS daily high temperature (°F) for "
                     f"{_day_text(facts.target_date)} (local standard time day).")
        lines.append(f"Morning {facts.anchor_name} forecast of the daily high: {anchor}.")
        lines.append(f"Question: what is the probability that the official daily high is at least {threshold}?")
    lines.append('Reply with JSON only: {"probability": <number between 0 and 1>}')
    return "\n".join(lines)


def request_body(card: ModelCard, prompt: str) -> dict[str, Any]:
    """The OpenAI-compatible `/chat/completions` body: temperature 0, small `max_tokens` (more for reasoning models),
    JSON mode where the model supports it (MOD-3). Never holds the API key."""
    body: dict[str, Any] = {
        "model": card.model_id,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
        "max_tokens": card.max_tokens,
    }
    if card.json_mode:
        body["response_format"] = {"type": "json_object"}
    if card.reasoning_effort:
        body["reasoning_effort"] = card.reasoning_effort
    return body


# ================================================================================================== parser
@dataclass(frozen=True)
class ParsedAnswer:
    """A model reply read strictly: `p` in [0, 1], or `None` with the reason (MOD-3: never a filler value)."""

    p: float | None
    reason: str | None = None


def _strip_fence(text: str) -> str:
    """Drop one surrounding Markdown code fence (```json … ```), which some models add even in JSON mode."""
    if text.startswith("```") and text.endswith("```") and len(text) >= 6:
        inner = text[3:-3]
        newline = inner.find("\n")
        if newline >= 0 and inner[:newline].strip().isalpha():
            inner = inner[newline + 1:]
        return inner.strip()
    return text


def parse_answer(text: str | None) -> ParsedAnswer:
    """Strictly parse `{"probability": <number in [0, 1]>}` — that key only, a JSON number (not a string, boolean,
    percent or NaN). One surrounding code fence is tolerated; anything else is "no forecast"."""
    if text is None or not text.strip():
        return ParsedAnswer(None, "empty reply")
    body = _strip_fence(text.strip())
    try:
        data = json.loads(body)
    except ValueError:
        return ParsedAnswer(None, "reply is not JSON")
    if not isinstance(data, dict) or set(data) != {"probability"}:
        return ParsedAnswer(None, 'reply is not {"probability": <number>}')
    value = data["probability"]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return ParsedAnswer(None, "probability is not a number")
    value = float(value)
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        return ParsedAnswer(None, "probability is outside [0, 1]")
    return ParsedAnswer(value)
