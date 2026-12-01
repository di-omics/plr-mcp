"""Client-side runner for the slice.

Follows 1 scientist request through context, readiness, a proposed plan, an
MCP tool call, the instrument adapter, and the run record. Everything that
touches the instrument goes over real MCP stdio: the mcp SDK client starts the
plr-mcp server (its `plr-mcp` console script) on the chatterbox backend with a
run directory, and calls its tools. The server writes run_record.jsonl; this
runner writes run_summary.json next to it.

2 cases share the same tool (plr_transfer) and adapter (Lab on chatterbox):

  success      the transfer is acknowledged; command completion is recorded and
               volume QC stays pending, because nothing measured the volume.
  interrupted  PLR_MCP_SIM_FAULT makes the server exit right after the
               simulated transfer, with no reply. The runner keeps the
               action_id, starts a fresh server on the same run directory,
               reconciles against the record and the adapter, and holds the run
               when the evidence is not enough. Replaying the action_id is
               refused, and a second run of the command finds the held run and
               stops.

The server record, not this folder's name or files, decides whether a case may
run: a case starts only when the record is empty at its first check, so a
copied folder whose summary is gone stops before any state-changing call. That
check is not a lock: 2 runners started at the same moment on 1 case folder can
both pass it, and then the server's action_id rules still let the transfer run
at most once.

The transcript wraps to the terminal width, from 60 to 100 columns.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import sys
import textwrap
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional, TextIO, Tuple

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from ..runlog import RECORD_FILE
from .planner import LABEL, PlanError, saved_plan
from .retriever import FIXTURES, MIN_SCORE, load_sources, retrieve

CASES = ("success", "interrupted")
FAULTS = ("lose_ack_after_execute", "lose_ack_after_record")
SUMMARY_FILE = "run_summary.json"
READ_TIMEOUT = dt.timedelta(seconds=30)

QC_REASON = (
    "no independent volume measurement in this run: the simulated reader is not linked to "
    "this plate, and the reader is booked every morning until 14:00 (SLK-103). Completion "
    "is not a pass (DRV-201)."
)


def terminal_width() -> int:
    """The transcript width: the terminal's, kept from 60 to 100 columns."""
    return max(60, min(100, shutil.get_terminal_size((100, 24)).columns))


class Printer:
    """Prints the transcript, wrapped to `width`, and counts the rows it prints."""

    def __init__(self, stream: TextIO, width: Optional[int] = None) -> None:
        self.stream = stream
        self.width = width or terminal_width()
        self.lines = 0

    def __call__(self, text: str = "", indent: Optional[int] = None) -> None:
        lead = len(text) - len(text.lstrip(" "))
        rows = textwrap.wrap(
            text,
            self.width,
            subsequent_indent=" " * (lead + 4 if indent is None else indent),
            break_on_hyphens=False,
        ) or [""]
        for row in rows:
            print(row, file=self.stream, flush=True)
        self.lines += len(rows)


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _lower(value: Any) -> str:
    return str(value).lower()


def _dict(payload: Any) -> Dict[str, Any]:
    return payload if isinstance(payload, dict) else {}


def _seqs(value: Any) -> str:
    return ", ".join(str(v) for v in value) if isinstance(value, list) and value else "none"


def relative(path: Path) -> str:
    """The path relative to the working directory when it is inside it."""
    try:
        return str(path.relative_to(Path.cwd())) or "."
    except ValueError:
        return str(path)


def run_id_for(base: Path, case: str) -> str:
    stamp = base.name[len("slice-") :] if base.name.startswith("slice-") else base.name
    stamp = re.sub(r"[^A-Za-z0-9._:-]", "-", stamp)[:40] or "run"
    return f"{case}-{stamp}"


def server_command() -> List[str]:
    """The documented launch: the plr-mcp console script of this environment."""
    script = Path(sys.executable).with_name("plr-mcp")
    if script.exists():
        return [str(script)]
    return [sys.executable, "-m", "plr_mcp.server"]


