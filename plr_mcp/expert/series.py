"""The dose series for a second plate: the plr-mcp calls that make it, and what they made.

worklist() turns a decision ("row J now starts at 6.4 uM") into calls that
plr-mcp already has: pick up a tip, aspirate, dispense, mix, drop the tip. Each
peptide uses its own row of a 384-well dilution plate. Column 1 holds its
stock, every next well is 1 fold weaker, and the 10 doses are 10 wells in a
row. So moving the range 64-fold up (4 x 4 x 4) means starting 3 wells earlier
in the same series. Rows of a 384-well plate sit closer together than the
channels of an 8-channel head, so every move uses 1 channel.

made() works the other way. It replays moves on the wells as the worklist says
they were filled, and returns what each well now holds. It refuses, with the
reason, when it cannot know: liquid taken from a well that was not mixed, a tip
that was used before or went anywhere but from 1 well to 1 other, more liquid
than a well or tip can hold, or a well nobody described. It trusts 2 things that
no record line shows: how the wells were filled, and that every call moved the
volume it asked for. It ends at this dilution plate: no record line shows how
the assay plate was made from it.

ran_after() lists what the run record says ran, and match() checks that it is
exactly the worklist. The demo's simulated reader and the check step both take
their doses from the moves that pass match().

Every concentration here (final_M) is the final one in the assay well. The step
from this plate into the assay plate dilutes every well by the same amount, so
it is left out. A real well must be loaded that many times stronger.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ..runlog import LIQUID_TOOLS, check_id
from .curves import N_COLS

Move = Dict[str, Any]  # {"tool", "arguments", "action_id"}, as the run record stores them
SETUP_TOOL = "plr_setup_deck"
PCR_TOOL = "plr_run_pcr_enrichment_round1"  # its script sets up a deck and moves liquid
_COUNTED = LIQUID_TOOLS | {SETUP_TOOL, PCR_TOOL}
MAX_MOVES = 999  # move numbers have 3 digits
_WELL = re.compile(r"[A-P](?:[1-9]|1\d|2[0-4])")
_TIP = re.compile(r"[A-H](?:[1-9]|1[0-2])")
_TIP_ROWS = "ABCDEFGH"

# 2 notes for people, written into every worklist.
LOAD = (
    "Before the deck setup, a person or a dispenser loads a full rack of unused tips and a "
    "new, empty plate, then fills the wells under start. final_M is the final dose in the "
    "assay well: if the step into the assay plate dilutes N-fold, load N times final_M. Wells "
    "with final_M 0 hold diluent without peptide, matched to the vehicle. Nothing in the run "
    "record shows what was loaded. In simulation there is nothing to load."
)
TO_ASSAY_PLATE = (
    "dose_wells lists each row's wells, lowest dose first. The first one goes to columns 3 and "
    "13 of the same row on the assay plate, and so on up to the last one, which goes to columns "
    "12 and 22. This reverses the column order. Use this new plate, not the one that held the "
    "first doses: the check cannot tell which plate was used, or that every well was 1 off. Put "
    "vehicle in columns 1-2 and reference in columns 23-24 of all 16 rows, even if only 1 row "
    "moved. Only the moved rows are judged, so the other rows' sample wells do not affect the "
    "result."
)


class SeriesError(RuntimeError):
    """The series cannot be made as asked, or what its moves made is not known."""


class SeriesTooLarge(SeriesError):
    """The rows need more tips than 1 rack holds, so 1 worklist cannot make them."""


class SeriesUnfinished(SeriesError):
    """So far the record matches the worklist, but not all of its moves have run.

    `session` is the server session that set up the deck, once a move has run.
    Only that session can send the rest: each server has its own deck and tips.
    """

    def __init__(self, message: str, session: Optional[str] = None) -> None:
        super().__init__(message)
        self.session = session


def wells_before_top(top: float, card: Mapping[str, Any]) -> int:
    """How many wells of the stock's series come before this row's highest dose."""
    stock, fold = card["series"]["stock_M"], card["doses"]["fold"]
    steps = round(math.log(stock / top, fold))
    if steps < 0 or not math.isclose(stock / fold**steps, top, rel_tol=1e-9):
        raise SeriesError(
            f"a top dose of {top:g} M is not a {fold}-fold step of the {stock:g} M stock"
        )
    return steps


def dose_wells(row: str, top: float, card: Mapping[str, Any]) -> List[str]:
    """The dilution-plate wells that hold this row's doses, lowest dose first."""
    before, points = wells_before_top(top, card), card["doses"]["points"]
    if before + points > N_COLS:
        raise SeriesError(f"row {row} needs {before + points} wells, and a row has {N_COLS}")
    return [f"{row}{before + points - d}" for d in range(points)]


