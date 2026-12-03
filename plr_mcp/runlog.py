"""Append-only, hash-chained run record for state-changing tool calls.

Turned on by PLR_MCP_RUN_DIR. Each state-changing tool call that runs writes 2
lines to <run dir>/run_record.jsonl: an intent line before anything executes
and an outcome line after. Every line carries the sha256 of the line before it
(prev_hash) and its own hash over its canonical JSON without the hash field, so
an edited, removed, or reordered line breaks the chain. Each line is flushed
and fsynced (F_FULLFSYNC on macOS) before the tool goes on.

A line that is not JSON (a torn line: a crash cut a write short, or an edit) is
skipped when the record is read, so reading never breaks. When such lines end
the record, the record cannot show what they said, so the chain is reported
broken and the run is held for a person. The only way past a torn line is a
line written after it by a server that was still running its own action (its
outcome line): that line seals the fragment, by listing its sha256 in
`sealed`.

The record is also what makes an action_id run at most once. Under an
exclusive file lock (so 2 calls, or 2 server processes, cannot both claim the
same action_id) begin() reads the record and decides:

  * the hash chain does not verify, or the record ends in a torn line: run
    nothing, because the record no longer proves what ran (fail closed);
  * a completed outcome: do not run it, replay the recorded outcome;
  * an intent line with no outcome line ("uncertain"), or a failed outcome
    whose executed is "maybe" or "yes": do not run it; a person must check;
  * any liquid-handling action in the record is uncertain, or failed after it
    may have executed: the run is on hold, so no other call runs either;
  * the action_id was used for a different call, and that call may have run:
    refuse it;
  * otherwise (no line for the action_id, or a failed outcome with executed
    "no", whatever its arguments were): run it and write the intent line.

A call that is replayed, or that begin() refuses, writes no line, so an
action_id never has more than 1 attempt that may have executed. Action IDs are
shared by every server started on the same run directory, across sessions and
restarts.

In 1 server, a call that begin() let run may then wait its turn on the liquid
handler. When its turn comes, hold_reason() reads the record again: if the run
went on hold meanwhile, the call runs nothing, and its outcome line says
executed "no".
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, FrozenSet, Iterable, Iterator, List, Optional, Set, Tuple

if sys.platform != "win32":
    import fcntl

RECORD_FILE = "run_record.jsonl"
STEP_LOCK_FILE = ".expert_call.lock"
GENESIS_HASH = "0" * 64
ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$"
_ID_RE = re.compile(ID_PATTERN)
# Tools that can move liquid. An unfinished attempt of one puts the run on hold.
LIQUID_TOOLS = frozenset(
    {
        "plr_transfer",
        "plr_aspirate",
        "plr_dispense",
        "plr_pick_up_tips",
        "plr_drop_tips",
        "plr_run_pcr_enrichment_round1",  # its script moves liquid too
    }
)
# Tools that take an action_id and move nothing. An unfinished attempt of one blocks
# only its own action_id.
STILL_TOOLS = frozenset({"plr_expert_call"})


class RecordBroken(RuntimeError):
    """The run record cannot be extended safely (its last line was edited)."""


def _durable(fd: int) -> None:
    """Flush fd to stable storage. On macOS os.fsync leaves data in the drive's
    write cache, so use F_FULLFSYNC there (falling back to os.fsync)."""
    if sys.platform == "darwin":
        try:
            fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
            return
        except OSError:
            pass
    os.fsync(fd)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def check_id(value: str, what: str = "action_id") -> str:
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise ValueError(
            f"invalid {what} {value!r}: use 1 to 64 letters, digits, '.', '_', ':' or '-', "
            "starting with a letter or digit"
        )
    return value


def new_action_id() -> str:
    return f"auto-{uuid.uuid4().hex[:12]}"


def canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def line_hash(line: Dict[str, Any]) -> str:
    """sha256 over the canonical JSON of the line without its hash field."""
    return hashlib.sha256(
        canonical_json({k: v for k, v in line.items() if k != "hash"})
    ).hexdigest()


def short_result(result: Any, limit: int = 300) -> Any:
    """Keep the small top-level fields of a tool result; name the large ones."""
    if not isinstance(result, dict):
        return result
    out: Dict[str, Any] = {}
    for key, value in result.items():
        size = len(json.dumps(value, default=repr))
        out[key] = value if size <= limit else f"(omitted, {size} chars)"
    return out


def _load(raw: bytes) -> Optional[Dict[str, Any]]:
    try:
        obj = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return obj if isinstance(obj, dict) else None


def _entries(data: bytes) -> List[Tuple[int, Optional[Dict[str, Any]], bytes]]:
    """(file line number, parsed line or None, raw bytes) for each non-blank line."""
    return [
        (number, _load(raw), raw)
        for number, raw in enumerate(data.split(b"\n"), start=1)
        if raw.strip()
    ]


def _whole(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _line_problem(line: Dict[str, Any], prev: str, prev_seq: int) -> Optional[str]:
    seq = line.get("seq")
    if line.get("prev_hash") != prev:
        return "prev_hash does not match the hash of the line before"
    if line.get("hash") != line_hash(line):
        return "hash does not match the line content (the line was changed)"
    if _whole(seq) is None:
        return f"seq {seq!r} is not a whole number"
    if seq != prev_seq + 1:
        return f"seq jumps from {prev_seq} to {seq}"
    return None


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


@dataclass
class RecordCheck:
    """The record as read from disk, and whether its hash chain verifies."""

    lines: List[Dict[str, Any]]
    torn: List[int]  # file line numbers that are not record lines
    chain_ok: bool = True
    first_break_seq: Optional[int] = None
    first_break_line: Optional[int] = None  # file line number
    break_reason: Optional[str] = None

    def _broken(self, seq: Any, line: int, reason: str) -> "RecordCheck":
        self.chain_ok, self.first_break_seq = False, _whole(seq)
        self.first_break_line, self.break_reason = line, reason
        return self

    @property
    def where(self) -> str:
        seq = f", seq {self.first_break_seq}" if self.first_break_seq is not None else ""
        return f"line {self.first_break_line}{seq}"


def check_record(data: bytes) -> RecordCheck:
    """Parse the record and verify the chain over every line, torn lines included.

    A torn line passes only when the record line right after it seals it. Torn
    lines at the end break the check too: a crash fragment and an edit (1
    changed byte is enough) look the same, and either way the record cannot
    show what the line said, so a person must check.
    """
    entries = _entries(data)
    check = RecordCheck(
        lines=[o for _, o, _ in entries if o is not None],
        torn=[n for n, o, _ in entries if o is None],
    )
    prev, prev_seq = GENESIS_HASH, 0
    torn: List[Tuple[int, bytes]] = []
    for number, line, raw in entries:
        if line is None:
            torn.append((number, raw))
            continue
        if torn:
            if line.get("sealed") != [_sha256(r) for _, r in torn]:
                return check._broken(
                    None,
                    torn[0][0],
                    "a line that is not a record line sits in the middle and the next line "
                    "does not seal it as a crash fragment (the record was edited)",
                )
            torn = []
        problem = _line_problem(line, prev, prev_seq)
        if problem:
            return check._broken(line.get("seq"), number, problem)
        prev, prev_seq = line["hash"], line["seq"]
    if torn:
        return check._broken(
            None,
            torn[0][0],
            "the record ends in a line that is not a record line (a crash cut the last write "
            "short, or the line was edited), so the record cannot show what it said",
        )
    return check


@dataclass
class ActionView:
    """What the record holds for 1 action_id."""

    action_id: str
    state: str = "not_seen"  # not_seen | completed | failed | uncertain
    executed: Optional[str] = None
    intents: List[Dict[str, Any]] = field(default_factory=list)
    outcomes: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def last_outcome(self) -> Optional[Dict[str, Any]]:
        return self.outcomes[-1] if self.outcomes else None

    @property
    def may_run(self) -> bool:
        return self.state == "not_seen" or (self.state == "failed" and self.executed == "no")

    @property
    def moves_nothing(self) -> bool:
        return bool(self.intents) and self.intents[-1].get("tool") in STILL_TOOLS

    @property
    def holds(self) -> bool:
        """True when a person must check before this action, or the run, goes on."""
        if self.moves_nothing:
            return False
        return self.state == "uncertain" or (self.state == "failed" and self.executed != "no")

    @property
    def possible_executions(self) -> int:
        """Attempts that may have executed: outcomes with executed yes or maybe,
        plus a last intent line that has no outcome."""
        done = sum(1 for o in self.outcomes if o.get("executed") in ("yes", "maybe"))
        return done + (1 if self.state == "uncertain" else 0)

    def describe(self) -> str:
        last = self.intents[-1] if self.intents else {}
        if self.state == "uncertain":
            what = f"intent seq {last.get('seq')} and no outcome line"
        else:
            what = f"failed with executed={self.executed}"
        return f"action_id {self.action_id!r} ({last.get('tool')}, {what})"


def _view(action_id: str, mine: List[Dict[str, Any]]) -> ActionView:
    """The ActionView for 1 action_id from its own lines, in record order."""
    view = ActionView(action_id=action_id)
    view.intents = [ln for ln in mine if ln.get("phase") == "intent"]
    view.outcomes = [ln for ln in mine if ln.get("phase") == "outcome"]
    if not mine:
        return view
    last = mine[-1]
    if last.get("phase") == "intent":
        view.state, view.executed = "uncertain", "maybe"
    else:
        view.state = "completed" if last.get("status") == "completed" else "failed"
        view.executed = last.get("executed")
    return view


def action_view(lines: List[Dict[str, Any]], action_id: str) -> ActionView:
    return _view(action_id, [ln for ln in lines if ln.get("action_id") == action_id])


def holding(lines: List[Dict[str, Any]], ignore: Iterable[str] = ()) -> List[ActionView]:
    """The liquid-handling actions that put the run on hold: uncertain, or failed
    after they may have executed. IDs in `ignore` (running in this server
    right now, so not lost) are left out. 1 pass over the record."""
    groups: Dict[str, List[Dict[str, Any]]] = {}
    liquid: Set[str] = set()
    for ln in lines:
        aid = ln.get("action_id")
        if isinstance(aid, str):
            groups.setdefault(aid, []).append(ln)
            if ln.get("tool") in LIQUID_TOOLS:
                liquid.add(aid)
    skip = set(ignore)
    views = [_view(aid, mine) for aid, mine in groups.items() if aid in liquid and aid not in skip]
    return [v for v in views if v.holds]


def _unblock(run_dir: str) -> str:
    return (
        f"To go on after the check, a person moves the run directory {run_dir} aside (or "
        "points PLR_MCP_RUN_DIR at a new folder) and restarts the plr-mcp server (in Claude "
        "Code: reconnect it from /mcp, or start a new session). The new record knows none of "
        "the old action IDs, so never re-send an ID from the old record: it would run again. "
        "A tool to clear a hold is proposed, not built."
    )


def broken_message(check: RecordCheck, run_dir: str) -> str:
    return (
        f"the run record does not verify ({check.where}: {check.break_reason}), so it can no "
        "longer prove that each action ran at most once. Not executed: no state-changing call "
        "runs on this run directory until a person checks the plate and the record "
        f"(plr_run_log shows the break). {_unblock(run_dir)}"
    )


def hold_message(held: List[ActionView], run_dir: str) -> str:
    return (
        f"this run directory is on hold: {'; '.join(v.describe() for v in held)}, whose "
        "commands may have reached the instrument. "
        "Not executed: no state-changing call runs on this run directory until a person "
        "checks the plate. (An action with no outcome line may also still be running in "
        "another server process; plr_action_status shows when it finishes, and the hold "
        f"lifts if its outcome line arrives.) {_unblock(run_dir)}"
    )


@dataclass
class Begin:
    """begin()'s decision for 1 call: run, replay, or refuse."""

    decision: str  # run | replay | refuse
    action_id: str
    intent: Optional[Dict[str, Any]] = None
    view: Optional[ActionView] = None
    message: str = ""


