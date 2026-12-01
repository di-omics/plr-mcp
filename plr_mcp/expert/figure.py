"""Draw row J before and after its second plate: docs/second_plate.svg.

The points and the fit come from the same code as the demo. Run
`python -m plr_mcp.expert.figure --out docs/second_plate.svg` to redraw it.
"""

from __future__ import annotations

import argparse
import math
from pathlib import Path
from typing import List, Optional

from . import sim_assay
from .curves import ROWS, Curve, judge, molar, next_top, series_doses
from .second_plate import load_card

ASSAY, PLATE, ROW = "ip1", 1, "J"
INK, MUTED, RULE = "#111111", "#666666", "#e3e3e3"
WIDTH, HEIGHT = 920, 400
PANEL_W, PANEL_H, TOP = 380, 220, 92
LEFTS = (64, 516)
X_MIN, X_MAX = -13.0, -5.0  # log10 of the dose in M
Y_MIN, Y_MAX = -0.2, 1.0


def _row(plate: int, top: float) -> Curve:
    card, _ = load_card()
    r = ROWS.index(ROW)
    tops = [card["doses"]["first_top_M"]] * len(ROWS)
    tops[r] = top
    doses = [series_doses(t, card["doses"]) for t in tops]
    return judge(sim_assay.simulate_read(ASSAY, plate, doses), card, tops, [r]).curves[r]


def _x(left: float, dose: float) -> float:
    return left + PANEL_W * (math.log10(dose) - X_MIN) / (X_MAX - X_MIN)


def _y(response: float) -> float:
    return TOP + PANEL_H * (Y_MAX - response) / (Y_MAX - Y_MIN)


def _text(x: float, y: float, words: str, size: int = 13, fill: str = INK, more: str = "") -> str:
    return f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{fill}"{more}>{words}</text>'


def _line(x1: float, y1: float, x2: float, y2: float, stroke: str = RULE) -> str:
    return (
        f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
        f'stroke="{stroke}" stroke-width="1"/>'
    )


def _panel(left: int, curve: Curve, title: str, note: str, midpoint: bool) -> List[str]:
    doses = series_doses(curve.top_dose, load_card()[0]["doses"])
    out = [_text(left, 36, title, 20), _text(left, 60, note, 14, MUTED)]
    for response in (0.0, 0.5, 1.0):
        out.append(_line(left, _y(response), left + PANEL_W, _y(response)))
        more = ' text-anchor="end"'
        out.append(_text(left - 10, _y(response) + 4, f"{response:g}", 13, MUTED, more))
    for dose in (1e-12, 1e-10, 1e-8, 1e-6):
        more = ' text-anchor="middle"'
        out.append(_text(_x(left, dose), TOP + PANEL_H + 22, molar(dose), 13, MUTED, more))
    if midpoint:
        path = []
        for step in range(121):
            dose = 10 ** (math.log10(doses[0]) + step / 120 * math.log10(doses[-1] / doses[0]))
            c = (dose / curve.midpoint) ** curve.slope
            path.append(f"{_x(left, dose):.1f},{_y(curve.plateau * c / (1 + c)):.1f}")
        points = " ".join(path)
        out.append(
            f'<polyline points="{points}" fill="none" stroke="{MUTED}" stroke-width="2" '
            'stroke-linejoin="round" stroke-linecap="round"/>'
        )
        x = _x(left, curve.midpoint)
        out.append(_line(x, _y(curve.plateau / 2), x, _y(Y_MIN), INK))
        more = ' text-anchor="end"'
        out.append(_text(x - 8, _y(-0.14), f"midpoint {molar(curve.midpoint)}", more=more))
    else:
        x = _x(left, curve.top_dose)
        out.append(_line(x, _y(Y_MAX), x, _y(Y_MIN), INK))
        more = ' text-anchor="end"'
        out.append(_text(x - 8, _y(0.9), f"top dose, {molar(curve.top_dose)}", more=more))
    for dose, response in zip(doses, curve.response):
        out.append(
            f'<circle cx="{_x(left, dose):.1f}" cy="{_y(response):.1f}" r="5" fill="{INK}" '
            'stroke="#ffffff" stroke-width="2"/>'
        )
    return out


def draw() -> str:
    card, _ = load_card()
    first_top = card["doses"]["first_top_M"]
    before = _row(PLATE, first_top)
    second = PLATE + card["retest_plate_offset"]
    after = _row(second, next_top(first_top, "needs_higher_doses", card["doses"]))
    fold = card["doses"]["shift_fold"]
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {HEIGHT}" role="img" '
        'font-family="\'Helvetica Neue\', Helvetica, Arial, sans-serif" font-weight="300">',
        f"<title>Row {ROW}, before and after its second plate (simulated)</title>",
        f'<rect width="{WIDTH}" height="{HEIGHT}" fill="#ffffff"/>',
        *_panel(LEFTS[0], before, f"Plate {PLATE}: still rising", "No midpoint reported", False),
        *_panel(
            LEFTS[1],
            after,
            f"Plate {second}: doses {fold}-fold higher",
            "The curve levels off, so the midpoint is reported",
            True,
        ),
        _text(
            LEFTS[0],
            HEIGHT - 22,
            f"Simulated IP-1 assay, row {ROW}. Each dot is the mean of 2 wells at 1 dose (log "
            "scale). Response: 0 = vehicle, 1 = reference.",
            13,
            MUTED,
        ),
        "</svg>",
    ]
    return "\n".join(parts) + "\n"


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m plr_mcp.expert.figure")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    args.out.write_text(draw())
    print(args.out)


if __name__ == "__main__":
    main()
