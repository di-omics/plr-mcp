"""A simulated 384-well assay: the stand-in for the wet lab in the second-plate demo.

No compound, target or run is behind these numbers. They follow the shape of 3
kinds of cell assay: ip1 (the signal falls as the response rises), camp and arr
(it rises). Each made-up peptide has a hidden midpoint, response and slope, and
every well gets noise. About 1 plate in 11 is made noisy, so that the control
check has something to catch, and about 1 plate in 10 gets 1 bad well.

The same assay, plate number, doses and draw always give the same signals.
Plates n and n + 30 hold the same peptides. A plate's noise depends on its
number and not on its doses, so 2 dose ranges can be compared on the same noise.

Draw 0 is the published screen. Any other draw number gives new peptides and
new noise, so compare.py can show how much its results owe to chance.

This is a Python port of the author's own JavaScript model of this screen.
tests/test_second_plate.py checks draw 0 against values from the original.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from typing import Callable, Dict, List, Sequence, Tuple

from .curves import DOSE_COLS, N_COLS, ROWS, VEHICLE_COLS, REFERENCE_COLS

ASSAYS: Dict[str, Tuple[float, float, int]] = {  # vehicle signal, reference signal, noise seed
    "ip1": (5200, 1500, 11),
    "camp": (21000, 168000, 97),
    "arr": (9000, 63000, 53),
}
POSITIONS = 30  # plates in 1 pass: plate n + 30 holds the same peptides as plate n
_ASSAY_SD = 0.3  # log10 units between a peptide's own midpoint and 1 assay's view of it
_ASSAY_LOSS = 0.06  # how often a peptide gives no response in 1 of the assays
_KINDS = {  # log10 midpoint, its spread, and the share of peptides with no response
    "gain": (-9.0, 0.52, 0.15),
    "keep": (-8.0, 0.46, 0.25),
    "lose": (-7.7, 0.4, 0.8),
}
_M32 = 0xFFFFFFFF
Rng = Callable[[], float]


def _rng(seed: int) -> Rng:
    """mulberry32, a 32-bit generator of numbers from 0 up to 1."""
    state = seed & _M32

    def draw() -> float:
        nonlocal state
        state = (state + 0x6D2B79F5) & _M32
        t = state
        t = ((t ^ (t >> 15)) * (t | 1)) & _M32
        t ^= (t + (((t ^ (t >> 7)) * (t | 61)) & _M32)) & _M32
        return (t ^ (t >> 14)) / 4294967296

    return draw


def _seed(seed: int, draw: int) -> int:
    """The seed of 1 generator in 1 draw. Draw 0 keeps the published seed."""
    if draw == 0:
        return seed
    return int.from_bytes(hashlib.sha256(f"{seed}:{draw}".encode()).digest()[:4], "big")


def _gauss(rnd: Rng) -> float:
    u, w = max(1e-9, rnd()), rnd()
    return math.sqrt(-2 * math.log(u)) * math.cos(2 * math.pi * w)


def _kinds_by_position() -> List[str]:
    kinds = ["gain"] * 6 + ["lose"] * 8 + ["keep"] * (POSITIONS - 14)
    rnd = _rng(86243)
    for i in range(len(kinds) - 1, 0, -1):
        j = math.floor(rnd() * (i + 1))
        kinds[i], kinds[j] = kinds[j], kinds[i]
    return kinds


KINDS_BY_POSITION = tuple(_kinds_by_position())


@dataclass(frozen=True)
class Peptide:
    """The hidden truth about 1 peptide in 1 assay. The rule never sees it."""

    midpoint: float  # M
    response: float  # 1 = the reference response
    slope: float


def hidden_peptides(assay: str, plate: int, draw: int = 0) -> List[Peptide]:
    """The 16 peptides on a plate, as 1 assay sees them."""
    position = (plate - 1) % POSITIONS
    mid, spread, dead_share = _KINDS[KINDS_BY_POSITION[position]]
    own = _rng(_seed((position + 1) * 104729 + 17, draw))
    seen = _rng(_seed((position + 1) * 7907 + ASSAYS[assay][2] * 31, draw))
    out = []
    for _ in ROWS:
        log_mid = mid + spread * _gauss(own)
        dead = own() < dead_share
        response, slope, residual = 0.45 + 0.6 * own(), 0.8 + 0.5 * own(), 0.08 * own()
        shift = _gauss(seen)
        lost = seen() < _ASSAY_LOSS
        scale = seen()
        if dead or lost:
            response = residual
        else:
            response = max(0.3, min(1.05, response + 0.2 * (scale - 0.5)))
        out.append(Peptide(math.pow(10, log_mid + _ASSAY_SD * shift), response, slope))
    return out


def simulate_read(
    assay: str, plate: int, doses: Sequence[Sequence[float]], draw: int = 0
) -> List[float]:
    """The 384 raw signals (A1, A2, ... P24) of a plate. doses[row] lists that row's
    doses in M, lowest first."""
    vehicle, reference, salt = ASSAYS[assay]
    peptides = hidden_peptides(assay, plate, draw)
    rnd = _rng(_seed(plate * 2654435761 + salt, draw))
    # A small shift shared by the plate and, now and then, 1 bad sample well.
    # Neither touches the controls.
    sample = _rng(_seed(plate * 3911 + salt, draw))
    run_shift = math.pow(10, (sample() - 0.5) * 0.18)
    bad_row = math.floor(sample() * len(ROWS)) if sample() < 0.10 else -1
    bad_dose = math.floor(sample() * 10)
    cv = 0.035 + 0.02 * rnd()  # a normal plate
    if rnd() < 0.09:  # a noisy plate, past the noise at which Z prime falls to 0.5
        cv = abs(vehicle - reference) / (6 * (vehicle + reference)) * (1.25 + 0.6 * rnd())
    signal = []
    for r, peptide in enumerate(peptides):
        for col in range(N_COLS):
            if col in VEHICLE_COLS:
                fraction = 0.0
            elif col in REFERENCE_COLS:
                fraction = 1.0
            else:
                replicate = 0 if col < DOSE_COLS[1] else 1
                d = col - DOSE_COLS[replicate]
                at_dose = math.pow(doses[r][d], peptide.slope)
                at_mid = math.pow(peptide.midpoint * run_shift, peptide.slope)
                fraction = peptide.response * at_dose / (at_mid + at_dose)
                if r == bad_row and d == bad_dose and replicate == 1:
                    fraction += -0.48 if fraction > 0.5 else 0.48
            mean = vehicle + (reference - vehicle) * min(1.05, fraction)
            signal.append(max(0.05 * mean, mean * (1 + cv * _gauss(rnd))))
    return signal
