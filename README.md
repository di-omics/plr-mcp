# plr-mcp

[![CI](https://github.com/di-omics/plr-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/di-omics/plr-mcp/actions/workflows/ci.yml)

An [MCP](https://modelcontextprotocol.io) server for
[PyLabRobot](https://github.com/PyLabRobot/pylabrobot), so any MCP client
(Claude Code, Claude Desktop or your own agent) can set up a deck, pick up
tips, aspirate, dispense, read a plate and control a thermocycler or
heater-shaker by calling 16 tools instead of writing PyLabRobot code. It is an
independent project, not part of PyLabRobot.

Beyond wrapping PyLabRobot, it adds 2 things:

- **A retry with the same `action_id` runs at most once.** With a run record on
  (`PLR_MCP_RUN_DIR`), give each liquid-handling call an `action_id` and reuse
  it if you retry. A completed ID is replayed from the record and moves
  nothing. An ID with an intent line but no outcome line (for example, the
  server stopped before it recorded the outcome) puts the whole run on hold: no
  state-changing call runs, under any ID, until a person checks the plate and
  starts a new run directory. The record is append-only and hash-chained
  ([details](#run-record-and-action-ids)).
- **Expert calls.** A scientist's rule, written so an agent can apply it: fit
  each dose-response curve, and when its midpoint sits too close to the edge
  of the doses to trust (above a third of the top dose, or below 3 times the
  lowest dose), do not report it: move that row's doses 64-fold and run 1
  second plate. The rule, every move and the check share 1 hash-chained record
  ([details](#expert-call-when-is-a-second-plate-worth-running)).

| What | Status |
|---|---|
| Liquid handling, reader, thermocycler, heater-shaker, run record and expert call, in simulation (PyLabRobot's chatterbox backends and a simulated assay) | tested in CI on Python 3.10 to 3.13 |
| Liquid handler on a real STAR | written for PyLabRobot 0.2.1; not yet run on an instrument ([bring-up guide](docs/hardware-bringup.md)) |
| Liquid handler on an OT-2 or EVO | the PyLabRobot backend is built, but no tool loads its labware yet, so the liquid-handling tools refuse; no instrument run reported |
| Plate reader, thermocycler and heater-shaker on hardware | simulation only; wire your own backend in `plr_mcp/lab.py` |
| An AI agent choosing the calls, the expert call included | no agent run reported; both demos run plain code over MCP |

## See it work (no hardware)

With [uv](https://docs.astral.sh/uv/) installed, each command takes under a
minute:

```bash
git clone https://github.com/di-omics/plr-mcp.git && cd plr-mcp
uv run plr-mcp-slice          # a request to a run record over MCP, then a lost reply that holds the run
uv run plr-mcp-second-plate   # the second-plate call on 2 simulated plates
```

In `plr-mcp-slice`, an MCP client starts `plr-mcp` over stdio, sets up the
deck and sends 1 transfer with an `action_id`, in 2 cases. In the second, the
server exits after the transfer runs and before it replies. A fresh server on
the same run directory finds an intent line with no outcome line, holds the
run for a person, and refuses to send the move again:

```
step 3 plr_transfer A1:H1 -> A12:H12, 50 uL per well, action_id as planned
  ack UNKNOWN, no reply (Connection closed): keep the action_id, no retry
plr_action_status: uncertain (intent seq 3, outcome seq none), hold true
replay check, same action_id: ack no, server refused: "... Not executed again."
final status: ON_HOLD
```

## Install

```bash
git clone https://github.com/di-omics/plr-mcp.git
cd plr-mcp
pip install -e .
```

This pulls in `mcp` and `pylabrobot`. It was written and tested against
PyLabRobot 0.2.1; CI installs the newest 0.2.x that `pyproject.toml` allows
(`pylabrobot>=0.2.1,<0.3`).

## Check the install (no hardware)

```bash
python examples/smoke_test.py
```

It calls the `Lab` methods behind the tools directly (no MCP session) on the
chatterbox backends and prints `ALL OK` when every call returns. The 2
`uv run` commands above go through the MCP server itself.

## Run the server

```bash
plr-mcp                                                 # chatterbox simulation; waits silently for an MCP client on stdin
PLR_MCP_RUN_DIR=runs/me plr-mcp                         # same, with a run record, so action_id is checked
PLR_MCP_BACKEND=star PLR_MCP_RUN_DIR=runs/star plr-mcp  # a real STAR; not yet run on one: read docs/hardware-bringup.md first
```

Without `PLR_MCP_RUN_DIR` the server keeps no run record: an `action_id` is
not checked, and a retried move runs again.

Over stdio, the server's stdout carries MCP messages only. PyLabRobot's
printout (the chatterbox backends print each action they simulate) goes to
stderr.

## Connect a client

Claude Code reads the safety rules in [`CLAUDE.md`](CLAUDE.md) when it is
opened in this repo. The server also sends a short version of them as its MCP
`instructions`: call `plr_setup_deck` before any liquid-handling tool (on a
STAR, `plr_connect_check` works only before it), never report a `simulated` value
as a measurement, give every liquid-handling call (the PCR protocol run
included) its own `action_id`, never resend an uncertain move under a new ID,
stop when the run is on hold, and never set `home=true` or `confirm=true`
unless the operator asks. Not every
client shows server instructions to its model, so give your own agent the
rules in `CLAUDE.md` too.

### Claude Code

This repo ships a project-scoped [`.mcp.json`](.mcp.json). It starts the
`plr-mcp` command, so `plr-mcp` must be on the PATH that Claude Code sees: run
`pip install -e .` in that environment, or start Claude Code from a shell where
this repo's `.venv` is activated (the one `uv run` made). Then open the repo in
Claude Code and approve the **`plr`** server when prompted (check `/mcp` or
`claude mcp list`). It starts on the `chatterbox` backend. Tools appear
prefixed `plr_` (for example `plr_aspirate`). `.mcp.json` also sets
`PLR_MCP_RUN_DIR=runs/agent`, a path relative to the directory the server
starts in, so a session started from the repository root writes its run record
to the git-ignored `runs/agent/`. Every such session shares that record, its
action IDs and its hold. To go on after a hold, a person checks the plate,
moves `runs/agent/` aside (for example to `runs/agent-held-<date>/`), and
restarts the `plr` server (reconnect it from `/mcp`, or start a new session);
the server then starts a new, empty `runs/agent/`, which knows none of the old
action IDs.

To register it yourself instead, pin the backend and set `PLR_MCP_RUN_DIR`
(without it, `action_id` is not checked):

```bash
claude mcp add --transport stdio plr --env PLR_MCP_BACKEND=chatterbox PLR_MCP_RUN_DIR="$HOME/plr-runs/agent" -- plr-mcp
```

Or, with no clone, straight from the repository with
[uv](https://docs.astral.sh/uv/):

```bash
claude mcp add --transport stdio plr --env PLR_MCP_BACKEND=chatterbox PLR_MCP_RUN_DIR="$HOME/plr-runs/agent" -- uvx --from git+https://github.com/di-omics/plr-mcp plr-mcp
```

The first command needs `plr-mcp` on PATH (`pip install -e .`); otherwise use
the absolute path from `which plr-mcp`, or `-- python -m plr_mcp.server`. The
second needs only uv and git.

### Claude Desktop

Add this to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "plr": {
      "command": "plr-mcp",
      "env": {
        "PLR_MCP_BACKEND": "chatterbox",
        "PLR_MCP_RUN_DIR": "/absolute/path/to/plr-runs/desktop"
      }
    }
  }
}
```

Use an absolute path for `PLR_MCP_RUN_DIR`: Claude Desktop does not start the
server in your project folder. If `plr-mcp` is not on the client's PATH, use
the absolute path to the console script (`which plr-mcp`) as `command`, or run
it as `python -m plr_mcp.server`.

## Tools

Every tool is registered under a `plr_` prefix so it stays unambiguous when this
server is loaded next to others.

| Tool            | What it does |
|-----------------|--------------|
| `plr_connect_check` | Pre-flight for a real STAR: open the link, ask the firmware whether it is initialized and which channels hold tips, report the PyLabRobot version, close. Built to make no motion; not yet run on an instrument. Use it first, before `plr_setup_deck`: after that, on `star`, it opens no link, changes nothing and returns `ok: false` with a note. See the [hardware bring-up guide](docs/hardware-bringup.md). |
| `plr_setup_deck`    | Build the liquid handler for the server's backend and, on `chatterbox` and `star`, place a tip rack and a 96-well plate. Call this before any liquid-handling tool. `home=true` homes a real STAR (motion; the deck must be clear). |
| `plr_deck_state`    | List the resources on the deck and the run mode. |
| `plr_pick_up_tips`  | Pick up tips from the tip rack for a well range (for example `A1:H1`). |
| `plr_drop_tips`     | Put tips back in the rack at a well range. There is no discard-to-waste tool yet. |
| `plr_aspirate`      | Aspirate a volume from each plate well in a range. |
| `plr_dispense`      | Dispense a volume into each plate well in a range. |
| `plr_transfer`      | 1 head pass of up to 8 wells: pick up tips, aspirate, dispense, put the tips back in their rack spots. Without `tips`, every call uses rack column 1 (A1 down), so 2 default calls reuse the same tips: pass `tips` (for example `A2:H2`) to take fresh ones. |
| `plr_read_plate`    | Read absorbance, fluorescence, or luminescence. In simulation the chatterbox reader returns 8 rows of 12 zeros for every read, and it holds a plate of its own, not the deck plate, so a read says nothing about the wells you filled (`n_reads` counts the rows). |
| `plr_thermocycler`  | Set block or lid temperature, open or close the lid, deactivate, status. |
| `plr_heater_shaker` | Set temperature, shake, stop, deactivate, status. |
| `plr_expert_call`   | Make a scientist's written call on a plate and record it. Moves nothing; simulated reads only. See [below](#expert-call-when-is-a-second-plate-worth-running). |
| `plr_run_log`       | Read the run record: its lines (or the last N), whether the hash chain verifies, and where it first breaks. Read-only. |
| `plr_action_status` | What the run record holds for 1 `action_id` (`not_seen`, `completed`, `failed`, or `uncertain`), plus the commands the adapter in this server process handled for it (`not_sent`, `sent`, `acknowledged`). Read-only. |
| `plr_run_pcr_enrichment_round1` | Run a protocol script you supply; it is not in this repo, so without your copy the tool returns an error. On `star`, both modes need `confirm=true` and move the arm. It takes an `action_id` like a liquid-handling tool. See [Wrapping your own protocol script](#wrapping-your-own-protocol-script). |
| `plr_generate_analysis_pipeline` | Write 2 template scripts for a single-cell RNA-seq analysis, with empty hooks for your own tools. Not a PyLabRobot call; moves nothing. |

Well ranges use PyLabRobot syntax: a single well `A1`, a column `A1:H1`, or a
partial column `A1:D1`.

What the liquid-handling tools control today: the wells and a volume, on 1
tip rack and 1 plate, so every aspirate, dispense and transfer stays within
that plate (there is no reservoir, second plate or plate move yet). Heights,
liquid-level detection, flow rates and blowout are PyLabRobot's defaults, and
a mix is repeated `plr_aspirate` and `plr_dispense` calls. The simulator
refuses a well that does not exist, an aspirate with no tip and a second tip
on a channel. PyLabRobot's volume tracking is off, so it also accepts
aspirating from a well nothing filled and putting 900 uL into a 360 uL well:
`ok: true` in simulation does not mean a protocol fits the plate.
`plr_thermocycler` sets block and lid temperatures and opens or closes the
lid; it runs no cycling program.

### Tool semantics

Beyond names, the tools carry machine-readable metadata so an agent can use them
safely:

- **Annotations.** Each tool advertises MCP hints (`readOnlyHint`,
  `destructiveHint`, `idempotentHint`, `openWorldHint`). Probes like
  `plr_connect_check`, `plr_deck_state`, `plr_read_plate`, `plr_run_log` and
  `plr_action_status` are read-only. `plr_setup_deck` (it can home the arm),
  the liquid-handling tools, `plr_thermocycler`, `plr_heater_shaker`,
  `plr_run_pcr_enrichment_round1` and `plr_generate_analysis_pipeline` (it
  overwrites files) are marked destructive, so a client can warn before
  anything moves on real hardware.
- **Backend fixed at start.** A tool call may name only the server's own
  backend or `chatterbox`; any other is refused before anything connects (see
  [Backends](#backends)).
- **`simulated` flag.** Every instrument result includes `simulated`. `true`
  means the numbers came from a chatterbox backend with no instrument
  attached; never read a `simulated: true` value as a real measurement.
- **Structured output.** Tools declare an output schema and return
  `structuredContent`, so clients parse results against a named shape instead
  of an opaque object (the package pins `mcp>=1.22,<2`).
- **Errors.** Invalid arguments and unmet preconditions (unknown backend, bad
  well range, moving before `plr_setup_deck`/home) are raised as tool errors.
  Expected operational states a correct call can still hit come back as a
  normal result with a `notes` list to act on: `ok: false` for a missing vendor
  extra, a human-gated real run awaiting `confirm=true`, or a
  `plr_connect_check` that cannot reach the instrument or comes after
  `plr_setup_deck` on `star`, and `ok: true` with
  `connected: false` when `plr_setup_deck` cannot reach the hardware.
- **Identity and rules.** The server introduces itself as `plr-mcp` with its
  own version, and sends the rules under [Connect a client](#connect-a-client)
  as its MCP `instructions`.

### Run record and action IDs

Set `PLR_MCP_RUN_DIR` and every state-changing call writes an intent line
before it runs and an outcome line after, to a hash-chained
`run_record.jsonl`. The 5 liquid-handling tools (`plr_transfer`,
`plr_aspirate`, `plr_dispense`, `plr_pick_up_tips`, `plr_drop_tips`),
`plr_run_pcr_enrichment_round1` (its script moves liquid too) and
`plr_expert_call` take an optional `action_id`. A liquid-handling call (the
PCR protocol run included) with an `action_id` follows these rules
(`plr_action_status` shows the state):

| State in the record | A call with the same `action_id` | Effect on the run directory |
|---|---|---|
| `not_seen` | runs, unless the run directory is on hold | none |
| `completed` | returns the recorded result with `replayed: true`; nothing moves | none |
| `failed`, `executed: no` | may run again, unless the run directory is on hold | none |
| `failed`, `executed: maybe` | refused | on hold until a person checks |
| `uncertain` (an intent line, no outcome line) | refused | on hold until a person checks |

The same `action_id` with other arguments is refused unless its last attempt
failed with `executed: no`. On hold, every state-changing call is refused,
under any `action_id`, so the same move cannot be sent again under a new ID; a
completed ID still replays, and the read-only tools still work. A hash chain
that does not verify also holds the run, and then even a completed ID is
refused. No tool clears a hold: after
a person checks the plate, they point `PLR_MCP_RUN_DIR` at a new folder (or
move the old one aside) and restart the server. Without `PLR_MCP_RUN_DIR`,
nothing is written and `action_id` is not checked.

[docs/run-record.md](docs/run-record.md) has every field of a line, the full
rules, what the hash chain does and does not catch, and the simulated faults
the demos use.

## Backends

Pick the liquid-handling backend with `PLR_MCP_BACKEND`. It is fixed when the
server starts: a `plr_setup_deck` call (and the `backend` argument of
`plr_run_pcr_enrichment_round1`) may name only that backend or `chatterbox`.
Any other value is refused with an error and nothing connects, so an agent
cannot move a simulation server onto hardware. The OT-2 address is fixed the
same way: on an `ot2` server, `plr_setup_deck` accepts no `host` but the
server's `PLR_MCP_OT2_HOST`. To change hardware, restart the server with a
different `PLR_MCP_BACKEND` or `PLR_MCP_OT2_HOST`. An older variable,
`PLR_MCP_SIMULATE=0` (or `false`, `no`, `off`), still selects `star`, but only
when `PLR_MCP_BACKEND` is not set. `plr_connect_check`, called before
`plr_setup_deck`, reports the backend in use.

| Backend      | PyLabRobot backend       | Deck        | Runs with no hardware |
|--------------|--------------------------|-------------|-----------------------|
| `chatterbox` | `LiquidHandlerChatterboxBackend` | STARLet | yes (default) |
| `star`       | `STARBackend` (liquid handler)    | STARLet | no |
| `ot2`        | `OpentronsOT2Backend` (needs `host`) | OTDeck | no |
| `evo`        | `EVOBackend` (Tecan Freedom EVO) | EVO150  | no |

Only `chatterbox` runs with no instrument. The other 3 construct the real
PyLabRobot backend (correct API for 0.2.1). `star` connects without motion;
`ot2` and `evo` connect only with `home=true`, which homes them. If no
instrument is reachable, `plr_setup_deck` says so in `notes`, with
`connected: false`; if a vendor extra such as `pylabrobot[opentrons]` is not
installed, it returns `ok: false`. Neither crashes the server.
The tip rack and plate load only on `chatterbox` and `star`. `ot2` and `evo`
use vendor-specific labware that no tool loads yet, so their liquid-handling
tools refuse until you add it in `plr_mcp/lab.py`.

**Driving a real STAR moves a physical arm.** `plr_setup_deck(home=true)`
homes the channels and iSWAP. The `star` backend defaults to a zero-motion
connect and blocks every liquid-handling tool until you home on a clear deck.
Follow the [hardware bring-up guide](docs/hardware-bringup.md) for the first
run.

`confirm=true` (on `plr_run_pcr_enrichment_round1`) and `home=true` (on
`plr_setup_deck`) are tool arguments. They stop a move that nobody asked for,
but an agent can pass them, so the human gate is the approval prompt in the MCP
client. Both tools are marked destructive (`destructiveHint`) so the client can
ask a person first: keep them off the client's always-allow list.
[`CLAUDE.md`](CLAUDE.md) and the server's instructions also tell an agent not
to set either argument on the operator's behalf.

For `ot2`, pass the robot IP:

```bash
PLR_MCP_BACKEND=ot2 PLR_MCP_OT2_HOST=169.254.1.1 PLR_MCP_RUN_DIR=runs/ot2 plr-mcp
```

The non-liquid-handling instruments (plate reader, thermocycler, heater-shaker)
run on chatterbox simulation and expose real hardware backends as clearly
marked extension points in `plr_mcp/lab.py` (the `_ensure_*` methods). Wire in
your own (for example an Inheco ODTC thermocycler or a BioTek reader) and
validate on your deck before trusting a run.

## Runnable slice: from a request to a run record

`uv run plr-mcp-slice` (under [See it work](#see-it-work-no-hardware)) takes a
scientist's request, "Can we run the liquid-handling check before today's
plates?", to a run record over MCP on the chatterbox backend, in 2 cases: a
transfer that completes with its volume QC still pending, and a transfer whose
reply is lost, which a fresh server puts on hold. The request and the Slack
and Drive excerpts it draws on are fictional fixtures, and the plan is written
by hand and checked by code (no LLM). [docs/slice.md](docs/slice.md) has the
steps, the flags, and what is live, simulated, a fixture or proposed.

## Expert call: when is a second plate worth running?

An expert call is a scientist's judgement written so that an agent can act on
it. This one is for dose-response plates. A peptide's midpoint (EC50) is the
dose that gives half of its curve's full height. Responses are scaled so that
vehicle is 0 and the reference agonist is 1. The call has 4 parts. They go in
the run record before any plate is judged, with the sha256 of
[their card](plr_mcp/expert/second_plate.json) and of the code that applies it:

| Part | The second-plate call |
|------|-----------------------|
| **Saw** | The curve is still rising at its top dose, so the plate cannot show where it levels off. |
| **Rule** | Fit the curve. If it levels off below half the reference response, drop it. If not, and the midpoint is above a third of the top dose, do not report it: move that peptide's 10 doses 64-fold higher and run 1 second plate. If it is below 3 times the lowest dose, move them 64-fold lower. |
| **Action** | Make the new 4-fold series on the liquid handler, with a new tip and a mix at every step. Then run the assay and read the second plate. |
| **Check** | Report the midpoint only if the second plate's controls pass, the duplicates agree, the curve fits and levels off at half the reference response or more, and the midpoint sits inside the doses that were made. |

```bash
uv run plr-mcp-second-plate
```

This takes under a minute and runs 2 simulated plates over MCP. Add
`--lose-reply` to lose the reply to a move, or `--assay camp --plate 8` to pick
a plate.

![Row J in the simulated assay. On plate 1 the response is still rising at the 100 nM top dose, so no midpoint is reported. On plate 31, with doses 64-fold higher, the curve levels off and the midpoint is 54.7 nM.](docs/second_plate.svg)

- **Plate 1: a curve is still rising.** Row J's response reaches 0.49 at 100 nM
  and is still climbing. The fit says 48 nM, but that is not reported: with no
  top to the curve, plate 1 cannot show whether 48 nM is right (here it
  happens to be; the hidden value is 46.5 nM). The rule also flags row P,
  which reaches only 0.07 at 100 nM: the rule goes by the fitted midpoint, and
  the fit puts it past the top dose, so flat rows get a second series too (12
  of the 37 flagged IP-1 rows have a hidden response under 0.1). Both rows
  move to a 6.4 uM top dose, which starts 3 wells earlier in the same 4-fold
  series. Through the MCP server, 180 liquid-handling moves make both series.
  On the second plate, **row J levels off with a midpoint of 54.7 nM**,
  1.17-fold from the hidden value. Row P stays under half the reference
  response, so it is dropped.
- **Plate 21: the controls fail.** Nothing on it counts: no midpoint is
  reported, no doses move and no liquid is sent. The plate is repeated once, at
  the same doses.
- **A lost reply (`--lose-reply`).** The run goes on hold, the check is refused
  and no second-plate midpoint is reported. The 10 midpoints that `decide`
  returned for plate 1 still stand.

**The check compares the run record with the plan, move by move.** The rule
goes in the record first, then the decision, then the moves, each with its own
`action_id`. The check refuses unless exactly the planned moves ran, in 1
server session. Then it replays those recorded moves on the planned starting
wells to work out the doses. The rule, the decision, the moves and the check are
in 1 hash chain, in the order they happened.

**What the check cannot see:** nothing records how the wells were loaded or how
the assay plate was made from the new doses, and nothing measures a volume. A
mistake there can end in a wrong midpoint
([limits](docs/expert-calls.md#limits)).

**A step also refuses:**

- a plate whose signal goes the wrong way, because it may have been turned
  around in the reader (its controls would still pass);
- a new series in a run directory that already has liquid-handling calls, so it
  may have used tips or wells;
- moves made on another server's deck;
- a card or code that changed after the run was opened.

**Was the second plate worth it?** In the simulated screen (3 assays, 90 first
plates, 81 with passing controls), the rule flags 95 rows on 51 plates. A
midpoint is right if it is within 2-fold of the simulator's hidden value:

| What you do with the 95 flagged rows | Second plates | Midpoints reported | Right | Wrong |
|---|---|---|---|---|
| Move the doses 64-fold and run a second plate (the rule) | 51 | 67 | 67 | 0 |
| Run a second plate at the same doses, judged by the rule | 51 | 18 | 18 | 0 |
| Run a second plate at the same doses, and report the fit if it is inside the doses | 51 | 53 | 48 | 5 |
| Run no second plate, and report the first fit if it is inside the doses | 0 | 62 | 53 | 9 |
| Run no second plate, and report every first fit | 0 | 95 | 64 | 31 |

The fair baseline is the 4th line, because few scientists report a midpoint
above their top dose. Against it, 51 second plates buy 14 more right
midpoints and remove 9 wrong ones. Of the 28 rows left without a midpoint, 14
stay under half the reference response, 13 are on second plates whose
controls failed, and 1 goes to a person. The 0 wrong is 1 draw of a model
that favors the fit: its curves have the S shape the fit assumes and start at
vehicle, so real curves will be harder ([limits](docs/expert-calls.md#limits)).
IP-1 alone (37 rows on 22 plates) gives 18 right and 0 wrong for the rule,
against 12 and 5 for the fair baseline;
[the full table](docs/expert-calls.md#was-the-second-plate-worth-it) splits
all 3 assays.

**That is 1 simulated screen.** Over 500 other random draws, 0.2% of the
midpoints the rule reports for moved rows are wrong. Fits inside the doses are
wrong 8.6% of the time with a second plate at the same doses, and 15.7% without
one. Every first fit is wrong 36.5% of the time. In all 500 draws, the rule
finds more right midpoints than the same doses (scored either way) and than the
first fit inside the doses. It also makes mistakes on first plates. In the
simulated screen above (draw 0, the numbers in `results/`), 5 of the 606
midpoints it reports there are wrong, and 32 of the 588 rows it drops respond
at least half as much as the reference.

[docs/expert-calls.md](docs/expert-calls.md) has the full rule, the read and
evidence files, every result, the limits, and how to write the next call.
**Everything here is simulated.** The limits are examples for this simulated
screen and have not been tested on real plates. The assay and its reader are a
model, not plr-mcp calls. Filling wells, incubation and moving plates are not
simulated. Plain code runs the steps, and no AI agent has been tested with the
tool.

## Wrapping your own protocol script

`plr_run_pcr_enrichment_round1` shows how to expose a protocol script that has
already run on your instrument without rewriting it. It loads
`01_pcr_enrichment_round1_mastermix_col1.py` from `PLR_MCP_STARLAB_DIR` and
calls that script's own `assign_deck` and, for `mode='pcr1-mm'`,
`transfer_pcr1_master_mix`. The script is not in this repo, so without your
own copy the tool returns an error. Volumes, geometry and tip logic stay in
the script, and before it connects, the wrapper refuses a transfer if the
script does not define that function and a positive `VOL_PCR1_MASTER_MIX`.

```bash
export PLR_MCP_STARLAB_DIR=/path/to/your/scripts
```

Go step by step: a clean `chatterbox` dry run, then `mode='deck'` on the
instrument, then the transfer with a person watching. On `star`, both
instrument steps need `confirm=true` and both move the arm: `mode='deck'`
moves no liquid, but connecting runs PyLabRobot's full STAR setup, which moves
the channels and the iSWAP (homing them if they need it), and every run ends
by parking the iSWAP (a cancelled call parks nothing and only closes its
link). The transfer runs in the same call, so its tips and labware must
already be in place. On `star` the tool, not the script, opens a new
connection to the STAR and hands it to the script's functions. Right before it
connects, once the script has loaded and passed its checks, the server drops
its own STAR deck and closes its link (no motion), so only 1 driver holds the
USB. That also ends the server's homed state: the other liquid-handling tools
stay blocked until a person clears the deck and approves `plr_setup_deck` with
`home=true` ([bring-up step 3](docs/hardware-bringup.md#3-clear-the-deck-then-home)).
Give each run its own `action_id`, as for a liquid-handling call: with a run
record, a run whose outcome was never recorded, or that failed once its
script was found, holds the run directory for a person.

## Layout

```
.mcp.json      Claude Code project-scoped registration (starts on chatterbox,
               records to runs/agent)
CLAUDE.md      guide Claude Code auto-loads (tools + safety rules)
plr_mcp/
  lab.py       stateful PyLabRobot wrapper (all the real calls live here)
  server.py    FastMCP server, 1 thin tool per Lab method
  schemas.py   TypedDict result shapes (the tools' output schemas)
  runlog.py    append-only, hash-chained run record and the action_id rules
  protocols.py wrapper that runs an operator's own protocol script
               (plr_run_pcr_enrichment_round1)
  analysis.py  single-cell RNA-seq pipeline generator
  slice/       the runnable slice: fixtures, retriever, saved plan, runner, CLI
  expert/      the second-plate call: its card, rule, dose series, simulated
               assay, comparison, figure and demo
results/       the second-plate comparison: every flagged row, the scores, the
               first-plate counts and 500 other random draws
docs/          hardware bring-up, the run record, the slice, expert calls and
               the second-plate figure
tests/
  test_lab.py              pytest suite, runs on chatterbox (no hardware)
  test_stdio_transport.py  stdio session: 8 transfers, no stray line on stdout
  test_server_identity.py  server name, version and instructions; which backend wins
  test_run_record.py       clean stdio, backend lock, run record, action_id rules
  test_slice.py            both slice cases end to end over stdio
  test_second_plate.py     the second-plate call, from the simulated assay to the demo
  data/                    values from the author's JavaScript simulation, which
                           the simulated assay (its Python port) must match
examples/
  smoke_test.py end-to-end run with no hardware
evals/
  plr_mcp_eval.xml  10 questions about the server's defaults and tool schemas,
                    answerable on chatterbox
```

## Development

```bash
pip install -e '.[dev]'
ruff check plr_mcp tests        # lint
ruff format --check plr_mcp tests
mypy plr_mcp --check-untyped-defs
pytest -q
```

CI runs all 4 on Python 3.10 to 3.13 for every push to main and every pull
request.

## License

MIT
