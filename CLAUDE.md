# plr-mcp -- guide for Claude Code

An MCP server that exposes PyLabRobot (liquid handler, plate reader,
thermocycler, heater-shaker) as tools. It ships in **simulation** by default and
is built to drive real liquid handlers, though no run on hardware is reported
yet. Some tools **move a physical arm and liquid**, so read the safety rules
before doing anything on a non-`chatterbox` backend.

## Safety rules (read first)

1. **Simulation is the default and the safe place to work.** The `chatterbox`
   backend performs no motion. Do everything you can there first.
2. **`simulated: true` is NOT a measurement.** Every instrument result carries
   a `simulated` flag. If it is true, the numbers came from a stub with no
   instrument attached -- never report them as real data.
3. **Never call a destructive tool on real hardware until it is homed.** On
   `star`/`ot2`/`evo`, liquid-handling tools stay blocked until
   `plr_setup_deck(home=true)` runs on a **physically clear deck**. Homing moves
   the arm; a human must confirm the deck is clear first.
4. **Real protocol runs are human-gated.** `plr_run_pcr_enrichment_round1` on `star`
   refuses to run without `confirm=true`. Do not set `confirm=true` yourself --
   ask the operator to, with a person watching the deck.
5. **1 driver on the USB at a time.** The server closes its own link before
   opening another, and before `plr_run_pcr_enrichment_round1` on `star`, which
   opens a new connection for the operator's script. After that run the arm
   counts as not homed: ask the operator to clear the deck and approve
   `plr_setup_deck(home=true)` before any other liquid-handling call. Don't
   spawn a second process against the same instrument.
6. Tool annotations encode this: `readOnlyHint` tools are safe probes;
   `destructiveHint` tools can move hardware. Respect them.
7. **The backend is fixed when the server starts.** `plr_setup_deck` (and the
   `backend` argument of `plr_run_pcr_enrichment_round1`) accepts only the
   server's own `PLR_MCP_BACKEND` or `chatterbox`; anything else is refused
   and nothing connects. On `ot2`, `host` must equal `PLR_MCP_OT2_HOST`. Do
   not try to reach hardware through a tool argument.
8. **Give every liquid-handling call an `action_id` and never retry an
   uncertain one.** If a call to `plr_transfer`, `plr_aspirate`,
   `plr_dispense`, `plr_pick_up_tips`, `plr_drop_tips` or
   `plr_run_pcr_enrichment_round1` gets no reply, keep its `action_id` and call
   `plr_action_status`. `completed`: calling again with
   the same `action_id` replays the recorded result (`replayed: true`) and
   moves nothing. `uncertain` (an intent line with no outcome line): the call
   may have dispensed, or it may still be running in another server process;
   ask `plr_action_status` again. With a run record (which `.mcp.json` turns
   on) the server refuses to run it again, and while it stays uncertain the
   whole run directory is on hold: every state-changing call is refused,
   whatever its `action_id` (only a completed `action_id` still replays). A
   call that failed with `executed: maybe` (commands reached the backend, for
   example tips picked up before an aspirate failed) holds it the same way;
   one PyLabRobot refused before the backend (`executed: no`) does not. Stop
   and ask a person to check the plate. Never send the same
   move under a new `action_id` to get around the refusal. A broken hash
   chain (`plr_run_log` `chain_ok: false`, which includes a last line that is
   not JSON) holds the run too, and then even a completed `action_id` is
   refused. No tool clears a hold. After the
   check, a person moves the run directory aside (with `.mcp.json`,
   `runs/agent/`) or points `PLR_MCP_RUN_DIR` at a new folder, then restarts
   the server (reconnect it from `/mcp`, or start a new session). Never do any
   of this yourself, even though your shell can reach the folder: never move,
   rename or delete the run directory or its record, and never change
   `PLR_MCP_RUN_DIR`; only a person does. A running server reads a run
   directory that was moved aside and made again, or a record that was emptied
   or deleted, as a new, empty record at once, so the hold lifts and old action
   IDs run again. The new record knows none of the old action IDs, so never
   re-send an ID from the old record: it would run again. Action IDs are
   shared by every session on the same run directory (with `.mcp.json`, every
   session started from the repo root), so make each one unique to 1 move on 1
   plate, for example `2026-11-21.checkplate.transfer-1`; a reused ID replays
   the old result (`replayed: true`, `recorded_by` names the session) and
   moves nothing.
