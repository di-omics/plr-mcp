"""Is a second plate worth it? 5 choices for a flagged curve, scored on the simulator.

Every first plate (30 per assay, 3 assays) is judged. Each row the rule flags
is then taken 5 ways:

  moved             move the row's doses 64-fold and run a second plate (the rule)
  same              run a second plate at the original doses, judged by the rule
  same_inside       run that same plate, but report its fit if it is inside the
                    doses that were tested
  first_fit_inside  run no second plate, and report the first plate's fitted
                    midpoint if it is inside the doses that were tested
  first_fit         run no second plate, and report that fit whatever it says

The rule does not report a midpoint above a third of the top dose. So at the
original doses, `same` reports nothing above 33.3 nM, and every flagged row's
first fit was above that. Both _inside choices can report up to the 100 nM top
dose, so compare those 2 with each other. Both also need the duplicates, the fit
and the response to pass, as they did for every flagged row's first fit. A
same-dose fit inside the rule's own range must pass its bracket and height
checks too.

The second plates share their noise and differ only in their doses. Only now
are the hidden values used. A reported midpoint is right when it is within
2-fold of the hidden one, and wrong otherwise. The stricter count also needs a
hidden response of at least half the reference, because a midpoint means little
for a peptide that barely responds. In the same way, a "no response" call is
right when the hidden response is below half the reference. A second plate
whose controls fail settles nothing, and its rows still count as rows.

A first plate whose controls fail flags nothing. The rule would repeat it, but
this comparison does not follow repeats.

4 CSV files hold the results:

  second_plate_rows.csv        every flagged row, and what each choice gave
  second_plate_summary.csv     the scores, by assay and choice
  second_plate_first_pass.csv  what the rule did with every row on the first
                               plates, its mistakes included
  second_plate_draws.csv       the totals for draw 0 (the published screen) and
                               for other random draws of peptides and noise

The comparison only reads simulated plates. It sends nothing to an instrument.
Run `python -m plr_mcp.expert.compare --out results` to write the first 3, and
add `--draws 500` for the 4th (a few minutes, on every core).
"""

from __future__ import annotations

import argparse
import csv
import math
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from . import sim_assay
from .curves import (
    FAILED_CONTROLS,
    FLAGGED,
    NEEDS_HIGHER,
    NO_RESPONSE,
    REVIEW,
    ROWS,
    USABLE,
    Curve,
    PlateResult,
    judge,
    next_top,
    series_doses,
)
from .second_plate import load_card

CHOICES = ("moved", "same", "same_inside", "first_fit_inside", "first_fit")
ROWS_CSV, SUMMARY_CSV = "second_plate_rows.csv", "second_plate_summary.csv"
FIRST_CSV, DRAWS_CSV = "second_plate_first_pass.csv", "second_plate_draws.csv"
WITHIN_FOLD = 2
RESPONDING = 0.5

Taken = Tuple[str, Optional[float]]  # the row's label and the midpoint reported, if any


def is_right(midpoint: float, hidden: sim_assay.Peptide) -> bool:
    return abs(math.log2(midpoint / hidden.midpoint)) <= math.log2(WITHIN_FOLD)


@dataclass(frozen=True)
class Screen:
    """1 simulated screen: every first plate, judged. Draw 0 is the published one."""

    card: Dict[str, Any]
    draw: int
    plates: Dict[Tuple[str, int], PlateResult]  # by assay and plate number


@dataclass(frozen=True)
class FirstRow:
    """1 row of a first plate whose controls passed."""

    assay: str
    plate: int
    number: int  # 0 to 15
    label: str
    curve: Curve
    hidden: sim_assay.Peptide

    @property
    def responds(self) -> bool:
        return self.hidden.response >= RESPONDING


@dataclass(frozen=True)
class TakenRow:
    """1 row of a first plate, and what each choice reports for it."""

    assay: str
    plate: int
    row: str
    top_response: float  # response at the first plate's top dose
    taken: Dict[str, Taken]  # 1 entry per choice
    hidden: sim_assay.Peptide

    def right(self, choice: str) -> bool:
        midpoint = self.taken[choice][1]
        return midpoint is not None and is_right(midpoint, self.hidden)


def _if_inside(curve: Curve, what: str) -> Taken:
    """Report a fit that is inside its doses, unless its label says more than "near an edge"."""
    inside = curve.lowest_dose <= curve.midpoint <= curve.top_dose
    return (USABLE, curve.midpoint) if inside and what in (USABLE, *FLAGGED) else (what, None)


