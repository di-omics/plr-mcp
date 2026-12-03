"""MCP server exposing a PyLabRobot lab as tools.

Runs over stdio by default (the transport Claude Desktop, Claude Code, and most
MCP clients use). Every tool is thin: it forwards to a single shared `Lab`
instance defined in `plr_mcp.lab`, which holds the live PyLabRobot objects.

Pick the liquid-handling backend with PLR_MCP_BACKEND (chatterbox, star, ot2,
evo); the default is chatterbox, which runs with no hardware. For ot2 set
PLR_MCP_OT2_HOST to the robot's IP. The backend and the OT-2 host are fixed
when the server starts: a setup_deck call may name only that backend or
chatterbox, and on ot2 no host but the server's own, so an agent cannot choose
hardware through a tool argument.

Clean stdio: the stdio transport keeps the process's original stdout for MCP
messages only. Everything else written to stdout (the chatterbox backends print
each action they simulate) is sent to stderr, so that printout cannot break a
session.

Run record: set PLR_MCP_RUN_DIR and every state-changing tool call that runs
writes an intent line and an outcome line to <dir>/run_record.jsonl (see
runlog.py). The liquid-handling tools and the PCR protocol run take an optional
action_id; with a run record, an action_id that completed is replayed from the
record instead of run again, and one whose earlier attempt has no outcome line,
or failed after it may have run, is refused, because it may have dispensed.
While such an action is in the record, or when the record's hash chain does not
verify, the run directory is on hold and no state-changing call runs.
plr_run_log and plr_action_status read the record. PLR_MCP_SIM_FAULT is a
simulation-only fault for demos and tests (see sim_fault_mode).

Turns: the MCP SDK runs requests concurrently, so the calls that use the liquid
handler (the liquid-handling tools, setup_deck, the PCR run and connect_check)
take turns on 1 lock, and none can close or reopen the STAR link under another.
When its turn comes, a recorded call checks the hold again, so a call that
waited behind one that put the run on hold runs nothing.

Expert calls: plr_expert_call applies a scientist's written rule to a simulated
plate read and puts the rule, the decision and the check in the same record.
It takes an action_id too, and it moves nothing, so it never holds a run (see
expert/).

Tool naming: every tool is registered under a `plr_` prefix (`plr_aspirate`,
`plr_transfer`, ...) so it stays unambiguous when this server is loaded next to
others. The Python function keeps the short name.

Tool annotations: each tool carries MCP hints (readOnlyHint / destructiveHint /
idempotentHint / openWorldHint) so a client can tell a probe (connect_check,
deck_state, read_plate) apart from a tool that moves a physical arm or liquid
(setup_deck with home, the liquid-handling tools, run_pcr_enrichment_round1). Treat every
`destructiveHint=True` tool as capable of real motion on non-chatterbox backends.

Error convention (uniform across tools):
  * Invalid arguments and unmet preconditions RAISE (FastMCP returns them as tool
    errors): an unknown backend, a backend the server was not started with, a
    bad well range, calling a liquid-handling tool before setup_deck, moving
    before a real instrument is homed, an expert call step that cannot be done,
    or a call the run record refuses (an uncertain action_id, a run on hold, or
    a record that does not verify).
  * Expected operational states that a correct call can still hit are RETURNED as
    a normal result with a `notes` list the agent can act on: `ok: False` for a
    missing vendor extra, a human-gated real run awaiting confirm=true, or a
    connect_check that cannot reach the instrument or comes after setup_deck on
    star; `ok: True` with `connected: False` when setup_deck cannot reach the
    hardware.
Every successful result also carries `simulated`: True means a chatterbox stub
with no instrument attached; never read a `simulated: True` value as a real
measurement.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import sys
from contextlib import nullcontext
from typing import Any, Annotated, Awaitable, Callable, Dict, Literal, Mapping, Optional, cast

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.server.stdio import stdio_server
from mcp.types import ToolAnnotations
from pydantic import Field

from . import __version__, schemas
from .analysis import generate_analysis
from .expert.second_plate import READ_PATTERN, CallRefused, run_step
from .lab import Lab, LabNotReady
from .protocols import ScriptNotFound
from .protocols import run_pcr_enrichment_round1 as _run_pcr_enrichment_round1
from .runlog import (
    ID_PATTERN,
    RunLog,
    action_view,
    broken_message,
    hold_message,
    holding,
    new_action_id,
)

mcp = FastMCP(
    "plr-mcp",
    instructions=(
        "plr-mcp drives PyLabRobot lab instruments. Call plr_setup_deck before any liquid-handling "
        "tool (on a STAR, plr_connect_check, the zero-motion probe, works only before it). Every "
        "instrument result has `simulated`; true means no instrument is attached, so never report "
        "it as a measurement. Give every liquid-handling call, the PCR protocol run included, its "
        "own action_id that names the move and the plate. If a call gets no reply, call "
        "plr_action_status with the same action_id, and never send the move again under a new "
        "ID. If a result says the run is on hold, stop and ask a person. Never set home=true or "
        "confirm=true unless the operator asks you to."
    ),
)
# Report this package's version, not the MCP SDK's, in the initialize reply.
mcp._mcp_server.version = __version__

# A PyLabRobot well range: a single well (A1), a full or partial column
# (A1:H1, A1:D1). Kept deliberately loose on plate size (rows A-Z, 1-2 digit
# columns) so it also fits 384-well labware; Lab still validates against the
# labware actually loaded.
_WELL_RANGE = r"^[A-Za-z]{1,2}\d{1,2}(:[A-Za-z]{1,2}\d{1,2})?$"

_backend = os.environ.get("PLR_MCP_BACKEND", "chatterbox").strip().lower()
# Back-compat: PLR_MCP_SIMULATE=0 used to mean "real hardware" (liquid handler). It applies
# only when PLR_MCP_BACKEND is not set, so an explicit backend always wins and a stale export
# cannot turn a server meant for simulation into one on hardware.
if "PLR_MCP_BACKEND" not in os.environ and os.environ.get(
    "PLR_MCP_SIMULATE", "1"
).strip().lower() in ("0", "false", "no", "off"):
    _backend = "star"
_host = os.environ.get("PLR_MCP_OT2_HOST")

# Fixed at start. setup_deck may name only this backend or chatterbox, and on
# ot2 only this host.
SERVER_BACKEND = _backend
SERVER_HOST = _host

SIM_FAULT_MODES = ("lose_ack_after_execute", "lose_ack_after_record")
SIM_FAULT_EXIT_CODE = 75


class BackendNotAllowed(ValueError):
    """A tool call named a backend other than the one the server started with."""


def check_backend(backend: Optional[str]) -> None:
    """Refuse a tool-call backend unless it is the server's own or chatterbox."""
    if backend is not None and backend not in (SERVER_BACKEND, "chatterbox"):
        raise BackendNotAllowed(
            f"backend {backend!r} refused: this server was started with "
            f"PLR_MCP_BACKEND={SERVER_BACKEND!r}, and a tool call may name only that "
            "backend or 'chatterbox'. Nothing was connected. Restart the server to "
            "change hardware."
        )