9. **Follow an expert call exactly as it is returned.** `plr_expert_call`
   applies a scientist's written rule; do not overrule it. Use `open` before
   any plate is judged.
   - **Reads:** a person or a reader puts each read in `reads/`. Never write one
     yourself unless a person asks you to simulate one, and do not use
     `plr_read_plate` for this call. Never edit the card, the rule's code, or a
     file in `reads/` or `calls/`.
   - **The worklist:** its `load` and `to_assay_plate` notes are for a person or
     a dispenser. Do not fill wells with these tools (in simulation there is
     nothing to load). Send its deck setup, then every move in order, each with
     its own `action_id`, all in 1 server session. Send no other deck setup or
     liquid-handling call on that run directory until `check` is done
     (`plr_run_pcr_enrichment_round1` counts as one). If a move is refused before
     it runs (`failed`, `executed: no`), correct it and send it again under the
     same `action_id`. But if it says the deck is not set up after any move has
     run, this is not the server that set up the deck (it may have restarted): do
     not set up the deck or send any move, stop and tell the person.
     If the server restarts before the first move, set up the
     deck again. If it restarts after the first move and before the last, the
     series cannot be finished: stop and tell the person.
   - **A repeat:** send its read (plate `next_plate`) to `decide`, not `check`.
     If you are in a new run directory by then, ask a person to copy both reads
     there. Decide the failed first plate, then the repeat you already have. Do
     not have it made again.
   - **A plate that may be turned around:** ask a person to check it and read it
     again into a new file. Then send the step again. Do not abandon the run.
   - **What to report:** only `midpoints_nM` from a completed `decide` or `check`
     reply (or its record line), never a number from a file alone. `check` can
     return midpoints even when its outcome is `person_decides`. Never report the
     first plate's midpoint for a row in `move_up` or `move_down`. Rows in
     `person_looks` or `unsettled` go to a person, with no midpoint. Midpoints
     that a completed step returned still stand if a move puts the run on hold
     later. If `chain_ok` is false, report nothing from the record until a person
     has checked it.
   - **Stop and tell the person** after `check` or `person_decides`, or if any
     other step is refused because a person must check the plate. The run may
     not be on hold, but send nothing more. Do not start another plate. Each new
     series needs a new run directory, which only a person can set up (rule 8).

   Simulated reads only.

## How Claude Code connects

This repo ships `.mcp.json`, so opening it in Claude Code prompts you to enable
the **`plr`** server (approve once; check `/mcp` or `claude mcp list`). Tools
then appear prefixed **`plr_`** (e.g. `plr_aspirate`). `.mcp.json` pins
`PLR_MCP_BACKEND=chatterbox`, so the server starts in simulation (an explicit
`PLR_MCP_BACKEND` wins over the older `PLR_MCP_SIMULATE`), and sets
`PLR_MCP_RUN_DIR=runs/agent` (relative to the directory the server starts in),
so state-changing calls are written to a git-ignored run record shared by
every session started from the repo root (rule 8 says how a person unblocks
it after a hold). Requires
`pip install -e .` so the `plr-mcp` console script is on PATH.

## Tools

Probes -- read-only, safe to repeat:

- `plr_connect_check` -- zero-motion pre-flight against a real instrument.
  Use it first, before `plr_setup_deck`. After that, on `star`, it refuses
  (`ok:false`, with a note), opens no link and changes nothing.