def worklist(tops: Mapping[str, float], card: Mapping[str, Any], prefix: str) -> Dict[str, Any]:
    """The calls that make a new dose series for each row in `tops` (row -> top dose, M).

    `start` is what the wells hold before the first call. A person or a
    dispenser loads it, not these calls (`load` says how). Its final_M is the
    final dose in the assay well, so a real well must be loaded stronger. The
    result is replayed with made() before it is returned, so a series that
    would not give these doses is never handed out.
    """
    s = card["series"]
    full = s["transfer_uL"] + s["diluent_uL"]
    start: Dict[str, Dict[str, float]] = {}
    calls: List[Tuple[str, Dict[str, Any]]] = []
    doses: Dict[str, List[str]] = {}
    tips_used = 0
    for row in sorted(tops):
        doses[row] = dose_wells(row, tops[row], card)
        last = int(doses[row][0][1:])
        start[f"{row}1"] = {"uL": full, "final_M": s["stock_M"]}
        for col in range(2, last + 1):
            start[f"{row}{col}"] = {"uL": s["diluent_uL"], "final_M": 0.0}
            if tips_used == s["tips_in_rack"]:
                raise SeriesTooLarge(
                    f"{len(tops)} rows need more than the {s['tips_in_rack']} tips in 1 rack"
                )
            tip = f"{_TIP_ROWS[tips_used % 8]}{tips_used // 8 + 1}"
            tips_used += 1
            source, dest = f"{row}{col - 1}", f"{row}{col}"
            calls.append(("plr_pick_up_tips", {"wells": tip}))
            calls.append(("plr_aspirate", {"wells": source, "volume": s["transfer_uL"]}))
            calls.append(("plr_dispense", {"wells": dest, "volume": s["transfer_uL"]}))
            for _ in range(s["mix_cycles"]):
                calls.append(("plr_aspirate", {"wells": dest, "volume": s["mix_uL"]}))
                calls.append(("plr_dispense", {"wells": dest, "volume": s["mix_uL"]}))
            calls.append(("plr_drop_tips", {"wells": tip}))
    if len(calls) > MAX_MOVES:
        raise SeriesError(f"{len(calls)} moves are more than the {MAX_MOVES} 1 series may have")
    try:
        check_id(f"{prefix}.{MAX_MOVES}")
    except ValueError:
        raise SeriesError(
            f"the action_id {prefix!r} is too long: each move adds 4 characters to it, and an "
            "action_id has at most 64"
        )
    deck = {"tip_rack": s["tip_rack"], "plate": s["plate"]}
    out: Dict[str, Any] = {
        "load": LOAD,
        "to_assay_plate": TO_ASSAY_PLATE,
        "deck": {
            "tool": SETUP_TOOL,
            "arguments": {**deck, "tip_rail": 1, "plate_rail": 10, "home": False},
        },
        "start": start,
        "moves": [
            {"tool": tool, "arguments": args, "action_id": f"{prefix}.{n:03d}"}
            for n, (tool, args) in enumerate(calls, start=1)
        ],
        "dose_wells": doses,
    }
    for row, made_doses in doses_made(out, out["moves"], card).items():
        top, fold = tops[row], card["doses"]["fold"]
        planned = [top / fold ** (len(made_doses) - 1 - d) for d in range(len(made_doses))]
        if not all(math.isclose(a, b, rel_tol=1e-9) for a, b in zip(made_doses, planned)):
            raise SeriesError(f"the series for row {row} does not make its planned doses")
    return out


@dataclass
class _Well:
    volume: float
    conc: float
    mixed: bool = True
    cycles: int = 0  # mix cycles since liquid was last added


