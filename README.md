# plr-mcp

[![CI](https://github.com/di-omics/plr-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/di-omics/plr-mcp/actions/workflows/ci.yml)

A [Model Context Protocol](https://modelcontextprotocol.io) server for
[PyLabRobot](https://github.com/PyLabRobot/pylabrobot). It exposes a liquid
handler, a plate reader, a thermocycler, and a heater-shaker as MCP tools, so
any MCP client (Claude Desktop, Claude Code, or your own agent) can run
lab-automation steps by calling tools instead of writing PyLabRobot code.

It ships in **simulation mode** by default. Every tool runs end to end against
PyLabRobot's chatterbox backends with no instruments attached, so you can try
the whole thing on a laptop. Point it at real hardware by setting one
environment variable (see below). Nothing in this repo has been run on a
physical STAR; see the [hardware bring-up guide](docs/hardware-bringup.md).

Verified against PyLabRobot 0.2.1; CI installs the newest 0.2.x release that
`pyproject.toml` allows (`pylabrobot>=0.2.1,<0.3`).

## Why an MCP server (and not just tool-use)

Driving PyLabRobot from a Claude skill or direct tool-calls is tool-use inside
one agent. An MCP server is a standalone process that speaks the Model Context
Protocol over stdio, so *any* MCP client can discover and call these tools
without knowing anything about PyLabRobot. This repo is the server.

## Install

```bash
git clone https://github.com/di-omics/plr-mcp.git
cd plr-mcp
pip install -e .
```

This pulls in `mcp` and `pylabrobot`.

## Prove it works (no hardware)

```bash
python examples/smoke_test.py
```

It drives the deck, liquid-handling, plate-reader, thermocycler and
heater-shaker tools through the chatterbox backends and prints `ALL OK` when
the run succeeds.

## Run the server

```bash
plr-mcp                          # stdio transport, chatterbox simulation
PLR_MCP_RUN_DIR=runs/me plr-mcp  # same, and write a run record (see below)
PLR_MCP_BACKEND=star plr-mcp     # target a real liquid handler instead
```

Over stdio, the server's stdout carries MCP messages only. PyLabRobot's
printout (the chatterbox backends print each action they simulate) goes to
stderr.

## Tools

Every tool is registered under a `plr_` prefix so it stays unambiguous when this
server is loaded next to others.

| Tool            | What it does |
|-----------------|--------------|
| `plr_connect_check` | Zero-motion hardware pre-flight: open the link to a real instrument, read its identity, close. Does not move the arm. See the [hardware bring-up guide](docs/hardware-bringup.md). |
| `plr_setup_deck`    | Build the liquid handler for the server's backend and, for the liquid handler family, place a tip rack and a 96-well plate. Call this first. `home=true` homes a real STAR (motion; deck must be clear). |
| `plr_deck_state`    | List the resources on the deck and the run mode. |
| `plr_pick_up_tips`  | Pick up tips from the tip rack for a well range (for example `A1:H1`). |
| `plr_drop_tips`     | Return tips to the rack. |
| `plr_aspirate`      | Aspirate a volume from each plate well in a range. |
| `plr_dispense`      | Dispense a volume into each plate well in a range. |
| `plr_transfer`      | One head pass: pick up, aspirate, dispense, drop. |
| `plr_read_plate`    | Read absorbance, fluorescence, or luminescence. |
| `plr_thermocycler`  | Set block or lid temperature, open or close the lid, deactivate, status. |
| `plr_heater_shaker` | Set temperature, shake, stop, deactivate, status. |
| `plr_generate_analysis_pipeline` | Generate a tool-agnostic, UMI-aware single-cell RNA-seq workflow with runtime-configured hooks for optional demultiplexing, UMI preprocessing, alignment, counting, and downstream analysis. Hook implementations are not bundled. |
| `plr_run_pcr_enrichment_round1` | Run a validated PCR enrichment round 1 master-mix protocol by importing and executing the operator's existing starlab script (not a reimplementation). `chatterbox` dry-runs; `star` requires a server started with `PLR_MCP_BACKEND=star` and `confirm=true` (human-gated). See below. |
| `plr_expert_call`   | Make a scientist's written call on a plate and record it. Moves nothing; simulated reads only. See [below](#expert-call-when-is-a-second-plate-worth-running). |
| `plr_run_log`       | Read the run record: its lines (or the last N), whether the hash chain verifies, and where it first breaks. Read-only. |
| `plr_action_status` | What the run record holds for 1 `action_id` (`not_seen`, `completed`, `failed`, or `uncertain`), plus the commands the adapter in this server process handled for it (`not_sent`, `sent`, `acknowledged`). Read-only. |

Well ranges use PyLabRobot syntax: a single well `A1`, a column `A1:H1`, or a
partial column `A1:D1`.

### Run record and action IDs

Set `PLR_MCP_RUN_DIR` to a folder and every state-changing tool call that runs
writes 2 lines to `run_record.jsonl` there: an intent line before anything
executes and an outcome line after. Each line holds `seq`, `time` (UTC),
`run_id`, `session`, `action_id`, `tool`, `arguments`, `phase` (`intent` or
`outcome`), `status` (`started`, `completed`, `failed`), `executed` (`no`,
`yes`, `maybe`), a short `result`, `simulated`, `backend`, `versions`
(plr-mcp and PyLabRobot), `prev_hash`, and `hash` (sha256 over the line's
canonical JSON without `hash`). Every line is fsynced before the tool goes on
(on macOS with `F_FULLFSYNC`, which also flushes the drive's cache). A line
that is not JSON (cut short by a crash, or edited) is skipped when the record
is read, so reading never breaks. It passes the chain check only when the next
line seals it: a server that was still running its own action writes that
action's outcome line after the fragment, with the fragment's sha256 in its
`sealed` field. Any other such line breaks the chain, including one at the
end: a crash fragment and an edited last line (1 changed byte is enough) look
the same, and the record cannot show what the line said, so the run is held,
after a real crash too, until a person looks. `PLR_MCP_RUN_ID` names the run;
without it the server makes one up. The thermocycler and heater-shaker
`status` actions only read, so they write no line. When `PLR_MCP_RUN_DIR` is
not set, nothing is written and the tools run as before: their text results
are the same, and the structured results of state-changing tools also carry
`action_id`, `replayed` and `record_seqs` (and, for the liquid-handling tools
and `plr_expert_call`, `recorded_by`) as null.

The 5 liquid-handling tools (`plr_transfer`, `plr_aspirate`, `plr_dispense`,
`plr_pick_up_tips`, `plr_drop_tips`) and `plr_expert_call` take an optional
`action_id`. With a run record:

- an `action_id` that already completed is not run again; the recorded result
  comes back with `replayed: true` and `recorded_by` (the run, session and time
  of the recorded outcome);
- an `action_id` with an intent line and no outcome line is refused: the
  earlier attempt is still running in another server process, or it may have
  dispensed, so the run should be held for a person (an unfinished
  `plr_expert_call` step moves nothing, so it blocks only its own ID);
- an `action_id` whose outcome is `failed` with `executed: no` may run again;
- reusing an `action_id` for a different call is refused, unless its last
  attempt failed with `executed: no`;
- a call without an `action_id` is recorded under a generated one.

On a failure, `executed` comes from the adapter's device record: `no` when no
command reached the backend (PyLabRobot refused it first, for example a
channel with no tip), `maybe` when one did (for example the tips were picked
up and then the aspirate failed). `plr_expert_call` moves nothing, so there it
is always `no`.

The run directory is on hold while any liquid-handling action in the record
has an intent line and no outcome line (and is not running in this server),
or failed with `executed` `maybe` or `yes`. On hold, every state-changing call
is refused, whatever its `action_id`, so the same move cannot be sent again
under a new ID; a completed `action_id` still replays, and the read-only tools
(and the thermocycler and heater-shaker `status` actions) still work. The same
happens when the hash chain does not verify: an edited record no longer proves
that each action ran at most once, so the server fails closed. `plr_run_log`
and `plr_action_status` report `hold` and `held_by`, and the refusal names the
run directory. There is no tool to clear a hold yet. After a person checks the
plate, they move the run directory aside (or point `PLR_MCP_RUN_DIR` at a new
folder) and restart the server (in Claude Code, reconnect it from `/mcp` or
start a new session). The new record knows none of the old action IDs, so an
ID re-sent there runs again: never re-send an ID from the old record.

These rules read the record under a file lock (POSIX `flock`), so they hold
across a server restart and when 2 calls with the same `action_id` arrive
close together. Action IDs are shared by every session and restart on the
same run directory, so an ID must be unique to 1 move on 1 plate: reusing
yesterday's ID replays yesterday's result and moves nothing. A call that is
replayed, or that these rules refuse, writes no line, so the record shows how
many attempts of an action may have executed (at most 1). The chain catches edited, removed,
reordered or inserted lines, and lines made unreadable anywhere, but not whole
lines removed from the end, nor a record rewritten from some line to the end
with freshly computed hashes: the hashes use no secret key, and nothing outside
the run folder anchors the last line. Removing the last line of a held action
lifts its hold. The record is as durable as the operating system's full fsync
makes it.

`PLR_MCP_SIM_FAULT` is a simulation-only fault for demos and tests:
`lose_ack_after_execute` exits the server right after the first
liquid-handling tool call has run, with no outcome line and no reply;
`lose_ack_after_record` writes the outcome line first. Both act on the run
record. The server refuses to start with it on any backend other than
`chatterbox`, or without `PLR_MCP_RUN_DIR`.

## Runnable slice: from a request to a run record

1 command runs a scientist's request end to end on the chatterbox backend:

```bash
uv run plr-mcp-slice
```

It needs [uv](https://docs.astral.sh/uv/); the first run installs the package
and its dependencies into `.venv`. It writes into a fresh
`runs/slice-<UTC time>/` (git-ignored; each invocation creates its own, adding
`-2` and so on when 2 start in the same second) and exits 0 when both cases
behave as designed. The transcript wraps to the terminal width, from 60 to 100
columns; each case is about 60 lines at 80 or 100 columns.

The request "Can we run the liquid-handling check before today's plates?"
goes through:

1. **Context.** A keyword retriever (`plr_mcp/slice/retriever.py`) picks the
   fictional Slack and Drive excerpts that match the request and prints each in
   full with its source ID and date, marked FIXTURE.
2. **Readiness.** Over MCP, `plr_connect_check` reports the adapter's backend,
   channel count and simulated flag, with the adapter's note. On chatterbox
   that is the adapter's configured state, not a probe of an instrument.
   `plr_run_log` shows the record is on and empty; a case starts only on a
   record that is empty at this check (a check, not a lock). After setup, the
   transfer is sent only if `plr_deck_state` lists the tip rack and plate on
   the adapter's deck and the `plr_setup_deck` result puts them on rails 1
   and 10.
3. **Plan.** `plr_mcp.slice.planner.saved_plan` is a SAVED DETERMINISTIC PLAN
   with no LLM: a plan written by hand, checked against the retrieved sources
   and against readiness, then printed with the source ID for the method and
   for each constraint before anything runs. Its steps must be
   `plr_setup_deck`, `plr_deck_state` and `plr_transfer`, which the runner
   calls. The method, each constraint and the QC rule must cite exactly the
   sources their quotes come from; each quote must appear word for word, on
   word boundaries, in that source and in the text the scientist sees, and
   every number in that text must sit inside a quote. Every argument a step
   sends to a tool must appear in a source that step cites (`50 uL per well`,
   `A12:H12`, `tip column 1` for a full column only, `plate on rail 10`), and
   the method text must name each transfer argument the same way; an argument
   with no such check is refused. Words outside the quotes are not checked.
4. **MCP call.** The mcp SDK client starts the `plr-mcp` server over stdio with
   `PLR_MCP_BACKEND=chatterbox` and a run directory, and calls
   `plr_setup_deck`, `plr_deck_state`, and `plr_transfer` with an `action_id`.
5. **Adapter.** `Lab` drives PyLabRobot's chatterbox backend and logs each
   command in its device record: `sent` when it reaches the backend,
   `acknowledged` when the call returns, and `not_sent` when PyLabRobot
   refused it first.
6. **Run record.** The server writes `run_record.jsonl`; the client writes
   `run_summary.json` next to it (request, sources, plan, steps with
   acknowledged `yes`/`no`/`unknown` and record seq numbers, command completion,
   QC, final status, hold reason). Each server's stderr, which holds the
   simulator's printout, is kept as `server_N.stderr.log`.

The 2 cases use the same tool and adapter:

- **success**: the transfer is acknowledged and recorded. Command completion
  is kept apart from volume QC, and QC stays pending because nothing measured
  the volume. Final status: `COMPLETED_QC_PENDING`.
- **interrupted**: `PLR_MCP_SIM_FAULT=lose_ack_after_execute` makes the server
  exit right after the simulated transfer, with no reply. The client keeps the
  `action_id`, starts a fresh server on the same run directory, and asks
  `plr_action_status` and `plr_run_log`. The record has an intent line and no
  outcome line, and the restarted adapter has no record of the command, so the
  run goes ON HOLD with the reason. Replaying the same `action_id` is refused,
  and the record shows 1 intent line and no second execution.

The client sends that replay check only when the record says the server will
replay it (completed) or refuse it (it may have run). If the record has no
line for the `action_id`, the transfer never started: the case stops, says
nothing ran, and sends nothing. When the server answers a transfer with an
error, the client asks `plr_action_status` before it says what happened: with
`executed: no` nothing ran and the case stops; with `executed: maybe` commands
reached the instrument and the case goes on hold.

Flags: `--case success|interrupted|both`, `--run-dir DIR` (the folder that
holds the case folders; a relative path is taken from the folder that holds
`runs/`, the repository root in a checkout), and `--fault
lose_ack_after_record` for the interrupted case where the record alone is
enough to recover. Running the command again on the same folder does not
dispense: it finds each earlier run, checks it against the record over MCP,
and stops. A case folder that holds a run record but no `run_summary.json`
(for example a copied folder) is not started either: the runner stops before
any state-changing call, exits 1, and the server's hold would refuse a new
`action_id` on a held record anyway. A `--run-dir` that is itself a case
folder, or inside one, is refused (exit 2). Once the run has started, Ctrl-C
prints 1 line and exits 130.

```bash
uv run plr-mcp-slice --case interrupted --run-dir runs/slice-<UTC time>
```

What is live, what is a fixture, what is proposed:

| Part | Status |
|------|--------|
| MCP stdio session, tool calls, the server process and its restart | live |
| Instrument adapter (`Lab`) on PyLabRobot's chatterbox backend | live, simulated (no instrument) |
| Readiness from `plr_connect_check` | live, simulated: on chatterbox it is the adapter's configured state (8 channels), not a probe |
| Deck check from `plr_deck_state` after setup | live, simulated (the adapter's deck) |
| Run record, hash chain, `action_id` rules, hold and refusal | live |
| Lost acknowledgement | simulated fault (`PLR_MCP_SIM_FAULT`) |
| The request text, the Slack excerpts (`SLK-...`), the Drive excerpts (`DRV-...`) | fixtures, fictional |
| The plan | fixture: a saved plan written by hand, checked by code |
| Retriever | live code, searching only the fixtures |
| An LLM planner or agent that writes the plan | proposed |
| Real Slack and Drive connectors | proposed |
| A scientist's approval step before execution | proposed (in the demo, running the command is the go-ahead) |
| Independent volume QC (a reader read of the dispensed plate, liquid tracking) | proposed; QC stays pending |
| A device record that survives a restart (instrument trace or log) | proposed |
| A tool for a person to clear a hold, keeping the record and its action IDs | proposed; today a held run directory stays held, and work goes on in a new one that knows none of the old IDs |
| An anchor for the record's last line (a key, or a copy outside the run folder) | proposed; without it, whole lines removed from the end are not detected |
| Real hardware | not used; the slice runs only on chatterbox |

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
  and is still climbing. The fit says 48 nM, but that is not reported. The rule
  also flags row P, which is flat so far. Both rows move to a 6.4 uM top dose,
  which starts 3 wells earlier in the same 4-fold series. Through the MCP
  server, 180 liquid-handling moves make both series. On the second plate,
  **row J levels off with a midpoint of 54.7 nM** (the simulator's hidden value
  is 46.5 nM). Row P shows no response, so it is dropped.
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

**Was the second plate worth it?** Of 30 simulated IP-1 plates, 28 pass their
controls. On those, the rule flags 37 rows on 22 plates. A midpoint is right if
it is within 2-fold of the simulator's hidden value:

| What you do with the 37 flagged rows | Second plates | Midpoints reported | Right | Wrong |
|---|---|---|---|---|
| Move the doses 64-fold and run a second plate (the rule) | 22 | 18 | 18 | 0 |
| Run a second plate at the same doses, judged by the rule | 22 | 10 | 10 | 0 |
| Run a second plate at the same doses, and report the fit if it is inside the doses | 22 | 13 | 12 | 1 |
| Run no second plate, and report the first fit if it is inside the doses | 0 | 17 | 12 | 5 |
| Run no second plate, and report every first fit | 0 | 37 | 13 | 24 |

Moving the doses gives 18 of the 37 rows a midpoint. Of the rest, 12 were
correctly called no response (under half the reference response), and 7 were on
second plates whose controls failed.

The 2 "inside the doses" choices are the fair comparisons. They can report a
midpoint up to the 100 nM top dose. The rule stops at a third of it (33 nM), so
when it judges the same doses, it can report little. Reporting every first fit
gives the most wrong midpoints: of its 24 wrong ones, 19 are above the top
dose. Of those, 12 are flat rows, where a midpoint means little. Across all 3
simulated assays (95 rows), the rule gives 67 right and 0 wrong. Fits inside the
doses give 48 and 5 with a second plate at the same doses, and 53 and 9 without
one. Every first fit gives 64 and 31.

**That is 1 simulated screen.** Over 500 other random draws, 0.2% of the
midpoints the rule reports for moved rows are wrong. Fits inside the doses are
wrong 8.6% of the time with a second plate at the same doses, and 15.7% without
one. Every first fit is wrong 36.5% of the time. In all 500 draws, the rule
finds more right midpoints than the same doses (scored either way) and than the
first fit inside the doses. It also makes mistakes on first plates. In the
published screen, 5 of the 606 midpoints it reports there are wrong, and 32 of
the 588 rows it drops respond at least half as much as the reference.

[docs/expert-calls.md](docs/expert-calls.md) has the full rule, the read and
evidence files, every result, the limits, and how to write the next call.
**Everything here is simulated.** The limits are examples for this simulated
screen and have not been tested on real plates. The assay and its reader are a
model, not plr-mcp calls. Filling wells, incubation and moving plates are not
simulated. Plain code runs the steps, and no AI agent has been tested with the
tool.

### Tool semantics

Beyond names, the tools carry machine-readable metadata so an agent can use them
safely:

- **Annotations.** Each tool advertises MCP hints (`readOnlyHint`,
  `destructiveHint`, `idempotentHint`, `openWorldHint`). Probes like
  `plr_connect_check`, `plr_deck_state`, and `plr_read_plate` are read-only;
  `plr_setup_deck` (it can home the arm), the liquid-handling tools, `plr_thermocycler`,
  `plr_heater_shaker`, and `plr_run_pcr_enrichment_round1` are marked destructive, so a
  client can warn before anything moves on real hardware.
- **`simulated` flag.** Every result includes `simulated`. `true` means the
  numbers came from a chatterbox backend with no instrument attached; never read
  a `simulated: true` value as a real measurement.
- **Structured output.** Tools declare an output schema and return
  `structuredContent`, so clients parse results against a named shape instead of
  an opaque object (requires `mcp>=1.10`).
- **Errors.** Invalid arguments and unmet preconditions (unknown backend, bad
  well range, moving before `setup_deck`/home) are raised as tool errors.
  Expected operational states a correct call can still hit (hardware unreachable
  from this host, missing vendor extra, a human-gated real run awaiting
  `confirm=true`) come back as a normal result with `ok: false` and a `notes`
  list to act on.

## Connect a client

### Claude Code

This repo ships a project-scoped [`.mcp.json`](.mcp.json), so just open the repo
in Claude Code and approve the **`plr`** server when prompted (check `/mcp` or
`claude mcp list`). It starts on the `chatterbox` backend, and Claude Code loads
[`CLAUDE.md`](CLAUDE.md) for the tool catalog and safety rules. Tools appear
prefixed `plr_` (for example `plr_aspirate`). `.mcp.json` also sets
`PLR_MCP_RUN_DIR=runs/agent`, a path relative to the directory the server
starts in, so a session started from the repository root writes its run record
to the git-ignored `runs/agent/`. Every such session shares that record, its
action IDs and its hold. To go on after a hold, a person checks the plate,
moves `runs/agent/` aside (for example to `runs/agent-held-<date>/`), and
restarts the `plr` server (reconnect it from `/mcp`, or start a new session);
the server then starts a new, empty `runs/agent/`, which knows none of the old
action IDs.

Prefer to register it yourself instead:

```bash
claude mcp add --transport stdio plr -- plr-mcp
```

Either way, `plr-mcp` must be on PATH (`pip install -e .`); otherwise use the
absolute path from `which plr-mcp`, or `-- python -m plr_mcp.server`.

### Claude Desktop

Add this to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "plr": {
      "command": "plr-mcp"
    }
  }
}
```

If `plr-mcp` is not on the client's PATH, use the absolute path to the console
script (`which plr-mcp`) or run it as `python -m plr_mcp.server`.

## Backends

Pick the liquid-handling backend with `PLR_MCP_BACKEND`. It is fixed when the
server starts: a `setup_deck` call (and the `backend` argument of
`plr_run_pcr_enrichment_round1`) may name only that backend or `chatterbox`.
Any other value is refused with an error and nothing connects, so an agent
cannot move a simulation server onto hardware. The OT-2 address is fixed the
same way: on an `ot2` server, `setup_deck` accepts no `host` but the server's
`PLR_MCP_OT2_HOST`. To change hardware, restart the server with a different
`PLR_MCP_BACKEND` or `PLR_MCP_OT2_HOST`.

| Backend      | PyLabRobot backend       | Deck        | Runs with no hardware |
|--------------|--------------------------|-------------|-----------------------|
| `chatterbox` | `LiquidHandlerChatterboxBackend` | STARLet | yes (default) |
| `star`       | `STARBackend` (liquid handler)    | STARLet | no |
| `ot2`        | `OpentronsOT2Backend` (needs `host`) | OTDeck | no |
| `evo`        | `EVOBackend` (Tecan Freedom EVO) | EVO150  | no |

Only `chatterbox` runs with no instrument. The other three construct the real
PyLabRobot backend (correct API for 0.2.1) and attempt to connect; if no
instrument is reachable, or a vendor extra such as `pylabrobot[opentrons]` is
not installed, `setup_deck` reports that in `notes` instead of crashing. The
liquid handler tip and plate auto-load only for `chatterbox` and `star`; `ot2` and
`evo` use vendor-specific labware, so load your own.

**Driving a real STAR moves a physical arm.** `setup_deck(home=true)` homes the
channels and iSWAP. The `star` backend defaults to a zero-motion connect and
blocks every liquid-handling tool until you home on a clear deck. Follow the
[hardware bring-up guide](docs/hardware-bringup.md) for the first run.

For `ot2`, pass the robot IP:

```bash
PLR_MCP_BACKEND=ot2 PLR_MCP_OT2_HOST=169.254.1.1 plr-mcp
```

The non-liquid-handling instruments (plate reader, thermocycler, heater-shaker)
run on chatterbox simulation and expose real hardware backends as clearly
marked extension points in `plr_mcp/lab.py` (the `_ensure_*` methods). Wire in
your own (for example an Inheco ODTC thermocycler or a BioTek reader) and
validate on your deck before trusting a run.

## Running a validated protocol

`run_pcr_enrichment_round1` does not reimplement a protocol. It imports an existing,
hardware-validated starlab script from plr-tested (private) and calls its own functions. Liquid parameters,
geometry, and tip logic remain operator-owned in that external run card; the MCP
wrapper does not bundle them and fails closed when the transfer contract is
incomplete. Point it at your own copy of the scripts:

```bash
export PLR_MCP_STARLAB_DIR=/path/to/plr-tested/liquid-handler/starlab_live
```

On a real run, follow the same ladder the scripts require: a clean
`chatterbox` dry-run, then `mode='deck'` on the instrument (assignment only),
then the transfer with a person watching. The `star` backend refuses to run
without `confirm=true`, because a real run homes the arm and moves liquid.

`confirm=true` (on `plr_run_pcr_enrichment_round1`) and `home=true` (on
`plr_setup_deck`) are tool arguments. They stop a move that nobody asked for,
but an agent can pass them, so the human gate is the approval prompt in the MCP
client. Both tools are marked destructive (`destructiveHint`) so the client can
ask a person first: keep them off the client's always-allow list.
[`CLAUDE.md`](CLAUDE.md) also tells an agent not to set either argument on the
operator's behalf.

## Layout

```
.mcp.json      Claude Code project-scoped registration (starts on chatterbox,
               records to runs/agent)
CLAUDE.md      guide Claude Code auto-loads (tools + safety rules)
plr_mcp/
  lab.py       stateful PyLabRobot wrapper (all the real calls live here)
  server.py    FastMCP server, one thin tool per Lab method
  schemas.py   TypedDict result shapes (the tools' output schemas)
  runlog.py    append-only, hash-chained run record and the action_id rules
  protocols.py validated starlab protocol wrappers (run_pcr_enrichment_round1)
  analysis.py  single-cell RNA-seq pipeline generator
  slice/       the runnable slice: fixtures, retriever, saved plan, runner, CLI
  expert/      the second-plate call: its card, rule, dose series, simulated
               assay, comparison, figure and demo
results/       the second-plate comparison: every flagged row, the scores, the
               first-plate counts and 500 other random draws
docs/          hardware bring-up, expert calls and the second-plate figure
tests/
  test_lab.py              pytest suite, runs on chatterbox (no hardware)
  test_stdio_transport.py  stdio session: 8 transfers, no stray line on stdout
  test_run_record.py       clean stdio, backend lock, run record, action_id rules
  test_slice.py            both slice cases end to end over stdio
  test_second_plate.py     the second-plate call, from the simulated assay to the demo
  data/                    values from the author's JavaScript simulation, which
                           the simulated assay (its Python port) must match
examples/
  smoke_test.py end-to-end run with no hardware
evals/
  plr_mcp_eval.xml  agent-usability questions answerable on chatterbox
```

## Development

```bash
pip install -e '.[dev]'
ruff check plr_mcp tests        # lint
ruff format --check plr_mcp tests
mypy plr_mcp --check-untyped-defs
pytest -q
```

CI runs all four on Python 3.10 through 3.13 for every push and pull request.

## License

MIT