- `plr_deck_state` -- what's on the deck.
- `plr_read_plate` -- absorbance / fluorescence / luminescence.
- `plr_run_log` -- the run record lines (or the last N), whether the hash
  chain verifies and where it first breaks, and `hold` / `held_by`.
- `plr_action_status` -- what the record holds for 1 `action_id`: `not_seen`,
  `completed`, `failed` or `uncertain`, plus `hold`, `held_by`, `may_run`,
  `chain_ok`, `recorded_by` (the session of its last attempt: its outcome line,
  the same one a replay names, or its intent line if it has none), and the
  commands this server process's adapter handled for it (`device_record`:
  `not_sent`, `sent` or `acknowledged`; empty after a restart).

Motion -- destructive on real hardware:

- `plr_setup_deck` -- build the handler, place labware. `home=true` homes a real
  STAR. **Call this before any liquid-handling tool.**
- `plr_pick_up_tips`, `plr_drop_tips`, `plr_aspirate`, `plr_dispense`,
  `plr_transfer` -- liquid handling (well ranges like `A1`, `A1:H1`, `A1:D1`).
  Each takes an optional `action_id` (see safety rule 8); with a run record,
  results carry `action_id`, `replayed` and `record_seqs`, and a replay also
  `recorded_by`.
- `plr_thermocycler`, `plr_heater_shaker` -- block/lid and temp/shake control.
  Their `status` action only reads: it writes no record line and works on hold.
- `plr_run_pcr_enrichment_round1` -- runs the operator's own **validated** PCR1
  script from `PLR_MCP_STARLAB_DIR` (not in this repo, not a reimplementation);
  on `star` both modes need `confirm=true` and move the arm. It takes an
  optional `action_id` and holds the run like the liquid-handling tools (rule 8).

Expert calls -- write evidence files and the run record, move nothing:

- `plr_expert_call` -- `step`: `open` (put the rule in the record, with the
  sha256 of its card and code), `decide` (judge a plate made at the first dose
  range, or the repeat it asked for; needs `read`), `check` (judge the second
  plate; needs `read` and `decision_id`). `decide` returns `second_plate`,
  `repeat_plate`, `no_second_plate` or `person_decides`; `check` returns
  `settled` or `person_decides`. Both return the midpoints to report in
  `midpoints_nM`. The worklist is only in the returned `file`, in the run
  directory, so you need access to its files. A step that the call itself
  refuses, or that fails, is recorded as `failed` with `executed: no` and may
  run again under the same `action_id`, also with a corrected `read` or
  `decision_id`. One the run record refuses (for example on hold), or with
  invalid input, writes nothing. An unfinished step blocks only its own
  `action_id`.
  Refused on a hardware backend, for a read not marked `simulated`, and for a
  plate whose signal goes the wrong way. See `docs/expert-calls.md` and safety
  rule 9.

Codegen -- writes files, no hardware:

- `plr_generate_analysis_pipeline` -- tool-agnostic, UMI-aware single-cell
  RNA-seq workflow hooks; overwrites files of the same names in `out_dir`.

## Real-hardware bring-up ladder

Follow in order; don't skip: (1) clean `chatterbox` dry-run of the steps; (2)
`plr_connect_check` on the target backend to prove the link with no motion; (3)
`plr_setup_deck(home=true)` on a **clear** deck (human-confirmed); (4) the
liquid-handling steps with a person watching. For PCR1 on `star`:
`mode='deck'` first (no liquid, but connecting moves the arm), then
`mode='pcr1-mm'` for the transfer. Both need `confirm=true`, which a person
sets, never you (safety rule 4). See `docs/hardware-bringup.md`.

## Architecture (where to change things)

- `plr_mcp/lab.py` -- the stateful PyLabRobot wrapper. **All real instrument
  calls live here.** Safety logic (zero-motion connect, home gating, teardown)
  is here; preserve it.