@asynccontextmanager
async def plr_server(
    case_dir: Path, run_id: str, fault: Optional[str] = None
) -> AsyncIterator[ClientSession]:
    """Start plr-mcp on chatterbox with this run directory; yield an MCP session."""
    env = {
        "PLR_MCP_BACKEND": "chatterbox",
        "PLR_MCP_RUN_DIR": str(case_dir),
        "PLR_MCP_RUN_ID": run_id,
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if fault:
        env["PLR_MCP_SIM_FAULT"] = fault
    n = len(list(case_dir.glob("server_*.stderr.log"))) + 1
    while True:  # a new log per server, never one another server is writing
        try:
            errlog = open(case_dir / f"server_{n}.stderr.log", "x")
            break
        except FileExistsError:
            n += 1
    cmd = server_command()
    params = StdioServerParameters(command=cmd[0], args=cmd[1:], env=env, cwd=str(case_dir))
    with errlog:
        async with stdio_client(params, errlog=errlog) as (read, write):
            async with ClientSession(read, write, read_timeout_seconds=READ_TIMEOUT) as session:
                await session.initialize()
                yield session


async def call(session: ClientSession, tool: str, arguments: Dict[str, Any]) -> Tuple[str, Any]:
    """Call 1 tool. Returns (acknowledged, payload).

    acknowledged is "yes" for a success reply, "no" for an error reply (the
    server answered; whether anything ran is in the record), "unknown" when no
    reply came back.
    """
    try:
        result = await session.call_tool(tool, arguments)
    except Exception as exc:
        return "unknown", f"no reply ({exc})"
    if result.isError:
        text = getattr(result.content[0], "text", "error") if result.content else "error"
        return "no", re.sub(r"^Error executing tool \S+: ", "", text)
    return "yes", result.structuredContent or {}


def _write_summary(case_dir: Path, summary: Dict[str, Any]) -> None:
    tmp = case_dir / f"{SUMMARY_FILE}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(summary, indent=2, ensure_ascii=True) + "\n")
    os.replace(tmp, case_dir / SUMMARY_FILE)


def _record_excerpt(lines: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    keys = ("seq", "phase", "tool", "action_id", "status", "executed", "simulated")
    out = []
    for line in lines:
        row = {k: line.get(k) for k in keys}
        row["prev_hash"] = str(line.get("prev_hash"))[:12]
        row["hash"] = str(line.get("hash"))[:12]
        out.append(row)
    return out


def _chain(log: Dict[str, Any]) -> str:
    if log.get("chain_ok"):
        return "chain verifies"
    return f"chain BREAKS at line {log.get('first_break_line')}"


def _gist(reply: Any) -> str:
    """The key sentence of the server's refusal; run_summary.json keeps all of it."""
    text = str(reply)
    return '"... Not executed again."' if "Not executed again." in text else f'"{text}"'


def _print_record(out: Printer, log: Dict[str, Any], aid: str) -> None:
    lines = log.get("lines") or []
    head = str(lines[-1].get("hash"))[:8] if lines else "none"
    out(f"  run record, by the server: {log.get('count')} lines, {_chain(log)}, last hash {head}")
    out(f"    transfer action_id: {aid}")
    for ln in lines:
        if ln.get("phase") == "intent":
            later = [
                o.get("seq")
                for o in lines
                if o.get("phase") == "outcome" and o.get("action_id") == ln.get("action_id")
            ]
            state = f"started, outcome at seq {later[0]}" if later else "NO OUTCOME LINE: uncertain"
        else:
            state = f"{ln.get('status')}, executed {ln.get('executed')}"
        out(f"    seq {ln.get('seq')} {ln.get('phase'):<7} {ln.get('tool'):<15} {state}")


def _print_plan(out: Printer, plan: Dict[str, Any]) -> None:
    def cite(item: Dict[str, Any]) -> str:
        return "[" + ", ".join(item["sources"]) + "]"

    out(f"3 Plan: {LABEL} from {plan['entry_point']}")
    out(f"  method      {plan['method']['text']} {cite(plan['method'])}", indent=14)
    for c in plan["constraints"]:
        out(f"  constraint  {c['text']} {cite(c)}", indent=14)
    out(f"  QC          {plan['qc']['text']} {cite(plan['qc'])}", indent=14)
    for i, step in enumerate(plan["steps"], start=1):
        args = ", ".join(f"{k} {v}" for k, v in step["arguments"].items() if k != "action_id")
        aid = step["arguments"].get("action_id")
        tail = f", action_id {aid}" if aid else ""
        out(f"  step {i}      {step['tool']} {args or '(no arguments)'} {cite(step)}{tail}", 14)
    out("  for the scientist, before anything runs; the go-ahead is running the command")


async def recheck(case_dir: Path, run_id: str, out: Printer) -> Dict[str, Any]:
    """A run already exists here: check it against the record and stop."""
    summary = json.loads((case_dir / SUMMARY_FILE).read_text())
    aid = summary["action_id"]
    final = summary.get("final_status", "unknown")
    out(f"Found an earlier run in {case_dir.parent.name}/{case_dir.name}/: {final.upper()}")
    for key in ("hold_reason", "stop_reason"):
        if summary.get(key):
            out(f"  {key.replace('_', ' ')}: {summary[key]}")
    async with plr_server(case_dir, run_id) as s:
        st = _dict((await call(s, "plr_action_status", {"action_id": aid}))[1])
        log = _dict((await call(s, "plr_run_log", {}))[1])
    seen = (summary.get("record") or {}).get("lines")
    out(
        f"  record check over MCP: {aid} is {st.get('state')}; {log.get('count')} lines (the "
        f"summary saw {seen if seen is not None else 'not recorded'}); {_chain(log)}; "
        f"on hold: {_lower(log.get('hold'))}"
    )
    if final == "on_hold":
        out("  Stopping: the run is on hold. Nothing was sent to the instrument.")
        out(
            "  A person must check the plate. To go on, start a new run folder; a tool to clear "
            "a hold is proposed, not built."
        )
        expected_state: Optional[str] = "uncertain"
    elif final == "completed_qc_pending":
        out("  Stopping: this run already finished. Nothing was sent to the instrument.")
        expected_state = "completed"
    else:
        out(
            f"  Stopping: an earlier client run ended as {final!r}. Nothing was sent to the "
            "instrument. A person must look at this run before anything runs."
        )
        expected_state = None
    as_designed = (
        log.get("count") == seen
        and log.get("chain_ok") is True
        and expected_state is not None
        and st.get("state") == expected_state
        and log.get("hold") is (final == "on_hold")
    )
    summary.setdefault("rechecks", []).append(
        {
            "time": _now(),
            "action_state": st.get("state"),
            "record_lines": log.get("count"),
            "sent_to_instrument": False,
        }
    )
    _write_summary(case_dir, summary)
    return {"case": summary["case"], "final_status": final, "as_designed": as_designed}


async def run_case(
    case: str,
    base: Path,
    out: Printer,
    fault: str = FAULTS[0],
    index: int = 1,
    total: int = 1,
) -> Dict[str, Any]:
    """Run 1 case into base/<case>; return a short verdict."""
    case_dir = base / case
    run_id = run_id_for(base, case)
    aid = f"{run_id}.transfer"
    label = "successful run" if case == "success" else f"interrupted run ({fault})"
    out(f"=== Case {index} of {total}: {label} ===")
    if (case_dir / SUMMARY_FILE).exists():
        return await recheck(case_dir, run_id, out)
    case_dir.mkdir(parents=True, exist_ok=True)

    request = json.loads((FIXTURES / "request.json").read_text())["text"]
    out(f'Scientist asks: "{request}"')
    picked, skipped = retrieve(request, load_sources())
    out("1 Context: keyword retriever; the request and every source are FIXTURES")
    for src, score in picked:
        out(f'  FIXTURE {src.id} {src.where} {src.date}: "{src.text}"', 4)
    out(f"  not used (under {MIN_SCORE} words match): {', '.join(s.id for s, _ in skipped)}")

    summary: Dict[str, Any] = {
        "case": case,
        "run_id": run_id,
        "action_id": aid,
        "started": _now(),
        "request": {"text": request, "fixture": True},
        "sources": [
            {
                "id": s.id,
                "kind": s.kind,
                "where": s.where,
                "title": s.title,
                "words_matched": score,
                "fixture": True,
            }
            for s, score in picked
        ],
        "steps": [],
        "server": {"command": server_command(), "backend": "chatterbox", "transport": "stdio"},
    }
    fault_env = fault if case == "interrupted" else None
    steps: List[Dict[str, Any]] = summary["steps"]
    transfer_ack = "unknown"
    transfer: Dict[str, Any] = {}
    payload: Any = None
    st: Dict[str, Any] = {}
    log: Dict[str, Any] = {}

    async with plr_server(case_dir, run_id, fault_env) as s:
        ready = _dict((await call(s, "plr_connect_check", {}))[1])
        log0 = _dict((await call(s, "plr_run_log", {}))[1])
        out("2 Readiness, from the instrument adapter and the run record, over MCP")
        note = "; ".join(ready.get("notes") or []) or "none"
        out(
            f"  plr_connect_check: backend {ready.get('backend')}, simulated "
            f"{_lower(ready.get('simulated'))}, {ready.get('num_channels')} channels; adapter "
            f'note: "{note}"'
        )
        out(
            f"  plr_run_log: record on, {log0.get('count')} lines so far, {_chain(log0)}, "
            f"on hold: {_lower(log0.get('hold'))}"
        )
        summary["readiness"] = {"tool": "plr_connect_check", **ready}
        if log0.get("count") != 0 or log0.get("torn_lines") or log0.get("hold"):
            # The server record is the source of truth, not this folder's name or files:
            # a case starts only on a record that is empty at this check (for example, a
            # copied folder whose summary is gone stops here). This is a check, not a lock.
            out(
                f"  STOPPED: this case folder already holds a run record ({log0.get('count')} "
                f"lines) and no {SUMMARY_FILE}, so this is not a fresh run. Nothing was sent "
                "to the instrument. A person must look at the record (plr_run_log) first."
            )
            return {"case": case, "final_status": "stopped", "as_designed": False}
        try:
            plan = saved_plan(request, picked, ready, aid)
        except PlanError as exc:
            out(f"  NO PLAN: {exc}. Nothing runs.")
            summary.update(final_status="no_plan", stop_reason=str(exc))
            _write_summary(case_dir, summary)
            return {"case": case, "final_status": "no_plan", "as_designed": False}
        _print_plan(out, plan)
        summary.update(plan=plan, final_status="running")
        _write_summary(case_dir, summary)

        out("4 Execution: mcp SDK client -> plr-mcp over stdio, chatterbox backend")
        if fault_env:
            out(f"  fault armed: PLR_MCP_SIM_FAULT={fault_env} (simulation only)")
        setup_step, deck_step, transfer_step = plan["steps"]
        ack, setup_payload = await call(s, setup_step["tool"], setup_step["arguments"])
        res = _dict(setup_payload)
        seqs = res.get("record_seqs")
        steps.append(
            {
                "step": 1,
                "tool": setup_step["tool"],
                "action_id": res.get("action_id"),
                "acknowledged": ack,
                "record_seqs": seqs,
            }
        )
        labware = res.get("labware") or {}
        rails = [(labware.get(k) or {}).get("rails") for k in ("tip_rack", "plate")]
        sim = (
            "simulated, no motion" if res.get("simulated") else f"homed {_lower(res.get('homed'))}"
        )
        layout = f"tip rail {rails[0]}, plate rail {rails[1]}"
        out(f"  step 1 {setup_step['tool']} ack {ack}: {sim}; {layout}")
        ack, deck_payload = await call(s, deck_step["tool"], deck_step["arguments"])
        names = sorted(r.get("name") for r in (_dict(deck_payload).get("resources") or []))
        steps.append(
            {"step": 2, "tool": deck_step["tool"], "acknowledged": ack, "record_seqs": None}
        )
        layout_ok = {"tips", "plate"} <= set(names) and rails == [1, 10]
        found = "the adapter deck has tips and plate" if layout_ok else str(names)
        out(f"  step 2 {deck_step['tool']} ack {ack} (read only): {found}")
        if not layout_ok:
            out("  STOPPED: the deck does not match DRV-202, so the transfer is not sent.")
            summary.update(final_status="stopped", stop_reason="deck does not match DRV-202")
            _write_summary(case_dir, summary)
            return {"case": case, "final_status": "stopped", "as_designed": False}
        a = transfer_step["arguments"]
        out(
            f"  step 3 {transfer_step['tool']} {a['source']} -> {a['dest']}, {a['volume']} uL "
            "per well, action_id as planned"
        )
        transfer_ack, payload = await call(s, transfer_step["tool"], a)
        transfer = _dict(payload)
        if transfer_ack == "yes" and transfer.get("replayed"):
            by = transfer.get("recorded_by") or {}
            out(
                f"    REPLAYED from the run record (seq {_seqs(transfer.get('record_seqs'))}, "
                f"session {by.get('session')}): nothing was sent to the instrument"
            )
            log = _dict((await call(s, "plr_run_log", {}))[1])
        elif transfer_ack == "yes":
            out(
                f"    ack yes from the simulated instrument: ok {_lower(transfer.get('ok'))}, "
                f"{transfer.get('channels')} channels, record seq "
                f"{_seqs(transfer.get('record_seqs'))}"
            )
            st = _dict((await call(s, "plr_action_status", {"action_id": aid}))[1])
            device = st.get("device_record") or []
            acked = sum(1 for e in device if e.get("state") == "acknowledged")
            ops = ", ".join(f"{e['op']} {e.get('wells')}" for e in device)
            out(f"    adapter device record: {ops} ({acked} of {len(device)} acknowledged)", 6)
            summary["device_record"] = device
            log = _dict((await call(s, "plr_run_log", {}))[1])
        elif transfer_ack == "no":
            # An error reply is not proof that nothing ran: ask the record.
            st = _dict((await call(s, "plr_action_status", {"action_id": aid}))[1])
            if _may_have_run(st):
                out(
                    f"    ack NO, and the record says executed {st.get('executed')}: commands "
                    f"reached the instrument, so the run is on hold. Reply: {payload}",
                    6,
                )
            else:
                out(f"    ack NO: refused before any command reached the instrument: {payload}", 6)
            log = _dict((await call(s, "plr_run_log", {}))[1])
        else:
            reply = " ".join(str(payload).split())[:40]
            out(f"    ack UNKNOWN, {reply}: keep the action_id, no retry")
        steps.append(
            {
                "step": 3,
                "tool": transfer_step["tool"],
                "action_id": aid,
                "acknowledged": transfer_ack,
                "replayed": transfer.get("replayed"),
                "record_seqs": transfer.get("record_seqs"),
            }
        )

    hold_reason: Optional[str] = None
    stop_reason: Optional[str] = None
    proof: Dict[str, Any] = {}
    if transfer_ack == "yes" and transfer.get("replayed"):
        completion = "completed earlier (replayed from the run record; nothing sent in this run)"
    elif transfer_ack == "yes":
        completion = "completed, every command acknowledged by the simulator"
    elif transfer_ack == "no" and _may_have_run(st):
        completion = f"failed after commands reached the instrument (executed {st.get('executed')})"
        hold_reason = (
            f"The transfer failed after commands reached the instrument (record: "
            f"{st.get('state')}, executed {st.get('executed')}), so tips or liquid may have "
            "moved, and nothing measured the plate. Running it again could dispense twice "
            f"(SLK-102), so a person must check. Server reply: {payload}"
        )
    elif transfer_ack == "no":
        completion = "not run (refused before any command reached the instrument)"
        stop_reason = (
            f"The server refused the transfer before any command, so nothing ran: {payload}"
        )
    else:
        out("5 Reconcile: fresh plr-mcp server on the same run directory, fault off")
        async with plr_server(case_dir, run_id) as s:
            st = _dict((await call(s, "plr_action_status", {"action_id": aid}))[1])
            before = _dict((await call(s, "plr_run_log", {}))[1])
            state = st.get("state")
            out(
                f"  plr_action_status: {state} (intent seq {_seqs(st.get('intent_seqs'))}, "
                f"outcome seq {_seqs(st.get('outcome_seqs'))}), hold {_lower(st.get('hold'))}"
            )
            device = st.get("device_record") or []
            out(
                f"  adapter device record: {len(device) or 'none'} (memory only; after a restart "
                "it proves nothing)"
            )
            out(
                f"  plr_run_log: {before.get('count')} lines, {_chain(before)}, "
                f"on hold: {_lower(before.get('hold'))}"
            )
            steps[-1]["record_seqs"] = st.get("intent_seqs")
            log = before
            # Send the replay check only when the record says the server will replay it
            # (completed) or refuse it (it may have run). Otherwise it would run.
            if state == "completed" or _may_have_run(st):
                ack, payload = await call(s, transfer_step["tool"], a)
                replay = _dict(payload)
                if state == "completed":
                    completion = (
                        "completed (from the run record; the reply was lost after the outcome)"
                    )
                    out(
                        "  the record holds the outcome, so the run goes on without a second "
                        "dispense:"
                    )
                    replayed = _lower(replay.get("replayed"))
                    out(f"  replay, same action_id: ack {ack}, replayed {replayed}")
                else:
                    completion = "unknown (no ack, no outcome line, no device record)"
                    hold_reason = _lost_reply_reason(st)
                    out("  ON HOLD: the evidence is not enough to say whether liquid moved.")
                    what = (
                        f"server refused: {_gist(payload)}"
                        if ack == "no"
                        else f"NOT refused: {payload}"
                    )
                    out(f"  replay check, same action_id: ack {ack}, {what}")
                steps.append(
                    {
                        "step": "replay check",
                        "tool": transfer_step["tool"],
                        "action_id": aid,
                        "acknowledged": ack,
                        "replayed": replay.get("replayed") if ack == "yes" else None,
                        "refused": ack == "no",
                        "reply": payload if ack == "no" else None,
                    }
                )
                st2 = _dict((await call(s, "plr_action_status", {"action_id": aid}))[1])
                log = _dict((await call(s, "plr_run_log", {}))[1])
                mine = [ln for ln in log.get("lines", []) if ln.get("action_id") == aid]
                intents = sum(1 for ln in mine if ln["phase"] == "intent")
                outcomes = sum(1 for ln in mine if ln["phase"] == "outcome")
                proof = {
                    "intent_lines": intents,
                    "outcome_lines": outcomes,
                    "possible_executions": st2.get("possible_executions"),
                    "record_lines_before_replay": before.get("count"),
                    "record_lines_after_replay": log.get("count"),
                }
                n = st2.get("possible_executions")
                out(
                    f"  after it: {log.get('count')} lines (was {before.get('count')}); "
                    f"{intents} intent, {outcomes} outcome lines: at most {n} "
                    f"execution{'' if n == 1 else 's'}"
                )
            else:
                completion = "not run (the record shows the transfer never started)"
                stop_reason = (
                    f"The connection dropped, but the record shows {state} for this action_id: "
                    "the transfer never reached the instrument, so nothing ran. Nothing is sent "
                    "again; a person decides whether to start a new run."
                )
                out("  STOPPED: the transfer never started, so nothing ran. Nothing is sent again.")

    final = "on_hold" if hold_reason else "stopped" if stop_reason else "completed_qc_pending"
    out(f"{'6' if transfer_ack == 'unknown' else '5'} Result")
    out(f"  command completion: {completion}")
    if final == "completed_qc_pending":
        qc = {"status": "pending", "reason": QC_REASON}
        out(f"  volume QC: PENDING, {QC_REASON}")
    elif final == "on_hold":
        qc = {"status": "pending", "reason": "nothing measured the plate; see the hold reason"}
        out("  volume QC: PENDING, nothing measured the plate")
    else:
        qc = {"status": "not_run", "reason": "the transfer did not run"}
        out("  volume QC: none, the transfer did not run")
    out(f"  final status: {final.upper()}")
    if hold_reason:
        out(f"  hold reason: {hold_reason}")
    if stop_reason:
        out(f"  stop reason: {stop_reason}")
    _print_record(out, log, aid)
    logs = sorted(p.name for p in case_dir.glob("server_*.stderr.log"))
    n_logs = f"{len(logs)} server stderr log{'' if len(logs) == 1 else 's'}"
    out(f"  in {case}/: {RECORD_FILE}, {SUMMARY_FILE}, {n_logs}")

    summary.update(
        command_completion=completion,
        qc=qc,
        final_status=final,
        hold_reason=hold_reason,
        stop_reason=stop_reason,
        record={
            "path": RECORD_FILE,
            "lines": log.get("count"),
            "chain_ok": log.get("chain_ok"),
            "excerpt": _record_excerpt(log.get("lines", [])),
        },
        proof=proof or None,
        server_logs=logs,
        finished=_now(),
    )
    _write_summary(case_dir, summary)

    chain_ok = log.get("chain_ok") is True
    if case == "success":
        as_designed = transfer_ack == "yes" and final == "completed_qc_pending" and chain_ok
        as_designed = as_designed and transfer.get("replayed") is False
    elif fault == "lose_ack_after_record":
        as_designed = transfer_ack == "unknown" and final == "completed_qc_pending" and chain_ok
        as_designed = as_designed and proof.get("possible_executions") == 1
    else:
        as_designed = (
            transfer_ack == "unknown"
            and final == "on_hold"
            and chain_ok
            and steps[-1].get("refused") is True
            and proof.get("intent_lines") == 1
            and proof.get("outcome_lines") == 0
            and proof.get("record_lines_before_replay") == proof.get("record_lines_after_replay")
        )
    return {"case": case, "final_status": final, "as_designed": as_designed}


def _may_have_run(st: Dict[str, Any]) -> bool:
    """The record says this action may have reached the instrument."""
    return st.get("state") == "uncertain" or st.get("executed") in ("maybe", "yes")


def _lost_reply_reason(st: Dict[str, Any]) -> str:
    if st.get("state") == "uncertain":
        seq = _seqs(st.get("intent_seqs"))
        return (
            f"Intent seq {seq} is recorded but no reply or outcome line came back, so the "
            "transfer may have dispensed, and the restarted adapter has no record of it. "
            "Running it again could dispense twice (SLK-102)."
        )
    return (
        f"The record says the transfer failed with executed {st.get('executed')}, so it may "
        "have dispensed, and its reply was lost. Nothing measured the plate. Running it again "
        "could dispense twice (SLK-102), so a person must check."
    )


async def run_slice(
    cases: Tuple[str, ...], base: Path, out: Printer, fault: str = FAULTS[0]
) -> Tuple[int, List[Dict[str, Any]]]:
    """Run the cases in order. Returns (exit code, verdicts)."""
    out("plr-mcp slice: simulation only (chatterbox); every input is a fictional fixture")
    out(f"run folder: {relative(base)}")
    out()
    verdicts = []
    for i, case in enumerate(cases, start=1):
        verdicts.append(await run_case(case, base, out, fault, i, len(cases)))
        out()
    ok = all(v["as_designed"] for v in verdicts)
    listed = ", ".join(f"{v['case']} {v['final_status']}" for v in verdicts)
    out(f"Behaved as designed: {'yes' if ok else 'NO'} ({listed})")
    return (0 if ok else 1), verdicts
