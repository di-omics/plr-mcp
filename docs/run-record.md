# Run record and action IDs

The [README](../README.md#run-record-and-action-ids) gives these rules in a
table. This page has every field of a line, the full rules, what the hash
chain does and does not catch, and the simulated faults the demos use.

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
`action_id`, `replayed` and `record_seqs` (and, for the tools that take an
`action_id`, `recorded_by`) as null.

The 5 liquid-handling tools (`plr_transfer`, `plr_aspirate`, `plr_dispense`,
`plr_pick_up_tips`, `plr_drop_tips`), `plr_run_pcr_enrichment_round1` and
`plr_expert_call` take an optional `action_id`. With a run record:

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

On a failure of a liquid-handling tool, `executed` comes from the adapter's
device record: `no` when no command reached the backend (PyLabRobot refused it
first, for example a channel with no tip), `maybe` when one did (for example
the tips were picked up and then the aspirate failed). `plr_expert_call` moves
nothing, so there it is always `no`. The other state-changing tools record `no`
when the server refused the call before anything started (for example a backend
it was not started with) and `maybe` for any other failure, even a missing
argument. Their failures never hold the run directory, although
`plr_action_status` reports `hold: true` for one that failed with
`executed: maybe`. The exception is `plr_run_pcr_enrichment_round1`, whose
script moves liquid: with no outcome line, or after any failure once its
script was found (`executed: maybe`, a chatterbox dry run included), it holds
the run directory like a liquid-handling tool.

The run directory is on hold while any liquid-handling action in the record
(the PCR protocol run included) has an intent line and no outcome line (and is
not running in this server),
or failed with `executed` `maybe` or `yes`. On hold, every state-changing call
is refused, whatever its `action_id`, so the same move cannot be sent again
under a new ID; a completed `action_id` still replays, and the read-only tools
(and the thermocycler and heater-shaker `status` actions) still work. The same
happens when the hash chain does not verify, and then even a completed
`action_id` is refused: an edited record no longer proves that each action ran
at most once, so the server fails closed. In 1 server, the calls that use the
liquid handler take turns, and a call that waited reads the record again when
its turn comes: if the run went on hold while it waited, it runs nothing, and
its outcome line says `failed` with `executed: no`. `plr_run_log`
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
replayed, or that these rules refuse before its intent line, writes no line, so
the record shows how many attempts of an action may have executed (at most 1).
The chain catches edited, removed,
reordered or inserted lines, and lines made unreadable anywhere, but not whole
lines removed from the end, nor a record rewritten from some line to the end
with freshly computed hashes: the hashes use no secret key, and nothing outside
the run folder anchors the last line. Removing a held action's own lines
from the end of the record (its intent line, or its intent and outcome lines)
lifts its hold. The record is as durable as the operating system's full fsync
makes it.

`PLR_MCP_SIM_FAULT` is a simulation-only fault for demos and tests:
`lose_ack_after_execute` exits the server right after the first
liquid-handling tool call has run, with no outcome line and no reply;
`lose_ack_after_record` writes the outcome line first. Both act on the run
record. The server refuses to start with it on any backend other than
`chatterbox`, or without `PLR_MCP_RUN_DIR`.
