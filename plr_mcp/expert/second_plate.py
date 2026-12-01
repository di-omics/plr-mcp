"""The second-plate call: the 3 steps behind the plr_expert_call tool.

  open    put the call's 4 parts in the run record, before any plate is
          judged, with the sha256 of the card and of the code that applies it.
          The whole card, with its limits, is copied into calls/. If the card
          or that code changes after this, decide and check refuse.
  decide  judge a plate made at the first dose range. If the rule flags a row,
          write the worklist for its new dose series. If the controls fail,
          ask for 1 repeat at the same doses, which decide then judges.
  check   judge the second plate, and refuse unless exactly the worklist ran.
          The doses come from replaying the recorded moves on the wells as the
          worklist says they were filled.

These steps move nothing. The server runs each one under the run record, so
the rule, the decision, every move and the check sit in 1 hash chain, in the
order they happened. Plate reads are files in <run dir>/reads/, as a reader's
export would be. decide and check each write a file with the full evidence in
<run dir>/calls/, and the record holds the sha256 of the read and of that file.
The midpoints to report are also in each step's result, so the record holds
them too.

A step that cannot be done raises CallRefused, with the reason. The server
records the refusal, and nothing else happens.

Simulation only: the card's limits are examples, so a read that is not marked
simulated is refused.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..runlog import RunLog
from .curves import (
    NEEDS_LOWER,
    N_WELLS,
    NO_RESPONSE,
    REVIEW,
    ROWS,
    NEEDS_HIGHER,
    USABLE,
    PlateResult,
    judge,
    next_top,
    series_doses,
)
from .series import (
    SETUP_TOOL,
    SeriesError,
    SeriesTooLarge,
    SeriesUnfinished,
    doses_made,
    match,
    ran_after,
    worklist,
)

TOOL = "plr_expert_call"
CALL = "second_plate"
CARD = Path(__file__).with_name("second_plate.json")
READS_DIR, CALLS_DIR = "reads", "calls"
READ_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,90}\.json$"
MAX_READ_BYTES = 1_000_000
SIGNAL_MIN, SIGNAL_MAX = 1e-6, 1e12  # wider than any reader, and safe to square


class CallRefused(RuntimeError):
    """This step cannot be done, so nothing was decided and nothing moved."""


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


# The card holds the limits. These files hold the rest of the rule: the fit, the order
# of the checks and the replay. They are read once, when this server loads them.
_RULE_CODE = ("curves.py", "series.py", "second_plate.py")
CODE_SHA256 = _sha256(b"".join(CARD.with_name(name).read_bytes() for name in _RULE_CODE))


def _card_bytes() -> bytes:
    try:
        return CARD.read_bytes()
    except OSError as exc:
        raise CallRefused(f"the card cannot be read ({exc})")


def load_card() -> Tuple[Dict[str, Any], str]:
    """The card and the sha256 of its file."""
    raw = _card_bytes()
    return json.loads(raw), _sha256(raw)


def _write(run_dir: str, name: str, raw: bytes) -> Dict[str, str]:
    """Write 1 evidence file; return the fields that tie it to the record.

    A file that says something else is never overwritten. The same file may
    already be there, if the server stopped before it wrote the outcome line.
    """
    path = Path(run_dir) / CALLS_DIR / name
    path.parent.mkdir(exist_ok=True)
    try:
        f = open(path, "xb")
    except FileExistsError:
        if path.is_symlink() or not path.is_file() or path.read_bytes() != raw:
            raise CallRefused(
                f"{CALLS_DIR}/{name} already exists with something else in it, and evidence is "
                "never overwritten. Use another action_id (or, for open, a new run directory)"
            )
    else:
        try:
            with f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
        except BaseException:
            path.unlink(missing_ok=True)  # never leave part of a file behind
            raise
    return {"file": f"{CALLS_DIR}/{name}", "file_sha256": _sha256(raw)}


def _json(value: Dict[str, Any]) -> bytes:
    return (json.dumps(value, indent=1, ensure_ascii=True, allow_nan=False) + "\n").encode()


def _done(lines: Sequence[Mapping[str, Any]], step: str) -> List[Mapping[str, Any]]:
    """The record's completed outcome lines for 1 step of this call."""
    return [
        ln
        for ln in lines
        if ln.get("tool") == TOOL
        and ln.get("phase") == "outcome"
        and ln.get("status") == "completed"
        and ln["arguments"].get("call") == CALL
        and ln["arguments"].get("step") == step
    ]


