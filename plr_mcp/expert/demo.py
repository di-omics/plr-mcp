"""Run the second-plate call from start to end: `uv run plr-mcp-second-plate`.

Each plate gets its own run folder and its own plr-mcp server, over real MCP
stdio on the chatterbox backend:

  1 open    the rule goes into the run record
  2 saw     the plate is read (a simulated reader export)
  3 decide  the rule picks the next step
  4 action  for a second plate, its worklist is sent as plr-mcp calls
  5 check   the second plate is read at the doses that the recorded moves
            made, and judged by the same rule

By default it runs 2 plates. On ip1 plate 1, row J is still rising at its top
dose and row P is flat so far, and the rule flags both. On ip1 plate 21 the
controls fail. Then it prints what 5 choices would have reported for every
flagged row. `--lose-reply` loses the reply to the first move instead: the run
must go on hold and report no second-plate midpoint. (The midpoints that decide
returned for the first plate still stand.)

The runner is plain code: no AI model picks the steps. sim_assay.py stands in
for the assay and its reader. It reads the second plate at the doses that
series.py works out from the recorded moves, on the wells as the worklist says
they were filled. Filling those wells, incubation and moving plates are not
simulated.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from mcp import ClientSession

from ..runlog import RECORD_FILE
from ..slice.cli import default_runs_root, fresh_run_dir
from ..slice.runner import Printer, call, plr_server, relative
from . import compare, sim_assay
from .curves import (
    NEEDS_HIGHER,
    NEEDS_LOWER,
    NO_RESPONSE,
    ROWS,
    USABLE,
    highest_tried,
    judge,
    molar,
    series_doses,
)
from .second_plate import READS_DIR, TOOL, load_card
from .series import doses_made, match, ran_after, wells_before_top

DEFAULT_PLATES = (("ip1", 1), ("ip1", 21))
FAULT = "lose_ack_after_execute"
NAMES = {"ip1": "IP-1", "camp": "cAMP", "arr": "beta-arrestin"}
Reply = Dict[str, Any]


class Stopped(RuntimeError):
    """The server refused a call, or its reply was lost, so the demo stops."""


@dataclass
class Run:
    """1 plate's run: its folder, its card and how it has gone so far."""

    case_dir: Path
    assay: str
    plate: int
    out: Printer
    card: Dict[str, Any]
    verdict: Dict[str, Any] = field(default_factory=dict)

    def action_id(self, step: str) -> str:
        return f"{self.assay}-p{self.plate:03d}.{step}"

    def first_doses(self) -> List[List[float]]:
        """Every row at the first dose range."""
        doses = self.card["doses"]
        return [series_doses(doses["first_top_M"], doses)] * len(ROWS)

    def save_read(self, plate: int, doses: Sequence[Sequence[float]]) -> str:
        """Read a simulated plate into reads/, like a reader's export file."""
        name = f"{self.assay}-plate-{plate:03d}.json"
        folder = self.case_dir / READS_DIR
        folder.mkdir(exist_ok=True)
        signal = sim_assay.simulate_read(self.assay, plate, doses)
        read = {"assay": self.assay, "plate": plate, "simulated": True, "signal": signal}
        (folder / name).write_text(json.dumps(read) + "\n")
        return name

    def evidence(self, reply: Reply) -> Dict[str, Any]:
        return json.loads((self.case_dir / reply["file"]).read_text())


async def ask(s: ClientSession, tool: str, arguments: Dict[str, Any]) -> Reply:
    """Call 1 tool. Anything but a success reply stops the demo."""
    ack, payload = await call(s, tool, arguments)
    if ack != "yes":
        raise Stopped(payload if ack == "no" else f"no reply to {tool}")
    return payload


def _lines(reply: Reply) -> str:
    return f"record lines {reply['record_seqs'][0]}-{reply['record_seqs'][-1]}"


def _words(label: str) -> str:
    return label.replace("_", " ")


