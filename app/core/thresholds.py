"""Threshold selection for "at or above T" questions (SPEC §5.4, CORE-2).

- Candidates: integers `T ∈ [⌊x̂⌋ − 2, ⌈x̂⌉ + 3]` around the NBM anchor `x̂` (daily max, or the H1 hourly value).
- Valid: `0.15 ≤ P_ref(T) ≤ 0.85`.
- Band per question cycles low/mid/high by date and slot so a flat "50%" can't tie the baseline every time.
- Pick the valid `T` closest to the band's target probability; ties → lower `T`; no valid `T` → `None` (no question).

The probability for each candidate comes from a caller-supplied `p_of_threshold(T)` (normally
`app.core.reference.p_ref(...).p_ref`), so this module works the same for the Normal form and the member form.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

P_VALID_MIN = 0.15
P_VALID_MAX = 0.85

BAND_CYCLE: tuple[str, ...] = ("mid", "high", "low")
BAND_TARGETS: dict[str, float] = {"low": 0.30, "mid": 0.50, "high": 0.70}

SLOT_BY_CODE: dict[str, int] = {"D1": 0, "D2": 1}
H1_SLOT_BASE = 2
H1_TARGETS_PER_DAY = 3

# Distances closer than this count as a tie (so float noise can't break the "ties → lower T" rule).
_TIE_DECIMALS = 9


@dataclass(frozen=True)
class ThresholdOption:
    """One candidate threshold and its baseline probability."""

    threshold_f: int
    p_ref: float

    @property
    def valid(self) -> bool:
        """True when `P_ref(T)` is inside `[0.15, 0.85]`."""
        return is_valid_probability(self.p_ref)


@dataclass(frozen=True)
class ThresholdPick:
    """The chosen threshold for a question, with the band it aimed for and every candidate considered (for logs)."""

    threshold_f: int
    p_ref: float
    band: str
    target_p: float
    options: tuple[ThresholdOption, ...]


def is_valid_probability(p: float) -> bool:
    """True when a baseline probability makes a non-degenerate question: `0.15 ≤ p ≤ 0.85`."""
    return math.isfinite(p) and P_VALID_MIN <= p <= P_VALID_MAX


def question_slot(code: str, h1_index: int | None = None) -> int:
    """Band slot for a question code: D1 = 0, D2 = 1, H1 = 2 + index of its target hour (0/1/2 for 9 AM/3 PM/9 PM).

    Raises `ValueError` for codes without a band (S0 picks its threshold differently, §5.1) or a bad H1 index.
    """
    if code in SLOT_BY_CODE:
        return SLOT_BY_CODE[code]
    if code == "H1":
        if h1_index is None or not 0 <= h1_index < H1_TARGETS_PER_DAY:
            raise ValueError(f"H1 needs a target-hour index in 0..{H1_TARGETS_PER_DAY - 1}, got {h1_index!r}")
        return H1_SLOT_BASE + h1_index
    raise ValueError(f"no band slot for question code {code!r}")


def band_for(target_date: date, slot: int) -> str:
    """Band for a question: `["mid", "high", "low"][(target_date.toordinal() + slot) % 3]`."""
    return BAND_CYCLE[(target_date.toordinal() + slot) % len(BAND_CYCLE)]


def candidate_thresholds(anchor_f: float) -> list[int]:
    """Integer candidates `⌊x̂⌋ − 2 … ⌈x̂⌉ + 3` (inclusive), ascending."""
    if not math.isfinite(anchor_f):
        raise ValueError(f"anchor_f must be finite, got {anchor_f!r}")
    return list(range(math.floor(anchor_f) - 2, math.ceil(anchor_f) + 3 + 1))


def threshold_options(anchor_f: float, p_of_threshold: Callable[[int], float]) -> tuple[ThresholdOption, ...]:
    """Every candidate threshold with its `P_ref(T)`, ascending by `T` (valid or not)."""
    return tuple(ThresholdOption(t, p_of_threshold(t)) for t in candidate_thresholds(anchor_f))


def valid_thresholds(anchor_f: float, p_of_threshold: Callable[[int], float]) -> list[ThresholdOption]:
    """Candidates whose `P_ref(T)` is inside `[0.15, 0.85]`, ascending by `T`."""
    return [option for option in threshold_options(anchor_f, p_of_threshold) if option.valid]


def pick_threshold(anchor_f: float, band: str, p_of_threshold: Callable[[int], float]) -> ThresholdPick | None:
    """Valid `T` minimizing `|P_ref(T) − target(band)|`, ties → lower `T`. `None` when no candidate is valid.

    `T` is fixed when the question opens; later snapshots recompute `P_ref(T)` for the same `T` (don't re-pick).
    """
    target = BAND_TARGETS[band]
    options = threshold_options(anchor_f, p_of_threshold)
    valid = [option for option in options if option.valid]
    if not valid:
        return None
    best = min(valid, key=lambda o: (round(abs(o.p_ref - target), _TIE_DECIMALS), o.threshold_f))
    return ThresholdPick(threshold_f=best.threshold_f, p_ref=best.p_ref, band=band, target_p=target, options=options)
