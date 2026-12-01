"""Judge 1 dose-response plate: the controls, the curve in each row, and its label.

The plate is a 384-well plate with 1 peptide per row (A to P). Columns 1-2 hold
vehicle, columns 23-24 the reference agonist. Columns 3-12 hold the 10 doses,
lowest first, and columns 13-22 repeat them. Signals are scaled so that the
vehicle mean is 0 and the reference mean is 1, which works whether the raw
signal rises or falls with the response.

The limits come from the call's card (second_plate.json). The order of the
checks, the settings of the fit and the bracket test are in this file. Pure
Python, no random numbers.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from operator import mul
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

ROWS = "ABCDEFGHIJKLMNOP"
N_COLS = 24
N_WELLS = len(ROWS) * N_COLS
VEHICLE_COLS = (0, 1)
REFERENCE_COLS = (22, 23)
DOSE_COLS = (2, 12)  # where each replicate's doses start

# Labels. The controls come first, then label() tries the rest in this order, except
# that a midpoint that is not bracketed, or a curve that is too tall, goes to review last.
FAILED_CONTROLS = "failed_controls"  # the plate's controls failed: nothing on it counts
REVIEW = "review"  # duplicates disagree, the fit is poor, the midpoint is not bracketed, or a
# taller curve than the fit allows would fit better
NO_RESPONSE = "no_response"  # the fitted curve never reaches half the reference response
NEEDS_LOWER = "needs_lower_doses"  # the fitted midpoint is below the low edge
NEEDS_HIGHER = "needs_higher_doses"  # it is above the top edge: the curve still rises, or it
# is flat so far and the fit guesses a curve past the top dose
USABLE = "usable"  # the midpoint sits inside the doses tested
FLAGGED = (NEEDS_HIGHER, NEEDS_LOWER)

# The fit tries every candidate midpoint with every slope. Candidate midpoints are 12%
# apart, so a reported midpoint is good to about 2 digits. Every candidate curve starts at
# vehicle (0) and levels off between 0 and _PLATEAU_MAX.
_SLOPES = (0.6, 0.8, 1, 1.2, 1.4, 1.7)
_GRID_STEP = 0.05  # log10 units between candidate midpoints
_GRID_MARGIN = 0.6  # log10 units the grid reaches past the lowest and highest dose
_PLATEAU_MAX = 1.5


@dataclass(frozen=True)
class Controls:
    vehicle_mean: float
    reference_mean: float
    vehicle_cv: float  # percent
    reference_cv: float  # percent
    z_prime: float

    @property
    def signal(self) -> str:
        """Which way the raw signal goes as the response rises."""
        return "falls" if self.reference_mean < self.vehicle_mean else "rises"

    def passes(self, limits: Dict[str, Any]) -> bool:
        cv_max = limits["control_cv_max_percent"]
        return (
            self.z_prime >= limits["z_prime_min"]
            and self.vehicle_cv <= cv_max
            and self.reference_cv <= cv_max
        )


@dataclass(frozen=True)
class Curve:
    """The fitted curve of 1 row. Doses and midpoint are in M, responses are scaled."""

    row: str
    response: Tuple[float, ...]  # mean of the 2 replicates, lowest dose first
    duplicate_gap: float  # the largest difference between 2 replicates
    midpoint: float
    plateau: float
    slope: float
    rms: float
    lowest_dose: float
    top_dose: float
    bracketed: bool  # the 2 lowest doses sit below half the plateau, the 2 highest above it
    too_tall: bool = False  # a curve above _PLATEAU_MAX would fit better, so the fit is bent


def series_doses(top: float, doses: Dict[str, Any]) -> List[float]:
    """The doses of a series that starts at `top`, lowest first."""
    points, fold = doses["points"], doses["fold"]
    return [top / fold ** (points - 1 - d) for d in range(points)]


def _mean_sd(values: Sequence[float]) -> Tuple[float, float]:
    mean = sum(values) / len(values)
    return mean, math.sqrt(sum((v - mean) * (v - mean) for v in values) / (len(values) - 1))


def read_controls(signal: Sequence[float]) -> Controls:
    """Z prime and CVs from the 32 vehicle and 32 reference wells."""
    rows = range(len(ROWS))
    low, low_sd = _mean_sd([signal[r * N_COLS + c] for r in rows for c in VEHICLE_COLS])
    high, high_sd = _mean_sd([signal[r * N_COLS + c] for r in rows for c in REFERENCE_COLS])
    window = abs(low - high)
    z_prime = 1 - 3 * (low_sd + high_sd) / window if window else -math.inf
    return Controls(low, high, 100 * low_sd / low, 100 * high_sd / high, z_prime)


_grids: Dict[Tuple[float, ...], List[Tuple[float, float, Tuple[float, ...], float]]] = {}


def _grid(first: Tuple[float, ...]) -> List[Tuple[float, float, Tuple[float, ...], float]]:
    """Candidate curves (midpoint, slope, shape at each dose, sum of squares) for a
    first-pass series. A moved series uses the same candidates, moved with its doses."""
    if first not in _grids:
        out = []
        log_mid = math.log10(first[0]) - _GRID_MARGIN
        end = math.log10(first[-1]) + _GRID_MARGIN
        while log_mid <= end + 1e-9:
            mid = math.pow(10, log_mid)
            for slope in _SLOPES:
                shape = []
                for dose in first:
                    c = math.pow(dose / mid, slope)
                    shape.append(c / (1 + c))
                out.append((mid, slope, tuple(shape), sum(f * f for f in shape)))
            log_mid += _GRID_STEP
        _grids[first] = out
    return _grids[first]


def highest_tried(top: float, doses: Dict[str, Any]) -> float:
    """The highest midpoint the fit tries for a row whose highest dose is `top`."""
    first = tuple(series_doses(doses["first_top_M"], doses))
    return _grid(first)[-1][0] * (top / doses["first_top_M"])


def fit_row(
    signal: Sequence[float], row: int, controls: Controls, top: float, doses: Dict[str, Any]
) -> Curve:
    """Fit plateau, midpoint and slope to 1 row whose highest dose is `top`."""
    low, window = controls.vehicle_mean, controls.reference_mean - controls.vehicle_mean
    points = doses["points"]
    reps = [
        [(signal[row * N_COLS + start + d] - low) / window for d in range(points)]
        for start in DOSE_COLS
    ]
    y = [(a + b) / 2 for a, b in zip(*reps)]
    gap = max(abs(a - b) for a, b in zip(*reps))
    first = tuple(series_doses(doses["first_top_M"], doses))
    yy = sum(v * v for v in y)
    best_sse, best = 1e9, (1.0, 1.0, 0.0)  # midpoint, slope, plateau
    free_sse, too_tall = 1e9, False  # the best fit if its height had no limit
    for mid, slope, shape, square in _grid(first):
        dot = sum(map(mul, y, shape))
        height = dot / square
        if yy - height * dot < free_sse:
            free_sse, too_tall = yy - height * dot, height > _PLATEAU_MAX
        plateau = max(0.0, min(_PLATEAU_MAX, height))
        sse = yy - 2 * plateau * dot + plateau * plateau * square
        if sse < best_sse:
            best_sse, best = sse, (mid, slope, plateau)
    mid, slope, plateau = best
    moved = top / doses["first_top_M"]
    return Curve(
        row=ROWS[row],
        response=tuple(y),
        duplicate_gap=gap,
        midpoint=mid * moved,
        plateau=plateau,
        slope=slope,
        rms=math.sqrt(max(0.0, best_sse) / points),
        lowest_dose=first[0] * moved,
        top_dose=first[-1] * moved,
        bracketed=(y[0] + y[1]) / 2 < plateau / 2 < (y[-2] + y[-1]) / 2,
        too_tall=too_tall,
    )


def label(curve: Curve, limits: Dict[str, Any]) -> str:
    """What 1 curve on a plate whose controls passed says about its peptide."""
    if curve.duplicate_gap > limits["duplicate_gap_max"] or curve.rms > limits["fit_rms_max"]:
        return REVIEW
    if curve.plateau < limits["response_min"]:
        return NO_RESPONSE
    if curve.midpoint < curve.lowest_dose * limits["edge_fold"]:
        return NEEDS_LOWER
    if curve.midpoint > curve.top_dose / limits["edge_fold"]:
        return NEEDS_HIGHER
    # A very tall curve bends the fit to a midpoint that is too low, even while it still rises.
    return USABLE if curve.bracketed and not curve.too_tall else REVIEW


def next_top(top: float, what: str, doses: Dict[str, Any]) -> float:
    """The highest dose for a row's next plate: moved only for a flagged row."""
    if what == NEEDS_HIGHER:
        return min(doses["top_max_M"], top * doses["shift_fold"])
    if what == NEEDS_LOWER:
        return max(doses["top_min_M"], top / doses["shift_fold"])
    return top