- `plr_mcp/server.py` -- thin FastMCP layer: 1 tool per `Lab` method, with
  name, annotations, input constraints, and a typed return. No hardware logic.
- `plr_mcp/schemas.py` -- `TypedDict` output shapes (the tools' `outputSchema`).
- `plr_mcp/runlog.py` -- the append-only, hash-chained run record
  (`PLR_MCP_RUN_DIR/run_record.jsonl`) and the `action_id` rules. In
  `server.py`, every state-changing tool runs through `_recorded`, which writes
  the intent line, waits its turn if the call uses the liquid handler (1 lock)
  and then checks the hold again, runs the call, and writes the outcome line.
- `plr_mcp/slice/` -- the runnable slice (`uv run plr-mcp-slice`): fictional
  fixtures, a keyword retriever, a saved deterministic plan (no LLM), and a
  runner that drives this server over stdio. See `docs/slice.md`.
- `plr_mcp/expert/` -- the second-plate call behind `plr_expert_call`
  (`uv run plr-mcp-second-plate`): `second_plate.json` (the card: the 4 parts,
  limits, doses and volumes), `curves.py` (the fit, the order of the checks and
  the labels), `series.py` (the worklist, and the match and replay of the
  recorded moves), `second_plate.py` (the 3 steps), and `sim_assay.py` (the
  simulated assay, used only by the demo, the comparison and the figure). If you
  change the card, the fit or the simulated assay, rerun
  `python -m plr_mcp.expert.compare --out results --draws 500` and
  `python -m plr_mcp.expert.figure --out docs/second_plate.svg`, and update the
  text that quotes them.
- `plr_mcp/protocols.py` -- wrapper that imports and runs the operator's own
  protocol script.
- `plr_mcp/analysis.py` -- pipeline-script generator (pure string templating).

## Conventions

- **Error model:** raise for invalid arguments / unmet preconditions (unknown
  backend, bad well range, moving before setup/home). Return a `notes` list for
  expected operational states: `ok:false` for a missing vendor extra, a
  human-gated run, or a `plr_connect_check` that cannot reach the instrument
  or comes after `plr_setup_deck` on `star`;
  `ok:true` with `connected:false` when `plr_setup_deck` cannot reach the
  hardware. Don't mix the 2.
- **Every instrument result includes `simulated`.** New instrument tools must
  too.
- **Tools are `plr_`-prefixed**, added via `@mcp.tool(name="plr_...",
  annotations=ToolAnnotations(...))`.
- **Adding a tool = 4 edits:** a `Lab` method (real work) -> a thin
  `server.py` tool (name + annotations + typed return) -> a `schemas.py` result
  TypedDict -> a `tests/test_lab.py` test on `chatterbox`.
  A state-changing tool also runs through `_recorded`, and its result
  TypedDict declares `action_id`, `replayed` and `record_seqs`.
- **stdout is the MCP channel.** `main()` keeps the original stdout for the
  transport and points file descriptor 1 and `sys.stdout` at stderr, so a
  `print` anywhere lands on stderr. Keep it that way.
- Keep tool descriptions and `Field(description=...)` accurate; agents rely on
  them.

## Dev commands

```bash
pip install -e '.[dev]'
ruff format plr_mcp tests
ruff check plr_mcp tests
mypy plr_mcp --check-untyped-defs
pytest -q
python examples/smoke_test.py     # end-to-end on chatterbox, prints ALL OK
```

CI runs ruff + mypy + pytest on Python 3.10-3.13.

## Don't

- Don't reimplement a validated protocol -- import and call the operator's script
  (see `protocols.py`).
- Don't widen the `mcp` (`>=1.22,<2`) or `pylabrobot` (`>=0.2.1,<0.3`) pins
  without re-validating; the zero-motion connect depends on PyLabRobot internals.
- Don't call real-hardware backends from tests or CI.
- Don't set `confirm=true` or `home=true` on the operator's behalf.
