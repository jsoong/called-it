"""Reference distribution: the NBM-centered baseline probability `P_ref(X ≥ T)` (SPEC §5.3, DATA-2).

One entry point, `p_ref(...)`, takes the NBM anchor `x̂`, the threshold `T`, the spread floor `σ_floor`, the
continuity correction `c` and, optionally, ensemble members per family (`EnsembleMembers`):

- No members (or every family empty) → the Normal form, §5.3 steps 4 and 6:
  `P_ref = 1 − Φ((T − c − x̂) / σ_floor)`. Blind Replay v1 uses this with `x̂` = the NBM MOS daytime max.
- Members → the ensemble-shaped baseline, §5.3 steps 1–3 and 5:
  1. per-model demeaning: each family's members minus that family's own mean, `a = x − mean(x)`, pooled with weight
     1/M each; `σ_a` = population SD (ddof = 0) of the pooled anomalies. A gap between the ECMWF and GEFS means is
     removed here, so two clumps can neither pass for spread nor pull the baseline off the anchor;
  2. recenter + floor: `x̃_m = x̂ + (max(σ_a, σ_floor) / σ_a) · a_m`, which has mean `x̂` and SD `max(σ_a, σ_floor)`;
  3. `P_ref = (1/M) Σ 1[x̃_m ≥ T − c]`;
  4. `σ_a < 1e-9` (no spread left after demeaning) → the Normal form above; the raw count is still reported;
  5. raw sims, untouched: `k_raw = Σ 1[x_m ≥ T − c]`, `P_raw = k_raw / M`; `inter_model_gap = mean(ECMWF) − mean(GEFS)`.
  With one usable family (§5.2) the same steps run on that family alone (GEFS M = 31 or ECMWF M = 51).

`continuity` is 0.5 for daily highs (the CLI high is a whole °F, so "≥ T" means the true value is above `T − 0.5`)
and 0 for H1 (METAR temperatures keep a decimal, §5.7). Which families are usable (fetch age, ≥ 90% of members,
cycle age) is the adapters' call (§5.2, T06); this module does the math on whatever members it is given.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

# Spread floors are priors (SPEC §5.1, DATA-2), in °F. Documented as priors; refit after the event.
SIGMA_FLOOR_DAILY_F: dict[str, float] = {"KNYC": 2.5, "KMDW": 2.5, "KMIA": 1.6, "KLAX": 2.0}
SIGMA_FLOOR_HOURLY_F = 1.5

# Continuity correction per question kind (SPEC §4 `questions.continuity`).
CONTINUITY_BY_KIND: dict[str, float] = {"daily_high": 0.5, "hourly_temp": 0.0}

FAMILIES_NONE = "NONE"
FAMILY_ECMWF = "ECMWF"
FAMILY_GEFS = "GEFS"

METHOD_NORMAL = "normal"
METHOD_MEMBERS = "members"

# Below this the members have no spread left after per-model demeaning (SPEC §5.3 step 4). Real members come in
# 0.1 °F steps, so a real spread is at least ~0.01 °F, while float noise from the family means is ~1e-14 °F.
SIGMA_A_MIN_F = 1e-9

# A member this close below `T − c` counts as reaching it: "≥" includes ties, and float noise from the means and the
# floor factor (≤ ~1e-11 °F for real members) must not flip one (D-016).
TIE_TOLERANCE_F = 1e-9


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
    """Raw ensemble members (°F) per family for one question target. Empty tuple = family not usable (§5.2).

    Values are stored as tuples of floats. A non-finite value raises `ValueError` and a non-number (e.g. a `None`
    from a gap in the payload) raises `TypeError`: one bad member must never quietly change a count (fail closed).
    """

    ecmwf: tuple[float, ...] = ()
    gefs: tuple[float, ...] = ()

    def __post_init__(self) -> None:
        for name in ("ecmwf", "gefs"):
            values = tuple(float(x) for x in getattr(self, name))
            bad = [x for x in values if not math.isfinite(x)]
            if bad:
                raise ValueError(f"{name} members must be finite numbers, got {bad[0]!r}")
            object.__setattr__(self, name, values)

    @classmethod
    def of(cls, ecmwf: Iterable[float] = (), gefs: Iterable[float] = ()) -> EnsembleMembers:
        """Build from any iterables (lists from adapters); values become floats in tuples."""
        return cls(ecmwf=tuple(ecmwf), gefs=tuple(gefs))

    def by_family(self) -> tuple[tuple[str, tuple[float, ...]], ...]:
        """The non-empty families as `(label, members)` pairs, ECMWF first."""
        pairs = ((FAMILY_ECMWF, self.ecmwf), (FAMILY_GEFS, self.gefs))
        return tuple((label, values) for label, values in pairs if values)

    @property
    def pooled(self) -> tuple[float, ...]:
        """Every raw member, untouched, ECMWF first: the population behind "k of M sims"."""
        return self.ecmwf + self.gefs

    @property
    def count(self) -> int:
        """`M`: members used (82, 51, 31 or 0)."""
        return len(self.ecmwf) + len(self.gefs)

    @property
    def families(self) -> str:
        """Label stored in `forecast_snapshots.ens_families`: `ECMWF+GEFS`, `ECMWF`, `GEFS` or `NONE`."""
        names = [label for label, _ in self.by_family()]
        return "+".join(names) if names else FAMILIES_NONE


@dataclass(frozen=True)
class Reference:
    """Baseline for one (question, threshold), shaped like the `forecast_snapshots` columns (SPEC §4).

    `method` says which formula gave `p_ref`: `"members"` (§5.3 steps 1–3) or `"normal"` (steps 4 and 6).
    Without members, `sigma_a`, `k_raw`, `p_raw` and `inter_model_gap_f` are `None` and `m_raw` = `members_used` = 0.
    With members, the raw count (`k_raw` of `m_raw`, `p_raw`) and `sigma_a` are always filled, also when `σ_a < 1e-9`
    sends `p_ref` to the Normal form; `inter_model_gap_f` is filled only when both families are present.
    """

    threshold_f: float
    p_ref: float
    method: str  # METHOD_MEMBERS | METHOD_NORMAL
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
    `threshold_f` is `T`; `continuity` is `c`. With no members (or all families empty) this is the Normal form;
    with members it is the ensemble-shaped form plus the untouched raw count (see the module docstring).
    """
    if members is None or members.count == 0:
        return Reference(
            threshold_f=threshold_f,
            p_ref=p_ref_normal(anchor_f, threshold_f, sigma_floor_f, continuity),
            method=METHOD_NORMAL,
            ens_families=FAMILIES_NONE,
            members_used=0,
            sigma_floor_f=sigma_floor_f,
        )
    return _p_ref_members(anchor_f, threshold_f, sigma_floor_f, continuity, members)