def run_screen(card: Dict[str, Any], draw: int = 0) -> Screen:
    """Read and judge every first plate of 1 draw."""
    first = [series_doses(card["doses"]["first_top_M"], card["doses"])] * len(ROWS)
    plates = {
        (assay, plate): judge(sim_assay.simulate_read(assay, plate, first, draw), card)
        for assay in sim_assay.ASSAYS
        for plate in range(1, sim_assay.POSITIONS + 1)
    }
    return Screen(card, draw, plates)


def first_rows(screen: Screen) -> List[FirstRow]:
    """Every row of every first plate whose controls passed."""
    out = []
    for (assay, plate), result in screen.plates.items():
        hidden = sim_assay.hidden_peptides(assay, plate, screen.draw)
        for r, curve in result.curves.items():
            out.append(FirstRow(assay, plate, r, result.labels[r], curve, hidden[r]))
    return out


def take(screen: Screen, assay: str, plate: int, moves: Mapping[int, str]) -> List[TakenRow]:
    """What each choice reports for some rows of 1 first plate. `moves` gives the
    label that says which way each row's doses move."""
    card, doses, result = screen.card, screen.card["doses"], screen.plates[assay, plate]
    first_top, second = doses["first_top_M"], plate + card["retest_plate_offset"]
    tops = [next_top(first_top, moves.get(r, USABLE), doses) for r in range(len(ROWS))]
    seconds = {}
    for choice, plate_tops in (("moved", tops), ("same", [first_top] * len(ROWS))):
        plate_doses = [series_doses(top, doses) for top in plate_tops]
        signal = sim_assay.simulate_read(assay, second, plate_doses, screen.draw)
        seconds[choice] = judge(signal, card, plate_tops, list(moves))
    hidden = sim_assay.hidden_peptides(assay, plate, screen.draw)
    out = []
    for r in moves:
        curve, taken = result.curves[r], {}
        for choice, second_result in seconds.items():
            what = second_result.labels[r]
            midpoint = second_result.curves[r].midpoint if what == USABLE else None
            taken[choice] = (what, midpoint)
        same = seconds["same"]
        what = same.labels[r]
        taken["same_inside"] = _if_inside(same.curves[r], what) if same.passed else (what, None)
        taken["first_fit_inside"] = _if_inside(curve, moves[r])
        taken["first_fit"] = (USABLE, curve.midpoint)
        out.append(TakenRow(assay, plate, ROWS[r], curve.response[-1], taken, hidden[r]))
    return out


def flagged_rows(screen: Screen) -> List[TakenRow]:
    """Every row the rule flags on a first plate, with what each choice reports for it."""
    out = []
    for (assay, plate), result in screen.plates.items():
        flagged = {r: result.labels[r] for r in result.flagged()}
        if flagged:
            out += take(screen, assay, plate, flagged)
    return out


def above_top_edge(row: FirstRow, card: Mapping[str, Any]) -> bool:
    """The fitted midpoint is above a third of the top dose, as in the rule."""
    return row.curve.midpoint > row.curve.top_dose / card["limits"]["edge_fold"]


def dropped_above_edge(screen: Screen) -> List[TakenRow]:
    """The rows the rule drops as no response although their fitted midpoint is above
    the top edge, with what a second plate would have given them."""
    moves: Dict[Tuple[str, int], Dict[int, str]] = {}
    for row in first_rows(screen):
        if row.label == NO_RESPONSE and above_top_edge(row, screen.card):
            moves.setdefault((row.assay, row.plate), {})[row.number] = NEEDS_HIGHER
    out = []
    for (assay, plate), rows in moves.items():
        out += take(screen, assay, plate, rows)
    return out