def check_host(backend: str, host: Optional[str]) -> None:
    """Refuse an OT-2 host other than the one the server was started with."""
    if backend == "ot2" and host is not None and host != SERVER_HOST:
        raise BackendNotAllowed(
            f"host {host!r} refused: this server was started with "
            f"PLR_MCP_OT2_HOST={SERVER_HOST!r}, and a tool call cannot point it at another "
            "robot. Nothing was connected. Restart the server to change hardware."
        )


def sim_fault_mode(backend: str, env: Mapping[str, str], recording: bool) -> Optional[str]:
    """Read PLR_MCP_SIM_FAULT, a simulation-only fault for the interrupted demo.

    lose_ack_after_execute: on the first liquid-handling call, write the intent
    line, run the simulated command, then exit the process at once, with no
    outcome line and no reply. lose_ack_after_record: the same, but write the
    outcome line before exiting. Both act on the run record, so both need
    PLR_MCP_RUN_DIR. The server refuses to start when the variable is set on any
    backend other than chatterbox, names an unknown mode, or is set without
    PLR_MCP_RUN_DIR.
    """
    mode = env.get("PLR_MCP_SIM_FAULT", "").strip()
    if not mode:
        return None
    if backend != "chatterbox":
        raise SystemExit(
            f"plr-mcp: PLR_MCP_SIM_FAULT={mode} is a simulation-only fault and is refused on "
            f"the {backend!r} backend. Unset PLR_MCP_SIM_FAULT to start this server."
        )
    if mode not in SIM_FAULT_MODES:
        raise SystemExit(
            f"plr-mcp: unknown PLR_MCP_SIM_FAULT={mode!r}; use {' or '.join(SIM_FAULT_MODES)}."
        )
    if not recording:
        raise SystemExit(
            f"plr-mcp: PLR_MCP_SIM_FAULT={mode} needs PLR_MCP_RUN_DIR: the fault acts on the "
            "run record, so without one it would never fire."
        )
    return mode


SIM_FAULT = sim_fault_mode(
    SERVER_BACKEND, os.environ, bool(os.environ.get("PLR_MCP_RUN_DIR", "").strip())
)
RUNLOG = RunLog.from_env()
LAB = Lab(backend=_backend, host=_host)

_ACTION_ID = Annotated[
    Optional[str],
    Field(
        pattern=ID_PATTERN,
        description="Optional caller-chosen ID for this action (1 to 64 letters, digits, '.', "
        "'_', ':' or '-'). With a run record (PLR_MCP_RUN_DIR): an ID that already completed "
        "is not run again and its recorded result comes back with replayed=true and "
        "recorded_by naming the session that ran it; an ID whose earlier attempt has no "
        "outcome line, or failed after it may have run, is refused, because it may have "
        "dispensed, and while it stays that way the whole run directory is on hold: every "
        "state-changing call is refused, new IDs included, until a person checks. IDs are "
        "shared by every session and restart on the same run directory, so make each one "
        "unique to this move on this plate (for example with the date and plate name), and "
        "never reuse one for a new move. Without an ID the call is recorded under a "
        "generated one. Without a run record it is not checked.",
    ),
]

# The expert call's own version: its steps move nothing, so they never hold a run.
_STEP_ID = Annotated[
    Optional[str],
    Field(
        pattern=ID_PATTERN,
        description="Optional caller-chosen ID for this step (1 to 64 letters, digits, '.', "
        "'_', ':' or '-'; at most 60 for decide, because its worklist adds 4 to number each "
        "move). A step that already completed is not run again: its recorded result comes "
        "back with replayed=true and recorded_by. A refused step may run again under the same "
        "ID, also with a corrected read or decision_id. A step with no outcome line blocks only "
        "its own ID. It moves nothing, so it does not hold the run: ask again under a new ID. "
        "IDs are shared by every session on the same run directory. Without an ID the step is "
        "recorded under a generated one.",
    ),
]

_NOT_RECORDING = "PLR_MCP_RUN_DIR is not set, so this server writes no run record."


def _sim_fault(point: str) -> None:
    """Exit at once, with no reply, when the armed simulated fault is at `point`."""
    if SIM_FAULT == point and LAB.backend == "chatterbox":
        sys.stderr.write(
            f"plr-mcp: SIMULATED FAULT {point} (simulation only): exiting now with no reply.\n"
        )
        sys.stderr.flush()
        os._exit(SIM_FAULT_EXIT_CODE)


# The MCP SDK runs each request in its own task, so 2 calls can overlap. The calls that
# use the liquid handler take turns, so none can close or reopen the STAR link under a
# move or a protocol run. The other tools never wait for it: a heater-shaker stop must
# not wait out a timed shake, and an expert call holds its file lock while it runs.
_LIQUID_HANDLER = asyncio.Lock()
_HANDLER_TOOLS = frozenset({"plr_setup_deck", "plr_run_pcr_enrichment_round1"})


def _record_backend(arguments: Dict[str, Any], lab: Lab) -> str:
    """The backend a call runs on: the one it names, if the server allows it, else the deck's."""
    named = arguments.get("backend")
    return named if named in (SERVER_BACKEND, "chatterbox") else lab.backend