def demeaned_anomalies(members: EnsembleMembers) -> tuple[float, ...]:
    """Per-model demeaning (SPEC §5.3 step 1): each family's members minus that family's own mean, pooled ECMWF first.

    Each family's anomalies average zero on their own, so a gap between the ECMWF and GEFS means adds nothing to the
    spread and cannot shift the center. One family alone is demeaned the same way.
    """
    pooled: list[float] = []
    for _, values in members.by_family():
        mean = statistics.fmean(values)
        pooled.extend(x - mean for x in values)
    return tuple(pooled)


def pooled_sigma(anomalies: Sequence[float]) -> float:
    """`σ_a`: population standard deviation (ddof = 0) of the pooled anomalies; 0.0 for an empty pool."""
    if not anomalies:
        return 0.0
    return statistics.pstdev(anomalies)


def floor_scale(sigma_a: float, sigma_floor_f: float) -> float:
    """Spread-floor factor `max(σ_a, σ_floor) / σ_a` (≥ 1, SPEC §5.3 step 2).

    Stretches an under-dispersed ensemble out to the floor and leaves a wider one exactly as it is (factor 1).
    Raises `ValueError` when `σ_a < 1e-9` (no shape to stretch: the caller uses the Normal form) or the floor is bad.
    """
    _check_sigma(sigma_floor_f)
    if not (math.isfinite(sigma_a) and sigma_a >= SIGMA_A_MIN_F):
        raise ValueError(f"sigma_a must be a finite number ≥ {SIGMA_A_MIN_F} to rescale members, got {sigma_a!r}")
    return max(sigma_a, sigma_floor_f) / sigma_a