@dataclass(frozen=True)
class PlateResult:
    """1 judged plate. When the controls fail nothing on the plate counts, so
    there are no curves and every row is labelled failed_controls."""

    controls: Controls
    passed: bool
    curves: Dict[int, Curve]  # by row number, 0 to 15
    labels: Dict[int, str]

    def flagged(self) -> List[int]:
        """Row numbers whose doses should move."""
        return [r for r, what in self.labels.items() if what in FLAGGED]


def judge(
    signal: Sequence[float],
    card: Dict[str, Any],
    tops: Optional[Sequence[float]] = None,
    rows: Optional[Iterable[int]] = None,
) -> PlateResult:
    """Judge a plate. `tops` is each row's highest dose (default: the first range)
    and `rows` the row numbers to judge (default: all 16)."""
    doses, limits = card["doses"], card["limits"]
    tops = tops if tops is not None else [doses["first_top_M"]] * len(ROWS)
    rows = list(range(len(ROWS)) if rows is None else rows)
    controls = read_controls(signal)
    if not controls.passes(limits):
        return PlateResult(controls, False, {}, {r: FAILED_CONTROLS for r in rows})
    curves = {r: fit_row(signal, r, controls, tops[r], doses) for r in rows}
    return PlateResult(controls, True, curves, {r: label(c, limits) for r, c in curves.items()})


def molar(value: float) -> str:
    """A concentration for people: 6.4 uM, 54.7 nM, 24 pM."""
    for unit, name in ((1e-6, "uM"), (1e-9, "nM"), (1e-12, "pM")):
        if value >= 0.9995 * unit or name == "pM":
            break
    return f"{value / unit:.3g} {name}"