@dataclass
class _Held:
    """Liquid in the tip."""

    well: str
    volume: float
    conc: float
    from_mixed: bool


def made(
    start: Mapping[str, Mapping[str, float]],
    moves: Iterable[Mapping[str, Any]],
    series: Mapping[str, Any],
) -> Dict[str, float]:
    """Replay moves on the starting wells; return the concentration (final_M) in each
    well that is mixed and not empty. Raises SeriesError when a move leaves something
    unknown."""
    wells = {name: _Well(w["uL"], w["final_M"]) for name, w in start.items()}
    used: Set[str] = set()
    tip: Optional[str] = None
    visited: List[str] = []  # the wells this tip has been in, in order
    held: Optional[_Held] = None
    n, what = 0, "the start"

    def stop(why: str) -> SeriesError:
        return SeriesError(f"{what}: {why}")

    for n, move in enumerate(moves, start=1):
        tool, args = move["tool"], move["arguments"]
        name = str(args.get("wells"))
        what = f"move {n} ({tool} {name})"
        if tool == "plr_pick_up_tips":
            if tip is not None:
                raise stop(f"tip {tip} is still on the channel")
            if not _TIP.fullmatch(name):  # A1:A1 and A1:H1 would name tip A1 again
                raise stop("a step uses 1 tip, named by its place in the rack, such as A1")
            if name in used:
                raise stop(f"tip {name} was used before, so it would carry peptide over")
            tip, visited = name, []
            used.add(name)
            continue
        if tip is None:
            raise stop("there is no tip on the channel")
        if tool == "plr_drop_tips":
            if name != tip:
                raise stop(f"the tip on the channel is {tip}")
            if held is not None:
                raise stop("there is still liquid in the tip")
            tip = None
            continue
        if tool not in ("plr_aspirate", "plr_dispense"):
            raise stop("this replay does not know what that tool does")
        well = wells.get(name) if _WELL.fullmatch(name) else None
        if well is None:
            raise stop(f"nothing says what {name} held before the run")
        entered = name not in visited[-1:]
        if entered:
            if len(visited) == 2 or name in visited:
                raise stop(
                    f"tip {tip} has been in {' and '.join(visited)}, so it would carry "
                    f"peptide into {name}"
                )
            visited.append(name)
        volume = args["volume"]
        if tool == "plr_aspirate":
            if held is not None:
                raise stop("there is already liquid in the tip")
            if entered and len(visited) == 2:  # only a dispense may take a tip to its 2nd well
                raise stop(f"tip {tip} was in {visited[0]}, so it would carry peptide into {name}")
            if volume > series["tip_max_uL"]:
                raise stop(f"{volume:g} uL is more than the tip holds")
            if volume > well.volume:
                raise stop(f"{name} holds only {well.volume:g} uL")
            held = _Held(name, volume, well.conc, well.mixed)
            well.volume -= volume
            continue
        if held is None or held.volume != volume:
            raise stop(f"the tip does not hold {volume:g} uL")
        if well.volume + volume > series["well_max_uL"]:
            raise stop(f"{well.volume + volume:g} uL is more than {name} holds")
        if held.well == name:  # 1 mix cycle: out of the well and back into it
            well.volume += volume
            if volume >= well.volume / 2:
                well.cycles += 1
            well.mixed = well.mixed or well.cycles >= series["mix_cycles"]
        else:
            if not held.from_mixed:
                raise stop(f"{held.well} was not mixed, so what was taken from it is not known")
            total = well.volume + volume
            well.conc = (well.conc * well.volume + held.conc * volume) / total
            well.volume, well.mixed, well.cycles = total, False, 0
        held = None
    what = f"after move {n}"
    if tip is not None:
        raise stop(f"tip {tip} is still on the channel")
    return {name: w.conc for name, w in wells.items() if w.mixed and w.volume > 0}


def doses_made(
    work: Mapping[str, Any], moves: Iterable[Mapping[str, Any]], card: Mapping[str, Any]
) -> Dict[str, List[float]]:
    """The doses (M, lowest first) that `moves` made for each row of a worklist."""
    conc = made(work["start"], moves, card["series"])
    out: Dict[str, List[float]] = {}
    for row, names in work["dose_wells"].items():
        unknown = [name for name in names if name not in conc]
        if unknown:
            raise SeriesError(f"{unknown[0]} was not mixed or is empty, so its dose is not known")
        out[row] = [conc[name] for name in names]
    return out