class RunLog:
    """The run record in 1 run directory, shared by every server started on it."""

    def __init__(self, run_dir: str, run_id: Optional[str] = None) -> None:
        import pylabrobot

        from . import __version__

        self.run_dir = os.path.abspath(run_dir)
        os.makedirs(self.run_dir, exist_ok=True)
        self.path = os.path.join(self.run_dir, RECORD_FILE)
        self.run_id = check_id(run_id, "run_id") if run_id else f"run-{_stamp()}"
        # The random part keeps 2 servers apart even if they start in the same second
        # with the same process ID, as 2 containers can.
        self.session = f"{_stamp()}-pid{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self.versions = {
            "plr_mcp": __version__,
            "pylabrobot": getattr(pylabrobot, "__version__", "unknown"),
        }
        self._in_flight: Set[str] = set()

    @classmethod
    def from_env(cls, env: Optional[Dict[str, str]] = None) -> Optional["RunLog"]:
        env = dict(os.environ) if env is None else env
        run_dir = env.get("PLR_MCP_RUN_DIR", "").strip()
        if not run_dir:
            return None
        return cls(run_dir, run_id=env.get("PLR_MCP_RUN_ID", "").strip() or None)

    def _read(self) -> bytes:
        if not os.path.exists(self.path):
            return b""
        with open(self.path, "rb") as f:
            return f.read()

    def check(self) -> RecordCheck:
        """Read the record and verify its chain, torn lines included."""
        return check_record(self._read())

    @property
    def in_flight(self) -> FrozenSet[str]:
        """action_ids this server is running right now (intent written, no outcome yet)."""
        return frozenset(self._in_flight)

    @contextmanager
    def _locked(self) -> Iterator[int]:
        """Open the record for append under an exclusive lock (POSIX flock)."""
        created = not os.path.exists(self.path)
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            if sys.platform != "win32":
                fcntl.flock(fd, fcntl.LOCK_EX)
            if created and sys.platform != "win32":
                dir_fd = os.open(self.run_dir, os.O_RDONLY)
                try:
                    _durable(dir_fd)
                finally:
                    os.close(dir_fd)
            yield fd
        finally:
            os.close(fd)  # closing the descriptor releases the lock

    @contextmanager
    def one_step(self) -> Iterator[None]:
        """Let 1 expert-call step run at a time on this run directory, across servers.

        Hold this from before begin() until finish() returns, so that each step
        reads every step before it. It locks a file of its own (POSIX flock),
        not the record, which begin() and finish() lock themselves. Do not wait
        on anything while holding it: a 2nd step in this server would deadlock.
        A server that stops releases it. If one is paused during a step, another
        server that asks for a step answers nothing until the first one goes on.
        """
        if sys.platform == "win32":
            yield
            return
        fd = os.open(os.path.join(self.run_dir, STEP_LOCK_FILE), os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)  # closing the descriptor releases the lock

    def _append(self, fd: int, fields: Dict[str, Any], data: Optional[bytes] = None) -> Dict:
        """Append 1 line (call with the lock held). Returns the line written.

        `data` is the record as the caller read it under the same lock."""
        if data is None:
            data = self._read()
        entries = _entries(data)
        # Torn lines at the end (from a crash) are sealed by this line: it lists
        # their sha256, so a reader can tell them from lines added by hand.
        torn: List[str] = []
        for _, obj, raw in reversed(entries):
            if obj is not None:
                break
            torn.insert(0, _sha256(raw))
        sealed: Dict[str, Any] = {"sealed": torn} if torn else {}
        # End a torn last line, so the new line stands alone.
        start = b"\n" if data and not data.endswith(b"\n") else b""
        lines = [o for _, o, _ in entries if o is not None]
        last = lines[-1] if lines else None
        last_seq = _whole(last.get("seq")) if last else 0
        if last_seq is None:
            raise RecordBroken(
                "the last line of the run record has no whole-number seq (it was edited); "
                "nothing more is written. Hold the run for a person."
            )
        line: Dict[str, Any] = {
            "seq": last_seq + 1,
            "time": _utc_now(),
            "run_id": self.run_id,
            "session": self.session,
            **fields,
            **sealed,
            "versions": self.versions,
            "prev_hash": last.get("hash") if last else GENESIS_HASH,
        }
        line["hash"] = line_hash(line)
        os.write(fd, start + json.dumps(line, ensure_ascii=True).encode() + b"\n")
        _durable(fd)
        return line

    def begin(
        self,
        tool: str,
        arguments: Dict[str, Any],
        action_id: str,
        backend: str,
        simulated: bool,
    ) -> Begin:
        """Decide under the lock whether this call may run; if so, write its intent."""
        check_id(action_id)
        if action_id in self._in_flight:
            return Begin(
                "refuse",
                action_id,
                message=f"action_id {action_id!r} is already running in this server; "
                "not executed again.",
            )
        with self._locked() as fd:
            data = self._read()
            check = check_record(data)
            if not check.chain_ok:
                return Begin("refuse", action_id, message=broken_message(check, self.run_dir))
            lines = check.lines
            view = action_view(lines, action_id)
            if view.intents and not view.may_run:  # an attempt that never ran uses up nothing
                used = view.intents[-1]
                if used.get("tool") != tool or used.get("arguments") != arguments:
                    return Begin(
                        "refuse",
                        action_id,
                        view=view,
                        message=f"action_id {action_id!r} was already used for a different "
                        f"call ({used.get('tool')} {used.get('arguments')}); not executed.",
                    )
            if view.state == "completed":
                return Begin("replay", action_id, view=view)
            if not view.may_run:
                last = view.intents[-1]
                if view.moves_nothing and view.state == "uncertain":
                    why = (
                        f"intent line seq {last.get('seq')} has no outcome line (still running "
                        "in another server process, or its server stopped). Not executed again. "
                        "This step moves nothing, so it does not hold the run: use a new "
                        "action_id."
                    )
                elif view.state == "uncertain":
                    why = (
                        f"intent line seq {last.get('seq')} has no outcome line, so the outcome "
                        "is uncertain (still running in another server process, or the reply was "
                        "lost after it may have dispensed). Not executed again. Ask "
                        "plr_action_status again; while it stays uncertain, hold the run."
                    )
                else:
                    why = (
                        f"an earlier attempt failed with executed={view.executed!r}, so it may "
                        "have dispensed. Not executed again. Hold the run until a person checks "
                        "the plate."
                    )
                return Begin(
                    "refuse", action_id, view=view, message=f"action_id {action_id!r}: {why}"
                )
            held = holding(lines, ignore=self._in_flight)
            if held:
                return Begin("refuse", action_id, message=hold_message(held, self.run_dir))
            intent = self._append(
                fd,
                {
                    "action_id": action_id,
                    "tool": tool,
                    "arguments": arguments,
                    "phase": "intent",
                    "status": "started",
                    "executed": "no",
                    "result": None,
                    "simulated": simulated,
                    "backend": backend,
                },
                data,
            )
        self._in_flight.add(action_id)
        return Begin("run", action_id, intent=intent)

    def hold_reason(self) -> Optional[str]:
        """Read the record again under the lock: why no call may run now, or None.

        For a call that begin() let run and that then waited its turn on the
        liquid handler: a call that ran meanwhile may have put the run on hold,
        or the record may no longer verify. As in begin(), the calls this
        server is running are left out.
        """
        with self._locked():
            check = check_record(self._read())
        if not check.chain_ok:
            return broken_message(check, self.run_dir)
        held = holding(check.lines, ignore=self._in_flight)
        return hold_message(held, self.run_dir) if held else None

    def finish(
        self,
        intent: Dict[str, Any],
        status: str,
        executed: str,
        result: Any,
        backend: str,
        simulated: bool,
    ) -> Dict[str, Any]:
        """Write the outcome line for an intent that begin() wrote."""
        try:
            with self._locked() as fd:
                return self._append(
                    fd,
                    {
                        "action_id": intent["action_id"],
                        "tool": intent["tool"],
                        "arguments": intent["arguments"],
                        "phase": "outcome",
                        "status": status,
                        "executed": executed,
                        "result": short_result(result),
                        "simulated": simulated,
                        "backend": backend,
                    },
                )
        finally:
            self._in_flight.discard(intent["action_id"])