def recentered_members(anchor_f: float, sigma_floor_f: float, members: EnsembleMembers) -> tuple[float, ...]:
    """Members recentered on the NBM anchor with the spread floor (SPEC §5.3 steps 1–2), in pooled order (ECMWF first).

    `x̃_m = x̂ + (max(σ_a, σ_floor) / σ_a) · a_m`: mean `x̂`, standard deviation `max(σ_a, σ_floor)`. Raises
    `ValueError` with no members or when `σ_a < 1e-9` (then `p_ref` uses the Normal form instead).
    """
    _check_finite(anchor_f=anchor_f)
    anomalies = demeaned_anomalies(members)
    return _recenter(anchor_f, anomalies, floor_scale(pooled_sigma(anomalies), sigma_floor_f))


def count_reaching(values: Iterable[float], cutoff_f: float) -> int:
    """How many values reach `cutoff_f` (= `T − c`): `x ≥ cutoff`, counting a value within 1e-9 °F below as a tie."""
    lowest = cutoff_f - TIE_TOLERANCE_F
    return sum(1 for x in values if x >= lowest)


def inter_model_gap(members: EnsembleMembers) -> float | None:
    """`mean(ECMWF) − mean(GEFS)` in °F (positive = ECMWF warmer); `None` unless both families are present."""
    if not (members.ecmwf and members.gefs):
        return None
    return statistics.fmean(members.ecmwf) - statistics.fmean(members.gefs)


def _p_ref_members(
    anchor_f: float, threshold_f: float, sigma_floor_f: float, continuity: float, members: EnsembleMembers
) -> Reference:
    """Ensemble-shaped baseline (SPEC §5.3 steps 1–3, 5; step 4 when the members have no spread after demeaning)."""
    _check_finite(anchor_f=anchor_f, threshold_f=threshold_f, continuity=continuity)
    _check_sigma(sigma_floor_f)
    m = members.count
    cutoff = threshold_f - continuity
    anomalies = demeaned_anomalies(members)
    sigma_a = pooled_sigma(anomalies)
    k_raw = count_reaching(members.pooled, cutoff)
    if sigma_a < SIGMA_A_MIN_F:
        p, method = p_ref_normal(anchor_f, threshold_f, sigma_floor_f, continuity), METHOD_NORMAL
    else:
        recentered = _recenter(anchor_f, anomalies, floor_scale(sigma_a, sigma_floor_f))
        p, method = count_reaching(recentered, cutoff) / m, METHOD_MEMBERS
    return Reference(
        threshold_f=threshold_f,
        p_ref=p,
        method=method,
        ens_families=members.families,
        members_used=m,
        sigma_floor_f=sigma_floor_f,
        sigma_a=sigma_a,
        k_raw=k_raw,
        m_raw=m,
        p_raw=k_raw / m,
        inter_model_gap_f=inter_model_gap(members),
    )


def _recenter(anchor_f: float, anomalies: Sequence[float], scale: float) -> tuple[float, ...]:
    return tuple(anchor_f + scale * a for a in anomalies)


def _check_finite(**values: float) -> None:
    for name, value in values.items():
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite, got {value!r}")


def _check_sigma(sigma_floor_f: float) -> None:
    if not (math.isfinite(sigma_floor_f) and sigma_floor_f > 0):
        raise ValueError(f"sigma_floor_f must be a positive finite number, got {sigma_floor_f!r}")