def score(rows: Sequence[TakenRow], choice: str) -> Dict[str, int]:
    """What 1 choice got from the flagged rows."""
    taken = [row.taken[choice] for row in rows]
    reported = sum(1 for _, midpoint in taken if midpoint is not None)
    right = [row for row in rows if row.right(choice)]
    plates = len({(row.assay, row.plate) for row in rows})
    return {
        "flagged_rows": len(rows),
        "second_plates": 0 if choice.startswith("first_fit") else plates,
        "midpoints_reported": reported,
        "within_2_fold": len(right),
        "over_2_fold_off": reported - len(right),
        "within_2_fold_and_responding": sum(
            1 for row in right if row.hidden.response >= RESPONDING
        ),
        "called_no_response": sum(1 for what, _ in taken if what == NO_RESPONSE),
        "called_no_response_and_not_responding": sum(
            1
            for row in rows
            if row.taken[choice][0] == NO_RESPONSE and row.hidden.response < RESPONDING
        ),
        "failed_controls": sum(1 for what, _ in taken if what == FAILED_CONTROLS),
        "still_open": sum(
            1 for what, _ in taken if what not in (USABLE, NO_RESPONSE, FAILED_CONTROLS)
        ),
    }


def summary(rows: Sequence[TakenRow]) -> Dict[Tuple[str, str], Dict[str, int]]:
    """The scores by (assay or "all", choice)."""
    groups = {assay: [r for r in rows if r.assay == assay] for assay in sim_assay.ASSAYS}
    groups["all"] = list(rows)
    return {(name, c): score(group, c) for name, group in groups.items() for c in CHOICES}


def _first_pass(
    screen: Screen, assays: Sequence[str], rows: Sequence[FirstRow], dropped: Sequence[TakenRow]
) -> Dict[str, int]:
    plates = [result for (assay, _), result in screen.plates.items() if assay in assays]
    rows = [row for row in rows if row.assay in assays]
    by_label = {
        what: [row for row in rows if row.label == what]
        for what in (USABLE, NO_RESPONSE, REVIEW, NEEDS_HIGHER)
    }
    reported, silent = by_label[USABLE], by_label[NO_RESPONSE]
    right = [row for row in reported if is_right(row.curve.midpoint, row.hidden)]
    edge = screen.card["doses"]["first_top_M"] / screen.card["limits"]["edge_fold"]
    target = [row for row in rows if row.responds and row.hidden.midpoint > edge]
    flagged = [row for row in rows if row.label in FLAGGED]
    rising = [row for row in dropped if row.assay in assays]
    flagged_plates = {(row.assay, row.plate) for row in flagged}
    return {
        "plates": len(plates),
        "plates_failed_controls": sum(1 for result in plates if not result.passed),
        "rows_judged": len(rows),
        "midpoints_reported": len(reported),
        "within_2_fold": len(right),
        "over_2_fold_off": len(reported) - len(right),
        "called_no_response": len(silent),
        "called_no_response_but_responding": sum(1 for row in silent if row.responds),
        "review": len(by_label[REVIEW]),
        "flagged": len(flagged),
        "second_plates": len(flagged_plates),
        # The rows this rule is for: they respond, and their hidden midpoint is above a
        # third of the top dose. The 3 assays test the same peptides, so 1 peptide can be
        # in up to 3 of these rows.
        "target_rows": len(target),
        "target_flagged": sum(1 for row in target if row.label == NEEDS_HIGHER),
        "target_called_no_response": sum(1 for row in target if row.label == NO_RESPONSE),
        "target_reported": sum(1 for row in target if row.label == USABLE),
        "target_reported_within_2_fold": sum(1 for row in right if row in target),
        # Rows dropped although their fitted midpoint is above the top edge, and what a
        # second plate would have given them.
        "dropped_above_edge": len(rising),
        "dropped_above_edge_but_responding": sum(
            1 for row in rising if row.hidden.response >= RESPONDING
        ),
        "second_plates_if_they_moved_too": len(
            flagged_plates | {(row.assay, row.plate) for row in rising}
        ),
        "second_plate_would_be_right": sum(1 for row in rising if row.right("moved")),
        "second_plate_would_be_wrong": sum(
            1 for row in rising if row.taken["moved"][1] is not None and not row.right("moved")
        ),
    }


def first_pass(screen: Screen) -> Dict[str, Dict[str, int]]:
    """What the rule did with every row on the first plates, by assay or "all"."""
    rows, dropped = first_rows(screen), dropped_above_edge(screen)
    groups: Dict[str, Sequence[str]] = {assay: (assay,) for assay in sim_assay.ASSAYS}
    groups["all"] = tuple(sim_assay.ASSAYS)
    return {name: _first_pass(screen, assays, rows, dropped) for name, assays in groups.items()}