def _listed(names: Sequence[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _print_controls(run: Run, evidence: Mapping[str, Any]) -> None:
    c, limits = evidence["controls"], run.card["limits"]
    run.out(
        f"  controls {'pass' if c['pass'] else 'FAIL'}: Z prime {c['z_prime']:.2f} (at least "
        f"{limits['z_prime_min']:g}), CVs {c['vehicle_cv_percent']:.1f}% and "
        f"{c['reference_cv_percent']:.1f}% (at most {limits['control_cv_max_percent']}%)"
    )


def _print_row(run: Run, row: Mapping[str, Any]) -> None:
    """1 row's evidence: the responses at its 3 highest doses, and what the fit says."""
    last = list(zip(row["response"], row["doses_M"]))[-3:]
    seen = ", ".join(f"{response:.2f}" for response, _ in last)
    at = ", ".join(molar(dose) for _, dose in last)
    text = f"  row {row['row']}  {_words(row['label'])}: response {seen} at {at}."
    midpoint, edge = row["fit"]["midpoint_M"], run.card["limits"]["edge_fold"]
    low, top, fit = row["doses_M"][0], row["doses_M"][-1], molar(midpoint)
    if row["label"] == NEEDS_HIGHER:
        at_limit = midpoint >= highest_tried(top, run.card["doses"]) * (1 - 1e-9)
        text += (
            f" The fit says {fit}{' (the highest it tries)' if at_limit else ''}, above a third "
            f"of the top dose ({molar(top / edge)}), so it is not reported"
        )
    elif row["label"] == NEEDS_LOWER:
        text += (
            f" The fit says {fit}, below {edge} times the lowest dose ({molar(low * edge)}), "
            "so it is not reported"
        )
    elif row["label"] == USABLE:
        text += f" Midpoint {fit}: report it"
    elif row["label"] == NO_RESPONSE:
        text += " The fitted curve levels off below half the reference response: drop it"
    run.out(text, 9)


async def _open_and_decide(s: ClientSession, run: Run, show_rule: bool) -> Tuple[Reply, Dict]:
    out = run.out
    opened = await ask(s, TOOL, {"step": "open", "action_id": run.action_id("open")})
    which = "The rule" if show_rule else "The same rule"
    out(
        f"1 {which} goes in first ({_lines(opened)}; sha256 of its card "
        f"{opened['card_sha256'][:8]}, of its code {opened['code_sha256'][:8]})"
    )
    for part in ("saw", "rule", "action", "check") if show_rule else ():
        out(f"  {part:<7} {opened[part]}", 10)
    read = run.save_read(run.plate, run.first_doses())
    decided = await ask(
        s, TOOL, {"step": "decide", "read": read, "action_id": run.action_id("decide")}
    )
    run.verdict["decision"] = decided["decision"]
    saw = run.evidence(decided)
    out(f"2 What plate {run.plate} shows ({READS_DIR}/{read}, sha256 in the record)")
    _print_controls(run, saw)
    flagged = decided["move_up"] + decided["move_down"]
    for row in saw["rows"]:
        if row["row"] in flagged:
            _print_row(run, row)
    others = [row["label"] for row in saw["rows"] if row["row"] not in flagged]
    if others:
        counts = [f"{others.count(what)} {_words(what)}" for what in sorted(set(others))]
        which = f"the other {len(others)}" if flagged else f"all {len(others)}"
        out(f"  {which} rows: {', '.join(counts)}")
    return decided, saw


async def _repeat(s: ClientSession, run: Run, decided: Reply) -> None:
    """The controls failed: nothing counts, so the same doses are read again, once."""
    out, plate = run.out, decided["next_plate"]
    out(
        f"3 Decision ({_lines(decided)}): REPEAT THE PLATE. No midpoint is reported, no doses "
        "move, and no liquid is sent."
    )
    read = run.save_read(plate, run.first_doses())
    again = await ask(
        s, TOOL, {"step": "decide", "read": read, "action_id": run.action_id("repeat")}
    )
    run.verdict["repeat"] = again["decision"]
    out(f"4 The repeat is plate {plate}, at the same doses (simulated; {_lines(again)})")
    result = run.evidence(again)
    _print_controls(run, result)
    for what, text in ((USABLE, "midpoints to report"), (NO_RESPONSE, "no response")):
        rows = [row["row"] for row in result["rows"] if row["label"] == what]
        if rows:
            out(f"  {text}: {len(rows)} (rows {_listed(rows)})")
    flagged = again["move_up"] + again["move_down"]
    if flagged:
        out(
            f"  flagged: {_listed(flagged)}. Their second plate would be next, and this demo "
            "stops here."
        )
    elif again["decision"] == "person_decides":
        out("  It failed too, so a person decides. No third plate is automatic.")


def _by_row(work: Mapping[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    """The worklist's moves, in order, split by the row they make."""
    out: Dict[str, List[Dict[str, Any]]] = {row: [] for row in work["dose_wells"]}
    step: List[Dict[str, Any]] = []
    for move in work["moves"]:
        step.append(move)
        if move["tool"] == "plr_drop_tips":  # the end of a step, which stays in 1 row
            out[step[1]["arguments"]["wells"][0]] += step
            step = []
    return out


async def _make_series(s: ClientSession, run: Run, work: Mapping[str, Any]) -> Dict[str, Any]:
    """Send the whole worklist. Returns the doses (M) its recorded moves made."""
    out, series = run.out, run.card["series"]
    out(f"4 Action: {len(work['moves']) + 1} plr-mcp calls over MCP (chatterbox, 1 channel)")
    out(
        "  in a lab, a person first loads new tips, a new plate, the stocks and the diluent; "
        "here there is nothing to load"
    )
    setup = await ask(s, work["deck"]["tool"], dict(work["deck"]["arguments"]))
    out(
        f"  every step: {series['transfer_uL']} uL into {series['diluent_uL']} uL, then "
        f"{series['mix_cycles']} mixes, with a new tip"
    )
    seqs: List[int] = []
    for row, moves in _by_row(work).items():
        for move in moves:
            arguments = {**move["arguments"], "action_id": move["action_id"]}
            seqs += (await ask(s, move["tool"], arguments))["record_seqs"]
        wells = f"{row}1 to {work['dose_wells'][row][0]}"
        out(f"  row {row}  {wells}: {len(moves)} moves acknowledged")
    run.verdict["moves"] = len(work["moves"])
    out(f"  all {len(work['moves'])} moves are in the record (lines {seqs[0]}-{seqs[-1]})")
    log = await ask(s, "plr_run_log", {})
    moves = match(work, ran_after(log["lines"], setup["record_seqs"][0] - 1))
    made = doses_made(work, moves, run.card)
    low, high = min(d[0] for d in made.values()), max(d[-1] for d in made.values())
    out(
        f"  doses, from those moves and the planned starting wells: {molar(low)} to "
        f"{molar(high)}; hash chain {'verifies' if log['chain_ok'] else 'BREAKS'}"
    )
    return made


async def _second_plate(s: ClientSession, run: Run, decided: Reply, saw: Mapping[str, Any]) -> None:
    """Make the new series, read the second plate at those doses, and check it."""
    out, card, plate = run.out, run.card, decided["next_plate"]
    first_top, fold = card["doses"]["first_top_M"], card["doses"]["fold"]
    out(f"3 Decision ({_lines(decided)}): run a second plate, plate {plate}")
    for row, top in saw["next_top_M"].items():
        shift = wells_before_top(first_top, card) - wells_before_top(top, card)
        out(
            f"  row {row}  top dose {molar(first_top)} -> {molar(top)}: its 10 doses start "
            f"{abs(shift)} wells {'earlier' if shift > 0 else 'later'} in the same {fold}-fold "
            "series",
            9,
        )
    made = await _make_series(s, run, saw["worklist"])
    doses = run.first_doses()
    for row, row_doses in made.items():
        doses[ROWS.index(row)] = row_doses
    read = run.save_read(plate, doses)
    arguments = {"step": "check", "read": read, "decision_id": run.action_id("decide")}
    checked = await ask(s, TOOL, {**arguments, "action_id": run.action_id("check")})
    run.verdict.update(outcome=checked["outcome"], midpoints_nM=checked["midpoints_nM"])
    out(f"5 Check ({_lines(checked)}): plate {plate}, read at those doses (simulated)")
    result = run.evidence(checked)
    _print_controls(run, result)
    for evidence_row in result["rows"]:
        _print_row(run, evidence_row)
    out(f"  outcome: {_words(checked['outcome']).upper()}")
    _print_hidden(run, plate, list(made), checked["midpoints_nM"])


def _print_hidden(
    run: Run, plate: int, rows: Sequence[str], midpoints_nm: Mapping[str, float]
) -> None:
    """The simulator's hidden values, and the same second plate at the original doses."""
    numbers = [ROWS.index(row) for row in rows]
    signal = sim_assay.simulate_read(run.assay, plate, run.first_doses())
    same = judge(signal, run.card, rows=numbers)
    hidden = sim_assay.hidden_peptides(run.assay, plate)
    run.out("6 Behind the simulation (the rule never sees this)")
    for r in numbers:
        told, truth = midpoints_nm.get(ROWS[r]), hidden[r]
        if told is None:
            text = f"hidden response {truth.response:.3f} of the reference"
        else:
            off = max(told * 1e-9, truth.midpoint) / min(told * 1e-9, truth.midpoint)
            text = f"hidden midpoint {molar(truth.midpoint)}, {off:.2f}-fold from the report"
        run.out(
            f"  row {ROWS[r]}  {text}. At the original doses, plate {plate} says: "
            f"{_words(same.labels[r])}",
            9,
        )


async def _after_stop(run: Run) -> None:
    """A fresh server reads the record. If the run is on hold, ask for the check
    anyway, to show that nothing is judged."""
    out, verdict = run.out, run.verdict
    out(f"  STOPPED: {verdict['stopped']}")
    async with plr_server(run.case_dir, run.case_dir.name) as s:
        log = (await call(s, "plr_run_log", {}))[1]
        if log["hold"]:
            held = ", ".join(log["held_by"]) or "its hash chain does not verify"
            out(f"  a new server reads the record: ON HOLD ({held})")
            arguments = {"step": "check", "read": "never-read.json"}
            arguments.update(decision_id=run.action_id("decide"), action_id=run.action_id("check"))
            ack, _ = await call(s, TOOL, arguments)
            verdict["check_refused"] = ack == "no"
            out(
                f"  check, asked for anyway: {'REFUSED' if ack == 'no' else 'NOT REFUSED'}. No "
                "second plate was read, and no second-plate midpoint is reported. A person must "
                "look at the plate."
            )
            log = (await call(s, "plr_run_log", {}))[1]
        else:
            out(
                "  The run is not on hold. No second plate was read, and no second-plate "
                "midpoint is reported."
            )
    verdict.update(lines=log["count"], chain_ok=log["chain_ok"], hold=log["hold"])


def _had_moves(verdict: Mapping[str, Any]) -> bool:
    return verdict.get("decision") == "second_plate"


async def run_plate(
    base: Path,
    assay: str,
    plate: int,
    out: Printer,
    fault: Optional[str] = None,
    show_rule: bool = True,
) -> Dict[str, Any]:
    """Take 1 plate through the call in its own run folder; return how it went."""
    case_dir = base / f"{assay}-plate-{plate:03d}"
    case_dir.mkdir()
    run = Run(case_dir, assay, plate, out, load_card()[0])
    run.verdict.update(assay=assay, plate=plate, stopped=None)
    out(f"=== {NAMES[assay]} plate {plate} (simulated) ===")
    async with plr_server(case_dir, case_dir.name, fault) as s:
        try:
            decided, saw = await _open_and_decide(s, run, show_rule)
            if decided["decision"] == "second_plate":
                await _second_plate(s, run, decided, saw)
            elif decided["decision"] == "repeat_plate":
                await _repeat(s, run, decided)
            else:
                out(
                    f"3 Decision ({_lines(decided)}): {_words(decided['decision'])}. "
                    "No liquid is sent."
                )
            log = await ask(s, "plr_run_log", {"last": 1})
            run.verdict.update(lines=log["count"], chain_ok=log["chain_ok"], hold=log["hold"])
        except Stopped as exc:  # caught before the session closes, which would wrap it
            run.verdict["stopped"] = str(exc)
    if run.verdict["stopped"]:
        await _after_stop(run)
    elif fault and not _had_moves(run.verdict):
        out("  This plate sends no moves, so there was no reply to lose.")
    out(
        f"  evidence in {case_dir.name}/: {RECORD_FILE} ({run.verdict['lines']} lines), "
        f"{READS_DIR}/, calls/"
    )
    return run.verdict


def print_comparison(out: Printer) -> None:
    """What 5 choices would have reported for every flagged row."""
    scores = compare.summary(compare.flagged_rows(compare.run_screen(load_card()[0])))
    moved = scores["ip1", "moved"]
    rows, plates = moved["flagged_rows"], moved["second_plates"]
    out(f"=== Was the second plate worth it? {rows} flagged IP-1 rows on {plates} plates ===")
    out("Simulated. Right = within 2-fold of the hidden midpoint. Wrong = further off than that.")
    out(f"  {'choice':<46}{'plates':>6}{'midpoints':>11}{'right':>7}{'wrong':>7}")
    for choice, text in (
        ("moved", "second plate, doses moved 64-fold (the rule)"),
        ("same", "second plate, same doses, judged by the rule"),
        ("same_inside", "second plate, same doses, fits inside them"),
        ("first_fit_inside", "no second plate, first fits inside the doses"),
        ("first_fit", "no second plate, every first fit"),
    ):
        got = scores["ip1", choice]
        out(
            f"  {text:<46}{got['second_plates']:>6}{got['midpoints_reported']:>11}"
            f"{got['within_2_fold']:>7}{got['over_2_fold_off']:>7}"
        )
    silent, silent_right = (
        moved[k] for k in ("called_no_response", "called_no_response_and_not_responding")
    )
    out(
        f"  With the doses moved, the other {rows - moved['midpoints_reported']} rows: {silent} "
        f"no response ({silent_right} of them right) and {moved['failed_controls']} on second "
        "plates whose controls failed."
    )
    parts = []
    for choice, text in (
        ("moved", "moved"),
        ("same", "same doses, judged by the rule"),
        ("same_inside", "same doses, fits inside them"),
        ("first_fit_inside", "first fits inside the doses"),
        ("first_fit", "every first fit"),
    ):
        got = scores["all", choice]
        parts.append(f"{text} {got['within_2_fold']} and {got['over_2_fold_off']}")
    total = scores["all", "moved"]["flagged_rows"]
    out(f"  All 3 assays ({total} rows), right and wrong: {'; '.join(parts)}.")
    out(
        "  This is 1 simulated screen. docs/expert-calls.md gives its limits, and the totals of "
        "500 other random draws."
    )


def as_designed(verdict: Mapping[str, Any], fault: Optional[str]) -> bool:
    """A lost reply must end on hold with the check refused. Any other run, such
    as one with no moves and so no reply to lose, must finish with its hash chain
    intact and nothing on hold."""
    if fault and _had_moves(verdict):
        return bool(verdict["hold"] and verdict.get("check_refused"))
    return not verdict["stopped"] and verdict["chain_ok"] is True and verdict["hold"] is False


async def run_demo(
    plates: Sequence[Tuple[str, int]], base: Path, out: Printer, fault: Optional[str] = None
) -> Tuple[int, List[Dict[str, Any]]]:
    """Run the plates in order. Returns (exit code, verdicts)."""
    out("plr-mcp second plate: simulation only. The liquid handler is PyLabRobot's chatterbox,")
    out("the assay and its reader are a model, and plain code runs the steps (no AI model).")
    out(f"run folder: {relative(base)}")
    out()
    verdicts: List[Dict[str, Any]] = []
    for assay, plate in plates:
        verdicts.append(await run_plate(base, assay, plate, out, fault, show_rule=not verdicts))
        out()
    return (0 if all(as_designed(v, fault) for v in verdicts) else 1), verdicts


def main(argv: Optional[List[str]] = None) -> None:
    last = sim_assay.POSITIONS
    parser = argparse.ArgumentParser(
        prog="plr-mcp-second-plate",
        description="Run the second-plate call on simulated plates, over MCP.",
    )
    parser.add_argument("--assay", choices=list(sim_assay.ASSAYS), help="with --plate (ip1)")
    parser.add_argument(
        "--plate",
        type=int,
        metavar=f"1-{last}",
        help="run only this plate (default: ip1 plates 1 and 21, then the comparison)",
    )
    parser.add_argument(
        "--lose-reply",
        action="store_true",
        help="lose the reply to the first move (simulated), so the run must go on hold",
    )
    args = parser.parse_args(argv)
    if args.assay and args.plate is None:
        parser.error("--assay needs --plate")
    if args.plate is not None and not 1 <= args.plate <= last:
        parser.error(f"--plate must be from 1 to {last}")
    plates: Sequence[Tuple[str, int]] = DEFAULT_PLATES[:1] if args.lose_reply else DEFAULT_PLATES
    if args.plate is not None:
        plates = [(args.assay or "ip1", args.plate)]
    out = Printer(sys.stdout)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = fresh_run_dir(default_runs_root(), stamp, prefix="second-plate")
    code, _ = asyncio.run(run_demo(plates, base, out, FAULT if args.lose_reply else None))
    if plates == DEFAULT_PLATES:
        print_comparison(out)
        out()
    out(f"Behaved as designed: {'yes' if code == 0 else 'NO'}")
    raise SystemExit(code)


if __name__ == "__main__":
    main()