async def _recorded(
    tool: str,
    arguments: Dict[str, Any],
    call: Callable[[Optional[str]], Awaitable[dict]],
    action_id: Optional[str] = None,
    liquid: bool = False,
    still: bool = False,
) -> dict:
    """Run 1 state-changing tool call under the run record.

    Without PLR_MCP_RUN_DIR this only awaits the call (taking its turn on the
    liquid handler, as below). With it: decide from the record (run, replay, or
    refuse), write the intent line, wait for the liquid handler if the call uses
    it, run, write the outcome line. When its turn comes, a call that waited
    checks the hold again: a call that ran meanwhile may have put the run on
    hold. `liquid` marks the liquid-handling tools: their commands go through
    the adapter's device record, which tells a failure before any command
    reached the backend (executed "no") from one after (executed "maybe").
    `still` marks a tool that moves nothing, so any failure of it is executed
    "no". A call that ends before its turn came, or that the hold stops when it
    comes, ran nothing, so it is executed "no" too.
    """
    uses_handler = liquid or tool in _HANDLER_TOOLS
    turn = _LIQUID_HANDLER if uses_handler else nullcontext()
    if RUNLOG is None:
        async with turn:
            return await call(action_id)
    aid = action_id or new_action_id()
    args = json.loads(json.dumps(arguments))
    backend = _record_backend(arguments, LAB)
    begin = RUNLOG.begin(tool, args, aid, backend=backend, simulated=backend == "chatterbox")
    if begin.decision == "replay" and begin.view and begin.view.last_outcome:
        done = begin.view.last_outcome
        seqs = [begin.view.intents[-1]["seq"], done["seq"]]
        return {
            **(done.get("result") or {}),
            "action_id": aid,
            "replayed": True,
            "record_seqs": seqs,
            "recorded_by": {k: done.get(k) for k in ("run_id", "session", "time")},
        }
    if begin.decision != "run" or begin.intent is None:
        raise RuntimeError(begin.message)
    lab = LAB  # setup_deck may replace LAB during the call
    first_entry = len(lab.device_log)
    started = False
    try:
        async with turn:
            lab = LAB  # read again: another call may have replaced LAB while this one waited
            first_entry = len(lab.device_log)
            # A call that ran while this one waited may have put the run on hold.
            held = RUNLOG.hold_reason() if uses_handler else None
            if held:
                raise RuntimeError(held)
            started = True
            result = await call(aid)
    except BaseException as exc:
        # Only commands that reached the backend count; one PyLabRobot refused
        # first (no tip, a tip already on) stays "not_sent".
        log = lab.device_log[first_entry:]
        sent = [e for e in log if e["action_id"] == aid and e["state"] != "not_sent"]
        refused = isinstance(exc, (LabNotReady, BackendNotAllowed, ScriptNotFound))
        before_any = liquid or still or refused or not started
        executed = "maybe" if sent or not before_any else "no"
        error = {"error": f"{type(exc).__name__}: {exc}"[:300]}
        ran_on = _record_backend(arguments, lab)
        RUNLOG.finish(begin.intent, "failed", executed, error, ran_on, ran_on == "chatterbox")
        raise
    if liquid:
        _sim_fault("lose_ack_after_execute")
    ok = result.get("ok") is not False
    status, executed = ("completed", "yes") if ok else ("failed", "no")
    ran_on = _record_backend(arguments, lab)
    outcome = RUNLOG.finish(begin.intent, status, executed, result, ran_on, ran_on == "chatterbox")
    if liquid:
        _sim_fault("lose_ack_after_record")
    seqs = [begin.intent["seq"], outcome["seq"]]
    return {**result, "action_id": aid, "replayed": False, "record_seqs": seqs}