def _opened_card(lines: Sequence[Mapping[str, Any]]) -> Tuple[Dict[str, Any], str]:
    """The card, if it and the code that applies it are still what this run opened with."""
    opened = _done(lines, "open")
    if not opened:
        raise CallRefused("the rule is not in this run record yet; use step 'open' first")
    raw, before = _card_bytes(), opened[0]["result"]
    for what, was, now in (
        ("card", before.get("card_sha256"), _sha256(raw)),
        ("code that applies the card", before.get("code_sha256"), CODE_SHA256),
    ):
        if was != now:
            raise CallRefused(
                f"the {what} changed after this run opened it (record line "
                f"{opened[0]['seq']}). A rule is fixed before its run, so start a new run "
                "directory"
            )
    return json.loads(raw), _sha256(raw)


def _not_a_number(value: str) -> None:
    raise ValueError(f"{value} is not a signal")


def _no_repeats(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    if len(dict(pairs)) != len(pairs):
        raise ValueError("a field is there twice")
    return dict(pairs)


def _signals(values: Any) -> Optional[List[float]]:
    """The 384 signals as floats, or None if any of them cannot be one."""
    if not isinstance(values, list) or len(values) != N_WELLS:
        return None
    out = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if not SIGNAL_MIN <= value <= SIGNAL_MAX:  # also catches infinity
            return None
        out.append(float(value))
    return out


def load_read(run_dir: str, name: Optional[str]) -> Tuple[Dict[str, Any], str]:
    """A plate read from <run dir>/reads/, and the sha256 of its file."""
    if not name or not re.fullmatch(READ_PATTERN, name):
        raise CallRefused("'read' must be the name of a .json file in the run's reads/ folder")
    path = Path(run_dir) / READS_DIR / name
    if path.is_symlink() or not path.is_file():
        raise CallRefused(f"there is no read called {name} in {READS_DIR}/")
    with open(path, "rb") as f:
        raw = f.read(MAX_READ_BYTES + 1)
    if len(raw) > MAX_READ_BYTES:
        raise CallRefused(f"{name} is too large to be 1 plate read")
    try:
        data = json.loads(raw, parse_constant=_not_a_number, object_pairs_hook=_no_repeats)
    except (ValueError, RecursionError) as exc:
        raise CallRefused(f"{name} is not a JSON plate read ({str(exc)[:120]})")
    if not isinstance(data, dict) or data.get("simulated") is not True:
        raise CallRefused(
            f"{name} is not marked simulated. This card's limits are examples for a simulated "
            "screen, so it does not judge real plates"
        )
    assay, plate, signal = data.get("assay"), data.get("plate"), _signals(data.get("signal"))
    if not isinstance(assay, str) or not re.fullmatch(r"[a-z0-9_-]{1,20}", assay):
        raise CallRefused(f"{name} does not name its assay")
    if not isinstance(plate, int) or isinstance(plate, bool) or plate < 1:
        raise CallRefused(f"{name} does not give its plate number")
    if signal is None:
        raise CallRefused(
            f"{name} must have {N_WELLS} signals (A1, A2, ... P24), each from {SIGNAL_MIN:g} to "
            f"{SIGNAL_MAX:g}"
        )
    return {"assay": assay, "plate": plate, "signal": signal}, _sha256(raw)


def _judge(
    data: Mapping[str, Any],
    card: Dict[str, Any],
    tops: Optional[Sequence[float]] = None,
    rows: Optional[Sequence[int]] = None,
) -> PlateResult:
    """Judge a read, unless its signal goes the wrong way.

    A plate turned 180 degrees swaps its vehicle and reference wells and
    reverses every row, so its controls still pass and its curves look real.
    Only the way the signal goes gives it away. A plate whose controls fail is
    not judged anyway, and may have no real direction.
    """
    assay = data["assay"]
    if assay not in card["assay_signal"]:
        raise CallRefused(f"the card does not say which way the {assay} signal goes")
    result = judge(data["signal"], card, tops, rows)
    seen, wanted = result.controls.signal, card["assay_signal"][assay]
    if result.passed and seen != wanted:
        raise CallRefused(
            f"from vehicle to reference, the {assay} signal {seen} on plate {data['plate']}, but "
            f"it {wanted} in this assay. The plate may be turned around, or its controls "
            "swapped. Nothing was judged: check the plate and read it again"
        )
    return result


def _evidence(result: PlateResult, tops: Sequence[float], card: Mapping[str, Any]) -> Dict:
    """What the judgement saw: the controls and, when they pass, every curve."""
    c = result.controls
    rows = []
    for r, curve in result.curves.items():
        rows.append(
            {
                "row": ROWS[r],
                "label": result.labels[r],
                "doses_M": series_doses(tops[r], card["doses"]),
                "response": list(curve.response),
                "fit": {
                    "midpoint_M": curve.midpoint,
                    "plateau": curve.plateau,
                    "slope": curve.slope,
                    "rms": curve.rms,
                },
                "duplicate_gap": curve.duplicate_gap,
                "bracketed": curve.bracketed,
                "too_tall": curve.too_tall,
                # The fit always returns a number. Only a usable curve reports it.
                "reported_midpoint_M": curve.midpoint if result.labels[r] == USABLE else None,
            }
        )
    return {
        "controls": {
            "pass": result.passed,
            "z_prime": c.z_prime if math.isfinite(c.z_prime) else None,
            "vehicle_cv_percent": c.vehicle_cv,
            "reference_cv_percent": c.reference_cv,
        },
        "rows": rows,
    }


def _summary(result: PlateResult) -> Dict[str, Any]:
    z = result.controls.z_prime
    return {
        "controls_pass": result.passed,
        "z_prime": round(z, 3) if math.isfinite(z) else None,
        "midpoints_nM": {
            ROWS[r]: float(f"{curve.midpoint * 1e9:.4g}")
            for r, curve in result.curves.items()
            if result.labels[r] == USABLE
        },
        "no_response": [ROWS[r] for r, what in result.labels.items() if what == NO_RESPONSE],
        "person_looks": [ROWS[r] for r, what in result.labels.items() if what == REVIEW],
    }


def open_call(log: RunLog) -> Dict[str, Any]:
    """Put the 4 parts in the record, with the sha256 of the card and of the code that
    applies it. Opening the same call again changes nothing."""
    lines = log.check().lines
    earlier = _done(lines, "open")
    out = {"ok": True, "call": CALL, "step": "open", "simulated": True}
    if earlier:
        _, sha = _opened_card(lines)
        notes = [f"already open since record line {earlier[0]['seq']}"]
        return {**out, "card_sha256": sha, "code_sha256": CODE_SHA256, "notes": notes}
    raw = _card_bytes()
    card = json.loads(raw)
    return {
        **out,
        **{k: card[k] for k in ("saw", "rule", "action", "check")},
        "card_sha256": _sha256(raw),
        "code_sha256": CODE_SHA256,
        **_write(log.run_dir, CARD.name, raw),
    }


def _worklist(
    lines: Sequence[Mapping[str, Any]],
    tops: Mapping[str, float],
    card: Mapping[str, Any],
    action_id: str,
) -> Dict[str, Any]:
    """The worklist for the rows whose doses move, if this run directory can still make it."""
    try:
        work = worklist(tops, card, action_id)
    except SeriesTooLarge:
        raise
    except SeriesError as exc:
        raise CallRefused(f"the new series cannot be made: {exc}")
    earlier = [c for c in ran_after(lines, 0) if c["tool"] != SETUP_TOOL]
    if earlier:
        raise CallRefused(
            "a new series needs unused tips and an empty plate, and this run directory already "
            f"has liquid-handling calls (from record line {earlier[0]['seq']} on). Start a new "
            "run directory, with a new rack of tips and a new plate. For a repeat, decide its "
            "failed first plate there first, then the repeat"
        )
    recorded = {ln["action_id"] for ln in lines}
    for move in work["moves"]:
        if move["action_id"] in recorded:
            raise CallRefused(
                f"the record already has action_id {move['action_id']!r}, which this worklist "
                "needs. Decide again under another action_id"
            )
    return work


def decide(log: RunLog, read: Optional[str], action_id: str) -> Dict[str, Any]:
    """Judge a plate made at the first dose range and say what the lab does next."""
    lines = log.check().lines
    card, card_sha = _opened_card(lines)
    data, read_sha = load_read(log.run_dir, read)
    assay, plate, offset = data["assay"], data["plate"], card["retest_plate_offset"]
    decided = _done(lines, "decide")
    is_repeat = any(
        ln["result"]["decision"] == "repeat_plate"
        and (ln["result"]["assay"], ln["result"]["next_plate"]) == (assay, plate)
        for ln in decided
    )
    if plate > offset and not is_repeat:
        raise CallRefused(
            f"plate {plate} is not a first-pass plate (1 to {offset}) or a repeat this run "
            "asked for. A second plate goes to step 'check', and then a person decides. If "
            "another run directory asked for this repeat, decide its failed first plate here "
            "first, then the repeat"
        )
    checked = {ln["arguments"].get("decision_id") for ln in _done(lines, "check")}
    for ln in decided:
        if (ln["result"]["assay"], ln["result"]["plate"]) == (assay, plate):
            raise CallRefused(
                f"{assay} plate {plate} was already decided by action_id {ln['action_id']!r}"
            )
        if ln["result"]["decision"] == "second_plate" and ln["action_id"] not in checked:
            raise CallRefused(
                f"the second plate of decision {ln['action_id']!r} has not been checked yet; "
                "finish 1 call before starting the next or, if that plate will not be run, "
                "judge this one in a new run directory"
            )
    tops = [card["doses"]["first_top_M"]] * len(ROWS)
    result = _judge(data, card)
    flagged = result.flagged()
    next_tops = {ROWS[r]: next_top(tops[r], result.labels[r], card["doses"]) for r in flagged}
    work: Optional[Dict[str, Any]] = None
    notes: List[str] = []
    if flagged:
        try:
            work = _worklist(lines, next_tops, card, action_id)
            decision = "second_plate"
        except SeriesTooLarge as exc:
            decision = "person_decides"
            notes.append(f"no worklist: {exc}. A person decides about the flagged rows")
    elif result.passed:
        decision = "no_second_plate"
    else:
        decision = "person_decides" if is_repeat else "repeat_plate"
    next_plate = plate + offset if decision in ("second_plate", "repeat_plate") else None
    evidence = {
        "call": CALL,
        "step": "decide",
        "action_id": action_id,
        "card_sha256": card_sha,
        "read": {"file": f"{READS_DIR}/{read}", "sha256": read_sha, "assay": assay, "plate": plate},
        "simulated": True,
        "decision": decision,
        "next_plate": next_plate,
        "next_top_M": next_tops,
        **_evidence(result, tops, card),
        "worklist": work,
        "notes": notes,
    }
    return {
        "ok": True,
        "call": CALL,
        "step": "decide",
        "assay": assay,
        "plate": plate,
        "decision": decision,
        "next_plate": next_plate,
        "move_up": [ROWS[r] for r in flagged if result.labels[r] == NEEDS_HIGHER],
        "move_down": [ROWS[r] for r in flagged if result.labels[r] == NEEDS_LOWER],
        "moves": len(work["moves"]) if work else 0,
        **_summary(result),
        "card_sha256": card_sha,
        "read_sha256": read_sha,
        **_write(log.run_dir, f"{action_id}.json", _json(evidence)),
        "simulated": True,
        "notes": notes,
    }


def _load_decision(
    log: RunLog, lines: Sequence[Mapping[str, Any]], decision_id: Optional[str]
) -> Tuple[Mapping[str, Any], Dict[str, Any]]:
    """The record line of a decision, and its evidence file if it is unchanged."""
    found = [ln for ln in _done(lines, "decide") if ln["action_id"] == decision_id]
    if not found:
        raise CallRefused(f"the record has no decision with action_id {decision_id!r}")
    line = found[0]
    path = Path(log.run_dir) / line["result"]["file"]
    raw = path.read_bytes() if path.is_file() else b""
    if _sha256(raw) != line["result"]["file_sha256"]:
        raise CallRefused(
            f"{line['result']['file']} is missing or was changed after record line {line['seq']}"
        )
    return line, json.loads(raw)


def check(
    log: RunLog, read: Optional[str], decision_id: Optional[str], action_id: str
) -> Dict[str, Any]:
    """Judge the second plate, at the doses its recorded moves made from the starting wells."""
    lines = log.check().lines
    card, card_sha = _opened_card(lines)
    line, decided = _load_decision(log, lines, decision_id)
    for ln in _done(lines, "check"):
        if ln["arguments"].get("decision_id") == decision_id:
            raise CallRefused(
                f"decision {decision_id!r} was already checked by action_id {ln['action_id']!r}"
            )
    if decided["decision"] != "second_plate":
        raise CallRefused(f"decision {decision_id!r} was {decided['decision']}: nothing to check")
    # decide read the record after its own intent line, and refused if any liquid call was
    # there. So every later one counts, even if it ran before decide's outcome line.
    began = max(
        ln["seq"]
        for ln in lines
        if ln["action_id"] == decision_id and ln["phase"] == "intent" and ln["seq"] < line["seq"]
    )
    try:
        moves = match(decided["worklist"], ran_after(lines, began))
        made = doses_made(decided["worklist"], moves, card)
    except SeriesUnfinished as exc:
        if exc.session in (None, log.session):
            raise CallRefused(f"the new dose series is not finished: {exc}. Finish it, then check")
        raise CallRefused(
            f"the new dose series is not finished: {exc}. Only the server session that set up "
            "its deck can finish it. If that server has stopped, a person must check the plate, "
            "and the work goes on in a new run directory"
        )
    except SeriesError as exc:
        raise CallRefused(
            f"what is in the new dose series is not known: {exc}. A person must check the "
            "plate, and the work goes on in a new run directory"
        )
    data, read_sha = load_read(log.run_dir, read)
    if (data["assay"], data["plate"]) != (decided["read"]["assay"], decided["next_plate"]):
        raise CallRefused(
            f"this read is {data['assay']} plate {data['plate']}, but the decision asked for "
            f"{decided['read']['assay']} plate {decided['next_plate']}"
        )
    tops = [card["doses"]["first_top_M"]] * len(ROWS)
    for row, doses in made.items():
        tops[ROWS.index(row)] = doses[-1]
    rows = [ROWS.index(row) for row in made]
    result = _judge(data, card, tops, rows)
    left = [ROWS[r] for r in rows if result.labels[r] not in (USABLE, NO_RESPONSE)]
    # A second plate that failed its controls settles nothing. After a row's doses have
    # moved, no further plate is automatic, so that is a person's decision too.
    outcome = "person_decides" if left else "settled"
    evidence = {
        "call": CALL,
        "step": "check",
        "action_id": action_id,
        "decision_id": decision_id,
        "card_sha256": card_sha,
        "read": {
            "file": f"{READS_DIR}/{read}",
            "sha256": read_sha,
            "assay": data["assay"],
            "plate": data["plate"],
        },
        "simulated": True,
        "outcome": outcome,
        "doses_made_M": made,
        "moves_matched": {
            "count": len(moves),
            "first_seq": moves[0]["seq"],
            "last_seq": moves[-1]["seq"],
        },  # fmt: skip
        **_evidence(result, tops, card),
    }
    return {
        "ok": True,
        "call": CALL,
        "step": "check",
        "decision_id": decision_id,
        "assay": data["assay"],
        "plate": data["plate"],
        "outcome": outcome,
        "unsettled": left,
        "moves": len(moves),
        **_summary(result),
        "card_sha256": card_sha,
        "read_sha256": read_sha,
        **_write(log.run_dir, f"{action_id}.json", _json(evidence)),
        "simulated": True,
    }


def run_step(
    log: RunLog, step: str, read: Optional[str], decision_id: Optional[str], action_id: str
) -> Dict[str, Any]:
    """Run 1 step of the call for the MCP tool."""
    if step == "open":
        return open_call(log)
    if step == "decide":
        return decide(log, read, action_id)
    if step == "check":
        return check(log, read, decision_id, action_id)
    raise CallRefused(f"unknown step {step!r}; use open, decide or check")
