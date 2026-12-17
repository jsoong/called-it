"""Reference distribution: the NBM-centered baseline probability `P_ref(X ≥ T)` (SPEC §5.3, DATA-2).

One entry point, `p_ref(...)`, takes the NBM anchor `x̂`, the threshold `T`, the spread floor `σ_floor`, the
continuity correction `c` and, optionally, ensemble members:

- no members (or every family empty) → the Normal form, §5.3 steps 4 and 6:
  `P_ref = 1 − Φ((T − c − x̂) / σ_floor)`. Blind Replay v1 uses this with `x̂` = the NBM MOS daytime max.
- members → the per-model demeaned, spread-floored member count (steps 1–3, 5). That math arrives in T02B and plugs
  in behind the same entry point; until then passing members raises `NotImplementedError` (fail closed, never a
  silent Normal answer for a question that was meant to use members).

`continuity` is 0.5 for daily highs (the CLI high is a whole °F, so "≥ T" means the true value is above `T − 0.5`)
and 0 for H1 (METAR temperatures keep a decimal, §5.7).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

# Spread floors are priors (SPEC §5.1, DATA-2), in °F. Documented as priors; refit after the event.
SIGMA_FLOOR_DAILY_F: dict[str, float] = {"KNYC": 2.5, "KMDW": 2.5, "KMIA": 1.6, "KLAX": 2.0}
SIGMA_FLOOR_HOURLY_F = 1.5

# Continuity correction per question kind (SPEC §4 `questions.continuity`).
CONTINUITY_BY_KIND: dict[str, float] = {"daily_high": 0.5, "hourly_temp": 0.0}

FAMILIES_NONE = "NONE"


def sigma_floor_for(station: str, kind: str) -> float:
    """Spread floor `σ_floor` (°F) for a station and question kind (`daily_high` or `hourly_temp`).

    Raises `KeyError` for an unknown station or kind: no question without a verified station (fail closed).
    """
    if kind == "hourly_temp":
        return SIGMA_FLOOR_HOURLY_F
    if kind == "daily_high":
        return SIGMA_FLOOR_DAILY_F[station]
    raise KeyError(f"unknown question kind: {kind!r}")


def continuity_for(kind: str) -> float:
    """Continuity correction `c` for a question kind: 0.5 for `daily_high`, 0 for `hourly_temp`."""
    return CONTINUITY_BY_KIND[kind]


def normal_cdf(z: float) -> float:
    """Standard normal CDF `Φ(z)`, from `math.erf`."""
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def p_ref_normal(anchor_f: float, threshold_f: float, sigma_floor_f: float, continuity: float) -> float:
    """Normal-form baseline `P(X ≥ T) = 1 − Φ((T − c − x̂) / σ_floor)` (SPEC §5.3 steps 4 and 6). Unclipped."""
    _check_finite(anchor_f=anchor_f, threshold_f=threshold_f, continuity=continuity)
    _check_sigma(sigma_floor_f)
    z = (threshold_f - continuity - anchor_f) / sigma_floor_f
    return 1.0 - normal_cdf(z)


@dataclass(frozen=True)
class EnsembleMembers:
    """Raw ensemble members (°F) per family for one question target. Empty tuple = family not usable (§5.2)."""

    ecmwf: tuple[float, ...] = ()
    gefs: tuple[float, ...] = ()

    @classmethod
    def of(cls, ecmwf: Sequence[float] = (), gefs: Sequence[float] = ()) -> EnsembleMembers:
        """Build from any sequences (lists from adapters), copying into tuples."""
        return cls(ecmwf=tuple(float(x) for x in ecmwf), gefs=tuple(float(x) for x in gefs))

    @property
    def count(self) -> int:
        """`M`: members used (82, 51, 31 or 0)."""
        return len(self.ecmwf) + len(self.gefs)

    @property
    def families(self) -> str:
        """Label stored in `forecast_snapshots.ens_families`: `ECMWF+GEFS`, `ECMWF`, `GEFS` or `NONE`."""
        names = [name for name, xs in (("ECMWF", self.ecmwf), ("GEFS", self.gefs)) if xs]
        return "+".join(names) if names else FAMILIES_NONE


@dataclass(frozen=True)
class Reference:
    """Baseline for one (question, threshold), shaped like the `forecast_snapshots` columns (SPEC §4).

    Member-only fields (`sigma_a`, `k_raw`, `p_raw`, `inter_model_gap_f`) are `None` for the Normal form.
    `m_raw` and `members_used` are 0 when no members were used.
    """

    threshold_f: float
    p_ref: float
    method: str  # "normal" | "members"
    ens_families: str
    members_used: int
    sigma_floor_f: float
    sigma_a: float | None = None
    k_raw: int | None = None
    m_raw: int = 0
    p_raw: float | None = None
    inter_model_gap_f: float | None = None


def p_ref(
    anchor_f: float,
    threshold_f: float,
    *,
    sigma_floor_f: float,
    continuity: float,
    members: EnsembleMembers | None = None,
) -> Reference:
    """Baseline `P_ref(X ≥ T)` and its audit fields — the single entry point for every caller (SPEC §5.3).

    `anchor_f` is the NBM anchor `x̂` (daily max over the local target date, or the H1 hourly value);
    `threshold_f` is `T`; `continuity` is `c`. With no members (or all families empty) this is the Normal form.
    """
    if members is None or members.count == 0:
        return Reference(
            threshold_f=threshold_f,
            p_ref=p_ref_normal(anchor_f, threshold_f, sigma_floor_f, continuity),
            method="normal",
            ens_families=FAMILIES_NONE,
            members_used=0,
            sigma_floor_f=sigma_floor_f,
        )
    return _p_ref_members(anchor_f, threshold_f, sigma_floor_f, continuity, members)


def _p_ref_members(
    anchor_f: float, threshold_f: float, sigma_floor_f: float, continuity: float, members: EnsembleMembers
) -> Reference:
    """Ensemble-member baseline (SPEC §5.3 steps 1–3 and 5). Implemented in T02B."""
    raise NotImplementedError("ensemble-member reference is built in T02B; pass members=None for the Normal form")


def _check_finite(**values: float) -> None:
    for name, value in values.items():
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite, got {value!r}")


def _check_sigma(sigma_floor_f: float) -> None:
    if not (math.isfinite(sigma_floor_f) and sigma_floor_f > 0):
        raise ValueError(f"sigma_floor_f must be a positive finite number, got {sigma_floor_f!r}")