@mcp.tool(
    name="plr_connect_check",
    annotations=ToolAnnotations(
        title="Connect check (zero motion)",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
async def connect_check() -> schemas.ConnectCheckResult:
    """Zero-motion hardware pre-flight. Opens the link to the real instrument,
    reads its identity (channel count, whether it is already initialized, tip
    presence), and closes. Does NOT move the arm and does not build a deck. Use
    this first, before plr_setup_deck, at the instrument to prove the server can
    talk to the STAR before anything moves. After plr_setup_deck it opens
    nothing and changes nothing: it returns ok false with a note. On the
    chatterbox backend it returns a simulation stub."""
    async with _LIQUID_HANDLER:  # never while another call uses the liquid handler
        return cast(schemas.ConnectCheckResult, await LAB.connect_check())


@mcp.tool(
    name="plr_setup_deck",
    annotations=ToolAnnotations(
        title="Set up deck",
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
async def setup_deck(
    backend: Annotated[
        Optional[Literal["chatterbox", "star", "ot2", "evo"]],
        Field(
            description="Liquid-handling backend; None uses the server's configured backend. "
            "Only that backend or chatterbox is accepted; the hardware backend is fixed when "
            "the server starts (PLR_MCP_BACKEND), so any other value is refused."
        ),
    ] = None,
    host: Annotated[
        Optional[str],
        Field(
            description="OT-2 robot IP address. The host is fixed when the server starts "
            "(PLR_MCP_OT2_HOST): on ot2 only that value is accepted, and other backends "
            "ignore it."
        ),
    ] = None,
    home: Annotated[
        bool,
        Field(
            description="Physical-motion gate for real hardware. False = connect without moving "
            "(for star, a zero-motion connect + identify); liquid-handling tools stay blocked "
            "until homed. True runs the full init that HOMES the channels and iSWAP, so the deck "
            "must be physically clear. chatterbox ignores this."
        ),
    ] = False,
    tip_rail: Annotated[int, Field(ge=1, description="Deck rail position for the tip rack.")] = 1,
    plate_rail: Annotated[int, Field(ge=1, description="Deck rail position for the plate.")] = 10,
    tip_rack: Annotated[
        Optional[str],
        Field(
            description="PyLabRobot tip-rack definition name; must match the deck. None keeps "
            "the default hamilton_96_tiprack_1000uL_filter."
        ),
    ] = None,
    plate: Annotated[
        Optional[str],
        Field(
            description="PyLabRobot plate definition name; must match the deck. None keeps the "
            "default Cor_96_wellplate_360ul_Fb."
        ),
    ] = None,
) -> schemas.SetupDeckResult:
    """Initialize the liquid handler and place labware. Call this before any
    liquid handling tool.

    backend: defaults to the server's configured backend (PLR_MCP_BACKEND, fixed
    at start). A call may name only that backend or 'chatterbox' (simulation,
    no hardware); any other value is refused with an error and nothing
    connects. Changing hardware means restarting the server.

    home: physical-motion gate for real hardware. Default False = connect
    without moving (for star, a zero-motion connect + identify); liquid-handling
    tools stay blocked until homed. home=True runs the full init that HOMES the
    channels and iSWAP, so the deck must be physically clear. chatterbox ignores
    home.

    tip_rail / plate_rail: deck rail positions. tip_rack / plate: PyLabRobot
    labware definition names, so they match what is physically on the deck.
    host: OT-2 robot IP address. Like the backend it is fixed at start
    (PLR_MCP_OT2_HOST): on ot2 any other value is refused and nothing
    connects; other backends ignore it."""

    async def run(_aid: Optional[str]) -> dict:
        global LAB
        check_backend(backend)
        target = backend or LAB.backend
        check_host(target, host)
        if backend is not None or host is not None:
            await LAB._teardown()  # release any open link before building another
            LAB = Lab(backend=target, host=SERVER_HOST)  # never a host from the call
        return await LAB.setup_deck(
            tip_rail=tip_rail,
            plate_rail=plate_rail,
            home=home,
            tip_rack=tip_rack,
            plate=plate,
        )

    arguments = dict(
        backend=backend,
        host=host,
        home=home,
        tip_rail=tip_rail,
        plate_rail=plate_rail,
        tip_rack=tip_rack,
        plate=plate,
    )
    return cast(schemas.SetupDeckResult, await _recorded("plr_setup_deck", arguments, run))


@mcp.tool(
    name="plr_deck_state",
    annotations=ToolAnnotations(
        title="Deck state",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
async def deck_state() -> schemas.DeckStateResult:
    """List the resources currently assigned to the deck and the run mode."""
    return cast(schemas.DeckStateResult, LAB.deck_state())


@mcp.tool(
    name="plr_pick_up_tips",
    annotations=ToolAnnotations(
        title="Pick up tips",
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
async def pick_up_tips(
    wells: Annotated[
        str,
        Field(
            pattern=_WELL_RANGE,
            description="PyLabRobot range: 'A1', 'A1:H1' (a full column), or 'A1:D1'.",
        ),
    ] = "A1:H1",
    action_id: _ACTION_ID = None,
) -> schemas.LiquidHandlingResult:
    """Pick up tips from the tip rack. `wells` is a PyLabRobot range such as
    'A1', 'A1:H1' (a full column), or 'A1:D1'."""
    return cast(
        schemas.LiquidHandlingResult,
        await _recorded(
            "plr_pick_up_tips",
            {"wells": wells},
            lambda aid: LAB.pick_up_tips(wells, action_id=aid),
            action_id=action_id,
            liquid=True,
        ),
    )


@mcp.tool(
    name="plr_drop_tips",
    annotations=ToolAnnotations(
        title="Drop tips",
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
async def drop_tips(
    wells: Annotated[
        str,
        Field(pattern=_WELL_RANGE, description="PyLabRobot range to return tips to, e.g. 'A1:H1'."),
    ] = "A1:H1",
    action_id: _ACTION_ID = None,
) -> schemas.LiquidHandlingResult:
    """Return tips to the tip rack at the given range."""
    return cast(
        schemas.LiquidHandlingResult,
        await _recorded(
            "plr_drop_tips",
            {"wells": wells},
            lambda aid: LAB.drop_tips(wells, action_id=aid),
            action_id=action_id,
            liquid=True,
        ),
    )


@mcp.tool(
    name="plr_aspirate",
    annotations=ToolAnnotations(
        title="Aspirate",
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
async def aspirate(
    wells: Annotated[
        str, Field(pattern=_WELL_RANGE, description="Plate wells to aspirate from, e.g. 'A1:H1'.")
    ],
    volume: Annotated[
        float,
        Field(
            gt=0,
            le=1000,
            description="Microliters per well. Upper bound is the 1000 uL default tip capacity.",
        ),
    ],
    action_id: _ACTION_ID = None,
) -> schemas.LiquidHandlingResult:
    """Aspirate `volume` microliters from each plate well in `wells`."""
    return cast(
        schemas.LiquidHandlingResult,
        await _recorded(
            "plr_aspirate",
            {"wells": wells, "volume": volume},
            lambda aid: LAB.aspirate(wells, volume, action_id=aid),
            action_id=action_id,
            liquid=True,
        ),
    )


@mcp.tool(
    name="plr_dispense",
    annotations=ToolAnnotations(
        title="Dispense",
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
async def dispense(
    wells: Annotated[
        str, Field(pattern=_WELL_RANGE, description="Plate wells to dispense into, e.g. 'A1:H1'.")
    ],
    volume: Annotated[
        float,
        Field(
            gt=0,
            le=1000,
            description="Microliters per well. Upper bound is the 1000 uL default tip capacity.",
        ),
    ],
    action_id: _ACTION_ID = None,
) -> schemas.LiquidHandlingResult:
    """Dispense `volume` microliters into each plate well in `wells`."""
    return cast(
        schemas.LiquidHandlingResult,
        await _recorded(
            "plr_dispense",
            {"wells": wells, "volume": volume},
            lambda aid: LAB.dispense(wells, volume, action_id=aid),
            action_id=action_id,
            liquid=True,
        ),
    )


@mcp.tool(
    name="plr_transfer",
    annotations=ToolAnnotations(
        title="Transfer",
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
async def transfer(
    source: Annotated[
        str,
        Field(pattern=_WELL_RANGE, description="Source wells, at most one column, e.g. 'A1:H1'."),
    ],
    dest: Annotated[
        str,
        Field(
            pattern=_WELL_RANGE,
            description="Destination wells; same count as source, e.g. 'A12:H12'.",
        ),
    ],
    volume: Annotated[
        float,
        Field(
            gt=0,
            le=1000,
            description="Microliters per well. Upper bound is the 1000 uL default tip capacity.",
        ),
    ],
    tips: Annotated[
        Optional[str],
        Field(
            pattern=_WELL_RANGE,
            description=(
                "Tip range; defaults to A1..(n)1 for n wells. Tips go back to the same spots, so "
                "the default reuses them on every call: pass an unused column for fresh tips."
            ),
        ),
    ] = None,
    action_id: _ACTION_ID = None,
) -> schemas.TransferResult:
    """Transfer `volume` microliters from `source` wells to `dest` wells in one
    head pass (pick up tips, aspirate, dispense, drop tips). Source and dest
    ranges must have the same well count, at most one column.

    With a run record, pass an action_id to make the transfer safe to retry: a
    completed action_id is replayed from the record and never dispenses twice;
    one with no recorded outcome is refused, and the run should be held."""
    return cast(
        schemas.TransferResult,
        await _recorded(
            "plr_transfer",
            {"source": source, "dest": dest, "volume": volume, "tips": tips},
            lambda aid: LAB.transfer(source, dest, volume, tips=tips, action_id=aid),
            action_id=action_id,
            liquid=True,
        ),
    )


@mcp.tool(
    name="plr_read_plate",
    annotations=ToolAnnotations(
        title="Read plate",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
async def read_plate(
    mode: Annotated[
        Literal["absorbance", "fluorescence", "luminescence"],
        Field(
            description="absorbance uses wavelength; fluorescence uses excitation/emission/"
            "focal_height; luminescence uses focal_height."
        ),
    ] = "absorbance",
    wavelength: Annotated[int, Field(ge=200, le=1000, description="nm, absorbance mode.")] = 600,
    excitation: Annotated[int, Field(ge=200, le=1000, description="nm, fluorescence mode.")] = 485,
    emission: Annotated[int, Field(ge=200, le=1000, description="nm, fluorescence mode.")] = 520,
    focal_height: Annotated[
        float, Field(ge=0, le=25, description="mm, fluorescence/luminescence modes.")
    ] = 7.5,
) -> schemas.ReadPlateResult:
    """Read the plate in the reader. `mode` is 'absorbance' (uses wavelength),
    'fluorescence' (uses excitation/emission/focal_height), or 'luminescence'
    (uses focal_height)."""
    return cast(
        schemas.ReadPlateResult,
        await LAB.read_plate(
            mode=mode,
            wavelength=wavelength,
            excitation=excitation,
            emission=emission,
            focal_height=focal_height,
        ),
    )


@mcp.tool(
    name="plr_thermocycler",
    annotations=ToolAnnotations(
        title="Thermocycler control",
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
async def thermocycler(
    action: Annotated[
        Literal["set_block", "set_lid", "open_lid", "close_lid", "deactivate", "status"],
        Field(description="set_block needs block_temp; set_lid needs lid_temp."),
    ],
    block_temp: Annotated[
        Optional[float], Field(ge=0, le=110, description="Block temperature in Celsius.")
    ] = None,
    lid_temp: Annotated[
        Optional[float], Field(ge=0, le=120, description="Lid temperature in Celsius.")
    ] = None,
) -> schemas.ThermocyclerResult:
    """Control the thermocycler. `action` is one of: set_block (needs
    block_temp), set_lid (needs lid_temp), open_lid, close_lid, deactivate,
    status. Temperatures are in Celsius. status only reads, so it is not
    written to the run record and still works while the run is on hold."""
    if action == "status":
        return cast(schemas.ThermocyclerResult, await LAB.thermocycler(action))
    return cast(
        schemas.ThermocyclerResult,
        await _recorded(
            "plr_thermocycler",
            {"action": action, "block_temp": block_temp, "lid_temp": lid_temp},
            lambda _aid: LAB.thermocycler(action, block_temp=block_temp, lid_temp=lid_temp),
        ),
    )


@mcp.tool(
    name="plr_heater_shaker",
    annotations=ToolAnnotations(
        title="Heater-shaker control",
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
async def heater_shaker(
    action: Annotated[
        Literal["set_temperature", "shake", "stop", "deactivate", "status"],
        Field(description="set_temperature needs temperature; shake needs speed."),
    ],
    temperature: Annotated[
        Optional[float], Field(ge=0, le=120, description="Celsius, for set_temperature.")
    ] = None,
    speed: Annotated[Optional[float], Field(gt=0, le=3000, description="rpm, for shake.")] = None,
    duration: Annotated[
        Optional[float], Field(gt=0, description="Seconds, optional, for shake.")
    ] = None,
) -> schemas.HeaterShakerResult:
    """Control the heater-shaker. `action` is one of: set_temperature (needs
    temperature in Celsius), shake (needs speed in rpm, optional duration in
    seconds), stop, deactivate, status. status only reads, so it is not written
    to the run record and still works while the run is on hold."""
    if action == "status":
        return cast(schemas.HeaterShakerResult, await LAB.heater_shaker(action))
    arguments = {"action": action, "temperature": temperature, "speed": speed, "duration": duration}
    return cast(
        schemas.HeaterShakerResult,
        await _recorded(
            "plr_heater_shaker",
            arguments,
            lambda _aid: LAB.heater_shaker(
                action, temperature=temperature, speed=speed, duration=duration
            ),
        ),
    )


@mcp.tool(
    name="plr_generate_analysis_pipeline",
    annotations=ToolAnnotations(
        title="Generate analysis pipeline",
        readOnlyHint=False,
        destructiveHint=True,  # overwrites files of the same names in out_dir
        idempotentHint=True,
        openWorldHint=False,
    ),
)
async def generate_analysis_pipeline(
    out_dir: Annotated[
        str, Field(description="Directory to write the two scripts into (created if missing).")
    ] = "analysis_out",
    read_length: Annotated[
        int, Field(ge=1, le=1000, description="Read-length metadata passed to the alignment hook.")
    ] = 100,
    strand: Annotated[
        int, Field(ge=0, le=2, description="Strandedness convention passed to the counting hook.")
    ] = 1,
    cluster_resolution: Annotated[
        float,
        Field(gt=0, description="Resolution metadata passed to the downstream-analysis hook."),
    ] = 1.0,
) -> schemas.AnalysisPipelineResult:
    """Generate a kit- and tool-agnostic single-cell RNA-seq workflow.

    Writes scrnaseq_pipeline.sh with executable hooks for optional
    demultiplexing, UMI preprocessing, alignment, and counting, plus
    scrnaseq_analysis.py as a neutral downstream-analysis hook dispatcher.
    Hook implementations are not bundled. RESEARCH USE ONLY.
    """

    async def run(_aid: Optional[str]) -> dict:
        return generate_analysis(
            out_dir,
            read_length=read_length,
            strand=strand,
            cluster_resolution=cluster_resolution,
        )

    arguments = dict(
        out_dir=out_dir,
        read_length=read_length,
        strand=strand,
        cluster_resolution=cluster_resolution,
    )
    return cast(
        schemas.AnalysisPipelineResult,
        await _recorded("plr_generate_analysis_pipeline", arguments, run),
    )


@mcp.tool(
    name="plr_run_pcr_enrichment_round1",
    annotations=ToolAnnotations(
        title="Run PCR enrichment round 1 (validated)",
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
async def run_pcr_enrichment_round1(
    backend: Annotated[
        Literal["chatterbox", "star"],
        Field(
            description="chatterbox dry-runs with no hardware; star drives the real STAR and "
            "is accepted only when the server was started with PLR_MCP_BACKEND=star."
        ),
    ] = "chatterbox",
    mode: Annotated[
        Literal["deck", "pcr1-mm"],
        Field(
            description="deck assigns the deck and moves no liquid; pcr1-mm also runs the "
            "operator-owned external transfer. On star both modes run PyLabRobot's full STAR "
            "setup, which moves the channels and the iSWAP, and every run ends by parking the "
            "iSWAP (a cancelled call parks nothing and only closes its link)."
        ),
    ] = "deck",
    return_tips: Annotated[
        bool,
        Field(description="True returns tips (observation only); False discards (production)."),
    ] = False,
    tip_col: Annotated[int, Field(ge=1, le=12, description="Tip column to use.")] = 1,
    confirm: Annotated[
        bool,
        Field(
            description="Required True for the star backend in both modes: connecting moves the "
            "channels and the iSWAP, and pcr1-mm moves liquid (human-gated: only the operator "
            "may approve it)."
        ),
    ] = False,
    action_id: _ACTION_ID = None,
) -> schemas.PcrEnrichmentRound1Result:
    """Run the operator's validated PCR enrichment round 1 master-mix protocol
    (01_pcr_enrichment_round1_mastermix_col1.py). This does NOT reimplement the
    protocol; it imports the real script and runs its own functions. Liquid
    volumes, channel usage, geometry, and safety behavior remain operator-owned
    in that external run card. The wrapper fails closed if its transfer
    contract is incomplete.

    backend: 'chatterbox' dry-runs with no hardware; 'star' drives the real
    liquid handler, is accepted only on a server started with
    PLR_MCP_BACKEND=star, and requires confirm=True in both modes (human-gated:
    only the operator may approve it). mode: 'deck' assigns the deck and moves
    no liquid; 'pcr1-mm' also runs the external run card's transfer. On star
    both modes run PyLabRobot's full STAR setup, which moves the channels and
    the iSWAP, and every run ends by parking the iSWAP (a cancelled call parks
    nothing and only closes its link). return_tips True is observation only;
    False discards (production).

    On star this tool, not the script, opens a new connection to the STAR and
    hands it to the script. Right before it connects, after the script has
    loaded and passed its checks, the server drops its own STAR deck and closes
    its link (no motion), so 2 drivers never share the USB. Afterwards the other
    liquid-handling tools stay blocked until a person clears the deck and
    approves plr_setup_deck with home=true.

    Give it an action_id, as for a liquid-handling call: with a run record, a
    run whose outcome was never recorded, or that failed once its script was
    found, holds the run directory. Set PLR_MCP_STARLAB_DIR to the folder that
    holds your validated script."""
    arguments = dict(
        backend=backend, mode=mode, return_tips=return_tips, tip_col=tip_col, confirm=confirm
    )

    async def run(_aid: Optional[str]) -> dict:
        check_backend(backend)
        closed_link = False

        async def close_server_link() -> None:
            # This tool opens a new STAR connection for the script. Close the
            # server's first (no motion), so 2 drivers never share the USB link. A
            # chatterbox deck holds no STAR link.
            nonlocal closed_link
            if LAB.backend == "star" and LAB.lh is not None:
                await LAB._teardown()
                closed_link = True

        result = await _run_pcr_enrichment_round1(
            backend=backend,
            mode=mode,
            return_tips=return_tips,
            tip_col=tip_col,
            confirm=confirm,
            before_connect=close_server_link,
        )
        if closed_link:
            result.setdefault("notes", []).append(
                "dropped this server's own STAR deck first and closed its link if it was open "
                "(no motion), so only 1 driver used the USB. The other liquid-handling tools "
                "now stay blocked until a person clears the deck and approves plr_setup_deck "
                "with home=true: ask the operator, and do not set home=true yourself."
            )
        return result

    return cast(
        schemas.PcrEnrichmentRound1Result,
        await _recorded("plr_run_pcr_enrichment_round1", arguments, run, action_id=action_id),
    )


@mcp.tool(
    name="plr_expert_call",
    annotations=ToolAnnotations(
        title="Expert call",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=False,
    ),
)
async def expert_call(
    step: Annotated[
        Literal["open", "decide", "check"],
        Field(
            description="open: put the call's rule in the run record before any plate is "
            "judged. decide: judge a plate made at the first dose range (a first plate, or the "
            "repeat that decide asked for); needs read. check: judge the second plate; needs "
            "read and decision_id."
        ),
    ],
    call: Annotated[
        Literal["second_plate"],
        Field(description="Which written call to make. Only second_plate exists."),
    ] = "second_plate",
    read: Annotated[
        Optional[str],
        Field(
            pattern=READ_PATTERN,
            description="decide and check: the file name of a plate read in "
            "<PLR_MCP_RUN_DIR>/reads/, a JSON object with assay, plate, simulated (must be "
            "true) and signal (384 numbers, A1 to P24). A person or a reader puts it there; "
            "plr_read_plate does not.",
        ),
    ] = None,
    decision_id: Annotated[
        Optional[str],
        Field(
            pattern=ID_PATTERN,
            description="check: the action_id of the decide step whose second plate this is.",
        ),
    ] = None,
    action_id: _STEP_ID = None,
) -> schemas.ExpertCallResult:
    """Make a scientist's written call on a plate, and record it. Moves nothing.

    The second_plate call is for dose-response plates with 1 peptide per row.
    After the controls, the duplicates and the fit pass, it drops a row whose
    fitted curve levels off below half the reference response, even if the row
    is still rising. Otherwise, if the fitted midpoint is above a third of the
    top dose, it does not report it: that row's doses move 64-fold higher, for 1
    second plate. (Below 3 times the lowest dose, they move 64-fold lower.)

    Use the steps in order. You must be able to open files in PLR_MCP_RUN_DIR:
    only the returned `file` holds the worklist.

    1. open records the rule, with the sha256 of its card and code, and copies
       the card, with its limits, into calls/. If the card or the code changes
       after that, decide and check refuse.
    2. decide returns decision. second_plate: follow the worklist in `file` (see
       below), then have plate next_plate read and use check. repeat_plate: the
       controls failed, so nothing on the plate counts; have plate next_plate
       made once at the same doses, and send its read to decide. (In a new run
       directory by then? Ask a person to copy both reads there. Decide the
       failed first plate, then the repeat you already have. Do not have it made
       again.) no_second_plate: report what this plate settled. person_decides:
       stop and tell the person. If the rule flags more rows than 1 rack of tips
       can serve (10 up or 6 down), it returns person_decides and no worklist.
    3. check returns outcome: settled, or person_decides if a row is unsettled.
       It refuses unless exactly the worklist ran. It takes the doses from those
       moves and from what the worklist says the wells held at the start.
       Nothing in the record shows that fill, or how the assay plate was made
       from the new doses, so the check cannot see a mistake there.

    decide and check refuse a plate whose signal goes the wrong way for its
    assay: it may be turned around, so ask for it to be checked and read again
    into a new file. Then send the step again. Do not abandon the run.

    The worklist: its load and to_assay_plate notes are for a person or a
    dispenser (in simulation there is nothing to load), so do not fill wells
    with these tools. Call plr_setup_deck with deck.arguments. Then make every
    call under moves, in order, each with its own action_id. Make no other deck
    setup or liquid-handling call (plr_run_pcr_enrichment_round1 counts as one).
    If a move is refused before it runs (plr_action_status says failed, executed
    no), correct it and send it again under the same action_id. But if it says
    the deck is not set up after any move has run, this is not the server that
    set up the deck (it may have restarted). Do not set up the deck or send any
    move: stop and tell the person.
    Send the setup and every move in 1 server session. If the server restarts
    after the first move and before the last, the series cannot be finished:
    stop and tell the person. (Before the first move, set up the deck again.)
    Each new series needs unused tips, a new plate, and a run directory with no
    liquid-handling calls yet.

    Report only what a completed decide or check returned in midpoints_nM,
    never a number from a file alone. check can return midpoints_nM even when
    its outcome is person_decides. Never report the first plate's midpoint for a
    row in move_up or move_down. Rows in person_looks or unsettled go to a
    person. Midpoints that a completed step returned still stand if a move puts
    the run on hold later. If chain_ok is false, report nothing from the record
    until a person has checked it. Except for a plate that may be turned around,
    if a step is
    refused because a person must check the plate, send nothing more. Never
    write a read yourself unless a person asks you to
    simulate one, and do not start another plate after check. Needs
    PLR_MCP_RUN_DIR. Simulation only: the limits are examples for a simulated
    screen, so it refuses on a hardware backend and for a read that is not
    marked simulated."""
    if RUNLOG is None:
        return {
            "ok": False,
            "call": call,
            "step": step,
            "simulated": LAB.simulate,
            "notes": [_NOT_RECORDING],
        }
    log = RUNLOG

    async def run(aid: Optional[str]) -> dict:
        if not LAB.simulate:
            raise CallRefused(
                f"this call is simulation only, and this server runs on {LAB.backend!r}"
            )
        return run_step(log, step, read, decision_id, aid or new_action_id())

    arguments = dict(call=call, step=step, read=read, decision_id=decision_id)
    with log.one_step():  # until the outcome line is written, so no step misses another
        reply = await _recorded("plr_expert_call", arguments, run, action_id=action_id, still=True)
    return cast(schemas.ExpertCallResult, reply)


@mcp.tool(
    name="plr_run_log",
    annotations=ToolAnnotations(
        title="Run log",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
async def run_log(
    last: Annotated[
        Optional[int],
        Field(ge=1, le=1000, description="Return only the last N lines; None returns all."),
    ] = None,
) -> schemas.RunLogResult:
    """Read the run record (PLR_MCP_RUN_DIR/run_record.jsonl): its lines, or the
    last N, plus whether the hash chain verifies and where it first breaks
    (first_break_seq, and first_break_line, the line number in the file). Lines
    that are not record lines (cut short by a crash, or edited) are skipped
    and listed in torn_lines; one that the next line does not seal, at the end
    or in the middle, breaks the chain. hold is true when the chain breaks, or
    a liquid-handling action in the record is uncertain or failed after it may
    have run (held_by lists them): then no state-changing call runs on this run
    directory. Reads only; writes nothing."""
    if RUNLOG is None:
        return {
            "ok": False,
            "recording": False,
            "simulated": LAB.simulate,
            "notes": [_NOT_RECORDING],
        }
    check = RUNLOG.check()
    lines = check.lines
    held = holding(lines, ignore=RUNLOG.in_flight) if check.chain_ok else []
    notes = []
    if not check.chain_ok:
        notes.append(broken_message(check, RUNLOG.run_dir))
    elif held:
        notes.append(hold_message(held, RUNLOG.run_dir))
    return {
        "ok": True,
        "recording": True,
        "path": RUNLOG.path,
        "run_id": RUNLOG.run_id,
        "session": RUNLOG.session,
        "count": len(lines),
        "lines": lines[-last:] if last else lines,
        "chain_ok": check.chain_ok,
        "first_break_seq": check.first_break_seq,
        "first_break_line": check.first_break_line,
        "break_reason": check.break_reason,
        "torn_lines": check.torn,
        "hold": not check.chain_ok or bool(held),
        "held_by": [v.action_id for v in held],
        "simulated": LAB.simulate,
        "notes": notes,
    }


@mcp.tool(
    name="plr_action_status",
    annotations=ToolAnnotations(
        title="Action status",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
async def action_status(
    action_id: Annotated[
        str, Field(pattern=ID_PATTERN, description="The action_id to look up in the run record.")
    ],
) -> schemas.ActionStatusResult:
    """What the run record holds for 1 action_id: not_seen, completed, failed,
    or uncertain (an intent line with no outcome line: it may have dispensed).
    Also returns the commands the instrument adapter in THIS server process
    handled for it (device_record: not_sent when PyLabRobot refused it before
    the backend, sent, acknowledged). That log is in memory only, so after a
    server restart it is empty and cannot confirm or rule out an earlier
    dispense. hold is true when a person must check before the run goes on:
    this action is uncertain or failed after it may have run (never an expert
    call step, which moves nothing), another liquid-handling action holds the
    run directory (held_by), or the record's hash chain does not verify
    (chain_ok false). may_run is true
    only when a call with this action_id would run now. tool, arguments, result
    and recorded_by all describe its last attempt. recorded_by names the run,
    session and time of that attempt's outcome line (the same line a replay
    returns), or of its intent line when it has no outcome. Reads only."""
    if RUNLOG is None:
        return {
            "ok": False,
            "recording": False,
            "simulated": LAB.simulate,
            "notes": [_NOT_RECORDING],
        }
    check = RUNLOG.check()
    view = action_view(check.lines, action_id)
    running_here = action_id in RUNLOG.in_flight
    held_by = [
        v.action_id
        for v in (holding(check.lines, ignore=RUNLOG.in_flight) if check.chain_ok else [])
        if v.action_id != action_id
    ]
    hold = (view.holds and not running_here) or bool(held_by) or not check.chain_ok
    device = LAB.device_record(action_id)
    notes = [
        {
            "not_seen": "No line for this action_id; a call with it would run unless the run "
            "is on hold.",
            "completed": "Completed. A call with this action_id returns the recorded result "
            "with replayed=true and does not run again.",
            "failed": "Failed before any command reached the instrument; it may run again."
            if view.executed == "no"
            else "Failed after commands may have reached the instrument. Hold for a person.",
            "uncertain": "This server is running it now; ask again when the call returns."
            if running_here
            else "An intent line has no outcome line: the step may still be running in another "
            "server process, or its server stopped. Not run again. It moves nothing, so it does "
            "not hold the run: use a new action_id."
            if view.moves_nothing
            else "An intent line has no outcome line: the call may still be running in "
            "another server process, or it may have dispensed and its result was never "
            "recorded. Not run again. Ask again; while it stays uncertain, hold the run for a "
            "person.",
        }[view.state]
    ]
    if not check.chain_ok:
        notes.append(broken_message(check, RUNLOG.run_dir))
    elif held_by:
        held_views = [action_view(check.lines, a) for a in held_by]
        notes.append(hold_message(held_views, RUNLOG.run_dir))
    if device:
        sent = sum(1 for e in device if e["state"] != "not_sent")
        acked = sum(1 for e in device if e["state"] == "acknowledged")
        device_note = (
            f"The adapter in this server process sent {sent} commands to the backend for "
            f"this action_id; {acked} were acknowledged."
        )
        if sent < len(device):
            device_note += (
                f" {len(device) - sent} more never reached the backend (state not_sent: "
                "PyLabRobot refused them first)."
            )
    else:
        device_note = (
            "The adapter in this server process has no command for this action_id. It keeps "
            "commands in memory only, so after a restart it cannot confirm or rule out an "
            "earlier dispense."
        )
    call = view.intents[-1] if view.intents else {}
    # An attempt with no outcome must not show an earlier attempt's result or session.
    last = {} if view.state == "uncertain" else view.last_outcome or {}
    by = last or call
    return {
        "ok": True,
        "recording": True,
        "action_id": action_id,
        "state": view.state,
        "executed": view.executed,
        "may_run": view.may_run and not hold and not running_here,
        "hold": hold,
        "held_by": held_by,
        "chain_ok": check.chain_ok,
        "possible_executions": view.possible_executions,
        "intent_seqs": [i.get("seq") for i in view.intents],
        "outcome_seqs": [o.get("seq") for o in view.outcomes],
        "tool": call.get("tool"),
        "arguments": call.get("arguments"),
        "result": last.get("result"),
        "recorded_by": {k: by.get(k) for k in ("run_id", "session", "time")} if by else None,
        "device_record": device,
        "simulated": LAB.simulate,
        "notes": [notes[0], device_note, *notes[1:]],
    }


def _protocol_stdout() -> "anyio.AsyncFile[str]":
    """Keep the process stdout for MCP messages only.

    The chatterbox backends print each action they simulate, and over stdio
    those prints would land in the protocol stream and break the session. So
    keep a private copy of file descriptor 1 for the transport, then point
    descriptor 1 and sys.stdout at stderr: every print and every other write
    to stdout lands on stderr from here on.
    """
    sys.stdout.flush()
    protocol_fd = os.dup(1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    return anyio.wrap_file(io.TextIOWrapper(os.fdopen(protocol_fd, "wb"), encoding="utf-8"))


async def _run_stdio(protocol_out: "anyio.AsyncFile[str]") -> None:
    async with stdio_server(stdout=protocol_out) as (read_stream, write_stream):
        await mcp._mcp_server.run(
            read_stream, write_stream, mcp._mcp_server.create_initialization_options()
        )


def main() -> None:
    anyio.run(_run_stdio, _protocol_stdout())


if __name__ == "__main__":
    main()