def ran_after(lines: Sequence[Mapping[str, Any]], seq: int) -> List[Move]:
    """Every deck setup and liquid-handling call after record line `seq` that ran,
    or that may have run, in order. `seq` 0 means the whole record.

    A call sits at its outcome line, or at its intent line when it has no
    outcome. Its `status` is completed, failed or started (no outcome). 2 kinds
    of call are left out: a failed one that never reached the instrument
    (executed "no"), and a PCR-tool call with mode "deck" on the chatterbox
    backend, which only sets up that tool's own separate simulated deck. (Both
    rely on the operator's script doing nothing when it is imported.)
    """
    started: Dict[str, Mapping[str, Any]] = {}
    found: List[Mapping[str, Any]] = []
    for ln in lines:
        if ln["seq"] <= seq or ln["tool"] not in _COUNTED:
            continue
        if ln["tool"] == PCR_TOOL and ln.get("simulated") is True:
            # Older records set `simulated` from the server's own deck, so check the
            # call's backend too.
            args = ln["arguments"]
            if (args.get("mode"), args.get("backend")) == ("deck", "chatterbox"):
                continue
        if ln["phase"] == "intent":
            started[ln["action_id"]] = ln
            continue
        started.pop(ln["action_id"], None)
        if ln["executed"] != "no":
            found.append(ln)
    keep = ("tool", "arguments", "action_id", "seq", "session", "status", "simulated")
    calls = sorted([*found, *started.values()], key=lambda ln: ln["seq"])
    return [{k: ln.get(k) for k in keep} for ln in calls]


def _where(call: Mapping[str, Any]) -> str:
    return f"record line {call['seq']} ({call['tool']}, action_id {call['action_id']})"


def _completed(call: Mapping[str, Any]) -> None:
    """Refuse a call that may have run but is not recorded as completed."""
    if call["status"] == "started":
        raise SeriesError(f"{_where(call)} has no outcome line, so it may have run")
    if call["status"] != "completed":
        raise SeriesError(f"{_where(call)} failed after it may have run")


def match(work: Mapping[str, Any], ran: Sequence[Move]) -> List[Move]:
    """Check that exactly this worklist ran, in order, and return its moves.

    The deck setup that counts is the last one before the first move. Nothing
    has moved by then, so an earlier one (a typo, or a server that restarted)
    changes nothing. It must have completed, with the worklist's arguments. Then
    come the moves, each with its own action_id and arguments, in the same
    server session, because every server has its own deck and tips. Anything
    extra, changed or out of order, any call with no known outcome, and any
    call that is not marked simulated is an error. Moves still to come raise
    SeriesUnfinished.
    """
    planned = work["moves"]
    for call in ran:
        if call["simulated"] is not True:
            raise SeriesError(f"{_where(call)} is not marked simulated")
    first = next((n for n, call in enumerate(ran) if call["tool"] != SETUP_TOOL), len(ran))
    moves = list(ran[first:])
    if not moves:
        raise SeriesUnfinished(f"none of the worklist's {len(planned)} moves has run")
    if first == 0:
        raise SeriesError(f"{_where(moves[0])} ran before the worklist's deck setup")
    deck = ran[first - 1]
    _completed(deck)
    wanted = work["deck"]["arguments"]
    if any(deck["arguments"].get(k) != v for k, v in wanted.items()):
        raise SeriesError(f"{_where(deck)} is not the worklist's deck setup")
    for n, move in enumerate(moves):
        _completed(move)
        if n >= len(planned):
            raise SeriesError(f"{_where(move)} ran after the worklist ended")
        if any(move[k] != planned[n][k] for k in ("tool", "arguments", "action_id")):
            raise SeriesError(f"{_where(move)} is not move {n + 1} of the worklist")
        if move["session"] != deck["session"]:
            raise SeriesError(f"{_where(move)} ran in another server session, on its own deck")
    if len(moves) < len(planned):
        raise SeriesUnfinished(
            f"only {len(moves)} of the worklist's {len(planned)} moves have run", deck["session"]
        )
    return moves
