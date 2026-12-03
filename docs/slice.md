# Runnable slice: from a request to a run record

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