def draw_totals(draw: int) -> Dict[str, int]:
    """1 line of second_plate_draws.csv: the totals of 1 draw, over all 3 assays."""
    screen = run_screen(load_card()[0], draw)
    flagged = flagged_rows(screen)
    scores = {choice: score(flagged, choice) for choice in CHOICES}
    rows = first_rows(screen)
    reported = [row for row in rows if row.label == USABLE]
    silent = [row for row in rows if row.label == NO_RESPONSE]
    out = {
        "draw": draw,
        "flagged_rows": len(flagged),
        "second_plates": scores["moved"]["second_plates"],
    }
    for choice, got in scores.items():
        out[f"{choice}_right"] = got["within_2_fold"]
        out[f"{choice}_wrong"] = got["over_2_fold_off"]
    for choice in ("moved", "same"):
        got, calls = scores[choice], "called_no_response"
        out[f"{choice}_{calls}"] = got[calls]
        out[f"{choice}_{calls}_but_responding"] = got[calls] - got[f"{calls}_and_not_responding"]
    out["first_plates_reported"] = len(reported)
    out["first_plates_over_2_fold_off"] = sum(
        1 for row in reported if not is_right(row.curve.midpoint, row.hidden)
    )
    out["first_plates_called_no_response"] = len(silent)
    out["first_plates_called_no_response_but_responding"] = sum(1 for r in silent if r.responds)
    return out


def _nm(value: Optional[float]) -> str:
    return "" if value is None else f"{value * 1e9:.4g}"


def _write_csv(path: Path, header: Sequence[str], rows: Sequence[Sequence[Any]]) -> Path:
    with open(path, "w", newline="") as f:
        out = csv.writer(f, lineterminator="\n")
        out.writerow(header)
        out.writerows(rows)
    return path


def write_results(folder: Path, screen: Screen) -> List[Path]:
    """Write every flagged row, the scores and the first-pass counts as CSV files."""
    folder.mkdir(parents=True, exist_ok=True)
    flagged, offset = flagged_rows(screen), screen.card["retest_plate_offset"]
    header = ["assay", "plate", "row", "response_at_top_dose", "first_fit_nM", "second_plate"]
    header += ["moved_label", "moved_nM", "same_label", "same_nM", "same_inside_nM"]
    header += ["hidden_midpoint_nM", "hidden_response"]
    lines = [
        [row.assay, row.plate, row.row, f"{row.top_response:.3f}"]
        + [_nm(row.taken["first_fit"][1]), row.plate + offset]
        + [row.taken["moved"][0], _nm(row.taken["moved"][1])]
        + [row.taken["same"][0], _nm(row.taken["same"][1]), _nm(row.taken["same_inside"][1])]
        + [_nm(row.hidden.midpoint), f"{row.hidden.response:.3f}"]
        for row in flagged
    ]
    paths = [_write_csv(folder / ROWS_CSV, header, lines)]
    scores = summary(flagged)
    header = ["assay", "choice", *next(iter(scores.values()))]
    lines = [[assay, choice, *got.values()] for (assay, choice), got in scores.items()]
    paths.append(_write_csv(folder / SUMMARY_CSV, header, lines))
    counts = first_pass(screen)
    header = ["assay", *next(iter(counts.values()))]
    lines = [[name, *got.values()] for name, got in counts.items()]
    paths.append(_write_csv(folder / FIRST_CSV, header, lines))
    return paths


def write_draws(folder: Path, last: int) -> Path:
    """Write the totals of draws 0 to `last` as a CSV file."""
    folder.mkdir(parents=True, exist_ok=True)
    with ProcessPoolExecutor() as pool:
        totals = list(pool.map(draw_totals, range(last + 1), chunksize=4))
    return _write_csv(folder / DRAWS_CSV, list(totals[0]), [list(t.values()) for t in totals])


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m plr_mcp.expert.compare")
    parser.add_argument("--out", type=Path, required=True, help="folder for the CSV files")
    parser.add_argument(
        "--draws",
        type=int,
        default=0,
        metavar="N",
        help="also score draws 0 to N, and write them to " + DRAWS_CSV,
    )
    args = parser.parse_args(argv)
    if args.draws < 0:
        parser.error("--draws must be 0 or more")
    paths = write_results(args.out, run_screen(load_card()[0]))
    if args.draws:
        paths.append(write_draws(args.out, args.draws))
    for path in paths:
        print(path)


if __name__ == "__main__":
    main()
