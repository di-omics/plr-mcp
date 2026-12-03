"""Clean stdio, the backend lock, the run record, and the action_id rules.

Chatterbox only: no hardware backend is ever started. Tests that cross a server
restart drive the real stdio transport with the mcp SDK client.
"""

import asyncio
import datetime
import json
import os
import queue
import subprocess
import sys
import threading

import anyio
import pylabrobot.liquid_handling.backends as backends
import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.server.fastmcp.exceptions import ToolError
from pylabrobot.liquid_handling.backends import LiquidHandlerChatterboxBackend

from plr_mcp.lab import Lab
from plr_mcp import runlog
from plr_mcp.protocols import PCR_ENRICHMENT_ROUND1_SCRIPT
from plr_mcp.runlog import RECORD_FILE, RunLog, check_record, line_hash

TRANSFER = {"source": "A1:H1", "dest": "A12:H12", "volume": 50}
PCR = "plr_run_pcr_enrichment_round1"


def run(coro):
    return asyncio.run(coro)


def server_env(**extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PLR_MCP_")}
    env["PLR_MCP_BACKEND"] = "chatterbox"
    env.update(extra)
    return env


async def stdio_calls(run_dir, calls, errlog, fault=None, env=None):
    """Start 1 server on run_dir, make the calls in order, return the results.

    A call that gets no reply (the simulated fault) is returned as the exception.
    """
    extra = {"PLR_MCP_RUN_DIR": str(run_dir), "PLR_MCP_RUN_ID": "test-run", **(env or {})}
    if fault:
        extra["PLR_MCP_SIM_FAULT"] = fault
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "plr_mcp.server"], env=server_env(**extra)
    )
    out = []
    with open(errlog, "a") as err:
        async with stdio_client(params, errlog=err) as (read, write):
            timeout = datetime.timedelta(seconds=30)
            async with ClientSession(read, write, read_timeout_seconds=timeout) as session:
                await session.initialize()
                for tool, args in calls:
                    try:
                        out.append(await session.call_tool(tool, args))
                    except Exception as exc:
                        out.append(exc)
                        break
    return out


def read_lines(path):
    return check_record(path.read_bytes()).lines


def lines_for(run_dir, action_id):
    return [ln for ln in read_lines(run_dir / RECORD_FILE) if ln["action_id"] == action_id]


def pcr_script(tmp_path, transfer="pass", volume="5.0"):
    """Write a stand-in for the operator's PCR1 script and return its folder."""
    folder = tmp_path / "scripts"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / PCR_ENRICHMENT_ROUND1_SCRIPT).write_text(
        "import asyncio\nimport os\n\n"
        f"VOL_PCR1_MASTER_MIX = {volume}\n\n\n"
        "async def assign_deck(lh):\n    return {}\n\n\n"
        "async def transfer_pcr1_master_mix(lh, r, discard_tips=True, tip_col=1):\n"
        f"    {transfer}\n"
    )
    return folder


def star_stand_in(events, connects=lambda: "wrapper connects", setup_seconds=0.0):
    """A chatterbox backend in STARBackend's place, so nothing reaches a USB port."""

    class StandInSTAR(LiquidHandlerChatterboxBackend):
        def __init__(self):
            super().__init__(num_channels=8)
            events.append(connects())

        async def setup(self, **kwargs):  # the real one takes skip_autoload
            await super().setup()
            await asyncio.sleep(setup_seconds)

        async def park_iswap(self):
            events.append("iSWAP parked")

        async def stop(self):
            await asyncio.sleep(0.01)  # the real one waits on its USB layer
            events.append("wrapper link closed")
            await super().stop()

    return StandInSTAR


# --------------------------------------------------------------- A clean stdio


def test_stdout_carries_only_mcp_messages_over_10_transfers(tmp_path):
    """Before the fix, chatterbox prints broke the session at the 3rd transfer."""
    errlog = tmp_path / "stderr.log"
    with open(errlog, "w") as err:
        proc = subprocess.Popen(
            [sys.executable, "-m", "plr_mcp.server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=err,
            env=server_env(),
            text=True,
            encoding="utf-8",
        )
    lines: "queue.Queue" = queue.Queue()
    threading.Thread(
        target=lambda: [lines.put(ln) for ln in proc.stdout] + [lines.put(None)], daemon=True
    ).start()
    not_json = []

    def request(rid, method, params):
        msg = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
        while True:
            line = lines.get(timeout=30)
            assert line is not None, "server closed stdout"
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                not_json.append(line)
                continue
            if obj.get("id") == rid:
                return obj

    try:
        request(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                  "clientInfo": {"name": "test", "version": "0"}})  # fmt: skip
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        proc.stdin.write("\n")
        request(2, "tools/call", {"name": "plr_setup_deck", "arguments": {}})
        replies = [
            request(3 + i, "tools/call", {"name": "plr_transfer", "arguments": TRANSFER})
            for i in range(10)
        ]
    finally:
        proc.kill()
        proc.wait()
    assert not_json == []
    assert all(r["result"]["isError"] is False for r in replies)
    # The prints were moved to stderr, not lost.
    assert errlog.read_text().count("Dispensing") == 10


# ------------------------------------------------------------- B backend lock


def test_the_ot2_host_is_fixed_at_start_too(monkeypatch):
    from plr_mcp import server

    monkeypatch.setattr(server, "SERVER_HOST", "10.0.0.5")
    with pytest.raises(server.BackendNotAllowed, match="host '10.0.0.9' refused"):
        server.check_host("ot2", "10.0.0.9")
    server.check_host("ot2", "10.0.0.5")
    server.check_host("ot2", None)
    server.check_host("chatterbox", "10.0.0.9")  # ignored by non-ot2 backends
    # On this chatterbox server a host argument never reaches the Lab, so a later
    # call cannot carry it onto an ot2 Lab either.
    monkeypatch.setattr(server, "LAB", Lab(backend="chatterbox"))
    run(server.mcp.call_tool("plr_setup_deck", {"host": "192.0.2.1"}))
    assert server.LAB.backend == "chatterbox" and server.LAB.host == "10.0.0.5"


def test_setup_deck_refuses_a_backend_the_server_was_not_started_with():
    from plr_mcp import server

    assert server.SERVER_BACKEND == "chatterbox"
    before = server.LAB
    for bad in ("star", "ot2", "evo"):
        with pytest.raises(ToolError, match="refused"):
            run(server.mcp.call_tool("plr_setup_deck", {"backend": bad}))
        assert server.LAB is before  # nothing was built, so nothing connected
    server.check_backend(None)
    server.check_backend("chatterbox")
    with pytest.raises(server.BackendNotAllowed):
        server.check_backend("star")  # the same check guards the PCR tool's backend


def test_a_pcr_run_on_star_closes_the_servers_own_link_first(monkeypatch, tmp_path):
    """The wrapper opens a new STAR connection for the script, so the server's link
    closes right before the wrapper connects, and only then."""
    from plr_mcp import server

    events = []

    class OpenLink:
        async def stop(self):
            events.append("server link closed")

    def server_link():
        return f"wrapper connects, server link open: {server.LAB.lh is not None}"

    monkeypatch.setattr(backends, "STARBackend", star_stand_in(events, server_link))
    monkeypatch.setattr(server, "SERVER_BACKEND", "star")
    lab = Lab(backend="star")  # built only: nothing connects
    monkeypatch.setattr(server, "LAB", lab)
    star = {"backend": "star", "mode": "pcr1-mm", "confirm": True}

    def arm(lab, scripts):
        events.clear()
        lab.lh, lab._homed = OpenLink(), True
        monkeypatch.setenv("PLR_MCP_STARLAB_DIR", str(scripts))
        return lab.lh

    arm(lab, pcr_script(tmp_path))
    res = run(server.mcp.call_tool(PCR, star))[1]
    assert events == [
        "server link closed",
        "wrapper connects, server link open: False",
        "iSWAP parked",
        "wrapper link closed",
    ]
    assert lab.lh is None and lab._homed is False
    assert "approves plr_setup_deck with home=true" in res["notes"][-1]

    # A call stopped before the wrapper connects leaves the link and the homed state:
    # no confirm=true, no script, or a script whose transfer contract is incomplete.
    link = arm(lab, pcr_script(tmp_path))
    assert run(server.mcp.call_tool(PCR, {**star, "confirm": False}))[1]["ok"] is False
    assert (events, lab.lh, lab._homed) == ([], link, True)
    link = arm(lab, tmp_path / "no-scripts-here")
    with pytest.raises(ToolError, match="validated script not found"):
        run(server.mcp.call_tool(PCR, star))
    assert (events, lab.lh, lab._homed) == ([], link, True)
    link = arm(lab, pcr_script(tmp_path / "incomplete", volume="None"))
    with pytest.raises(ToolError, match="positive VOL_PCR1_MASTER_MIX"):
        run(server.mcp.call_tool(PCR, star))
    assert (events, lab.lh, lab._homed) == ([], link, True)

    # A chatterbox deck on a star server holds no STAR link: it stays, with no note.
    chatterbox = Lab(backend="chatterbox")
    monkeypatch.setattr(server, "LAB", chatterbox)
    link = arm(chatterbox, pcr_script(tmp_path))
    res = run(server.mcp.call_tool(PCR, star))[1]
    assert events == [
        "wrapper connects, server link open: True",
        "iSWAP parked",
        "wrapper link closed",
    ]
    assert chatterbox.lh is link and not res.get("notes")


def test_a_held_run_refuses_the_pcr_call_before_closing_the_link(recorded, tmp_path, monkeypatch):
    events = []

    class OpenLink:
        async def stop(self):
            events.append("server link closed")

    async def wrapper(before_connect=None, **kwargs):
        events.append("wrapper ran")
        await before_connect()
        return {"ok": True}

    monkeypatch.setenv("PLR_MCP_STARLAB_DIR", str(pcr_script(tmp_path)))
    monkeypatch.setattr(recorded, "SERVER_BACKEND", "star")
    monkeypatch.setattr(recorded, "LAB", Lab(backend="star"))  # built only: nothing connects
    monkeypatch.setattr(recorded, "_run_pcr_enrichment_round1", wrapper)
    recorded.LAB.lh = OpenLink()
    other = RunLog(str(tmp_path), run_id="other-run")  # another server's unfinished move
    other.begin("plr_transfer", {**TRANSFER, "tips": None}, "T1", "chatterbox", True)
    with pytest.raises(ToolError, match="on hold"):
        run(recorded.mcp.call_tool(PCR, {"backend": "star", "confirm": True}))
    assert events == [] and recorded.LAB.lh is not None


@pytest.mark.parametrize("cut_off_in", ["setup", "transfer"])
def test_a_cancelled_pcr_run_on_star_still_closes_its_link(tmp_path, monkeypatch, cut_off_in):
    """The MCP SDK cancels a request's scope when the client cancels it or goes away."""
    from plr_mcp import protocols

    events = []
    setup_seconds = 30.0 if cut_off_in == "setup" else 0.0
    monkeypatch.setattr(backends, "STARBackend", star_stand_in(events, setup_seconds=setup_seconds))
    monkeypatch.setenv("PLR_MCP_STARLAB_DIR", str(pcr_script(tmp_path, "await asyncio.sleep(30)")))

    async def go():
        with anyio.CancelScope() as scope:  # how the SDK runs each request

            async def cancel_soon():
                await anyio.sleep(0.5)
                events.append("cancelled")
                scope.cancel()

            async with anyio.create_task_group() as tg:
                tg.start_soon(cancel_soon)
                await protocols.run_pcr_enrichment_round1(
                    backend="star", mode="pcr1-mm", confirm=True
                )

    started = datetime.datetime.now()
    anyio.run(go)
    assert (datetime.datetime.now() - started).total_seconds() < 10
    # The link is released, and nothing new moves after the cancel (no iSWAP park).
    assert events == ["wrapper connects", "cancelled", "wrapper link closed"]


def test_calls_that_use_the_liquid_handler_take_turns(recorded, tmp_path, monkeypatch):
    """The SDK runs requests concurrently; a probe or a deck setup waits for a move."""
    events = []
    lab = recorded.LAB
    monkeypatch.setattr(recorded, "_LIQUID_HANDLER", asyncio.Lock())  # bound to this test's loop

    async def slow_transfer(*args, **kwargs):
        events.append("transfer starts")
        await asyncio.sleep(1.0)
        events.append("transfer ends")
        return {"ok": True, "simulated": True}

    async def connect_check():
        events.append("connect_check runs")
        return {"ok": True, "simulated": True}

    real_setup = lab.setup_deck

    async def setup_deck(**kwargs):
        events.append("setup_deck runs")
        return await real_setup(**kwargs)

    async def heater_shaker(*args, **kwargs):
        events.append("heater-shaker runs")
        return {"ok": True, "simulated": True}

    for name, fake in [
        ("transfer", slow_transfer),
        ("connect_check", connect_check),
        ("setup_deck", setup_deck),
        ("heater_shaker", heater_shaker),
    ]:
        monkeypatch.setattr(lab, name, fake)

    async def go():
        call = recorded.mcp.call_tool
        move = asyncio.create_task(call("plr_transfer", {**TRANSFER, "action_id": "t-1"}))
        await asyncio.sleep(0.1)  # the transfer is under way
        waiting = asyncio.create_task(call("plr_transfer", {**TRANSFER, "action_id": "t-2"}))
        await asyncio.sleep(0.05)
        waiting.cancel()  # cancelled while it waits for its turn
        await asyncio.gather(
            move,
            waiting,
            call("plr_connect_check", {}),
            call("plr_setup_deck", {}),
            call("plr_heater_shaker", {"action": "set_temperature", "temperature": 37}),
            return_exceptions=True,
        )

    run(go())
    # The heater-shaker uses no liquid handler, so it does not wait.
    assert events[:3] == ["transfer starts", "heater-shaker runs", "transfer ends"]
    assert sorted(events[3:]) == ["connect_check runs", "setup_deck runs"]
    # The transfer that never got its turn ran nothing, so it holds nothing.
    status = run(recorded.mcp.call_tool("plr_action_status", {"action_id": "t-2"}))[1]
    assert (status["state"], status["executed"], status["hold"]) == ("failed", "no", False)


def test_a_call_that_waited_is_refused_if_the_run_went_on_hold(recorded, tmp_path, monkeypatch):
    """A move or a deck setup queued behind a PCR run that fails part-way never runs."""
    monkeypatch.setattr(recorded, "_LIQUID_HANDLER", asyncio.Lock())  # bound to this test's loop
    scripts = pcr_script(tmp_path, "await asyncio.sleep(0.5); raise RuntimeError('part-way')")
    monkeypatch.setenv("PLR_MCP_STARLAB_DIR", str(scripts))

    async def go():
        call = recorded.mcp.call_tool
        await call("plr_setup_deck", {})
        await call("plr_pick_up_tips", {"wells": "A1:H1", "action_id": "tips-1"})
        handler = recorded.LAB.lh
        pcr = asyncio.create_task(call(PCR, {"mode": "pcr1-mm", "action_id": "pcr-1"}))
        await asyncio.sleep(0.1)  # the PCR run has the liquid handler
        move = call("plr_aspirate", {"wells": "A1:H1", "volume": 10, "action_id": "asp-1"})
        setup = call("plr_setup_deck", {})
        return handler, await asyncio.gather(pcr, move, setup, return_exceptions=True)

    handler, (pcr_result, move_result, setup_result) = run(go())
    assert isinstance(pcr_result, ToolError) and "part-way" in str(pcr_result)
    for refused in (move_result, setup_result):
        assert isinstance(refused, ToolError) and "on hold" in str(refused)
    assert recorded.LAB.lh is handler  # the deck was not set up again
    # Both were let in while the PCR run was under way; neither ran once it held the run.
    lines = read_lines(tmp_path / RECORD_FILE)[4:]
    assert [(ln["tool"], ln["phase"], ln["status"], ln["executed"]) for ln in lines] == [
        (PCR, "intent", "started", "no"),
        ("plr_aspirate", "intent", "started", "no"),
        ("plr_setup_deck", "intent", "started", "no"),
        (PCR, "outcome", "failed", "maybe"),
        ("plr_aspirate", "outcome", "failed", "no"),
        ("plr_setup_deck", "outcome", "failed", "no"),
    ]
    status = run(recorded.mcp.call_tool("plr_action_status", {"action_id": "asp-1"}))[1]
    assert (status["state"], status["executed"]) == ("failed", "no")
    assert status["held_by"] == ["pcr-1"] and status["device_record"] == []


def test_a_dry_run_on_a_star_server_is_recorded_as_chatterbox(recorded, tmp_path, monkeypatch):
    """The record names the backend a call ran on, not only the server's."""
    monkeypatch.setattr(recorded, "SERVER_BACKEND", "star")
    monkeypatch.setattr(recorded, "LAB", Lab(backend="star"))  # built only: nothing connects
    monkeypatch.setenv("PLR_MCP_STARLAB_DIR", str(pcr_script(tmp_path)))
    run(recorded.mcp.call_tool(PCR, {"mode": "pcr1-mm", "action_id": "dry-1"}))
    run(recorded.mcp.call_tool("plr_setup_deck", {"backend": "chatterbox"}))
    run(recorded.mcp.call_tool("plr_transfer", {**TRANSFER, "action_id": "t-1"}))
    lines = read_lines(tmp_path / RECORD_FILE)
    assert [ln["tool"] for ln in lines[::2]] == [PCR, "plr_setup_deck", "plr_transfer"]
    assert {(ln["backend"], ln["simulated"]) for ln in lines} == {("chatterbox", True)}


def test_tool_calls_record_nothing_without_a_run_dir():
    from plr_mcp import server

    assert server.RUNLOG is None
    lab = Lab(backend="chatterbox")
    server.LAB, before = lab, server.LAB
    try:
        run(server.mcp.call_tool("plr_setup_deck", {}))
        res = run(server.mcp.call_tool("plr_transfer", {**TRANSFER, "action_id": "x-1"}))[1]
        assert res["ok"] is True and res["action_id"] is None and res["record_seqs"] is None
        assert run(server.mcp.call_tool("plr_run_log", {}))[1]["recording"] is False
    finally:
        server.LAB = before


@pytest.fixture
def recorded(tmp_path, monkeypatch):
    """The in-process server with a run record in tmp_path and a fresh Lab."""
    from plr_mcp import server

    monkeypatch.setattr(server, "RUNLOG", RunLog(str(tmp_path), run_id="test-run"))
    monkeypatch.setattr(server, "LAB", Lab(backend="chatterbox"))
    return server


def test_refused_backend_is_recorded_as_not_executed(recorded, tmp_path):
    with pytest.raises(ToolError):
        run(recorded.mcp.call_tool("plr_setup_deck", {"backend": "star"}))
    intent, outcome = read_lines(tmp_path / RECORD_FILE)
    assert intent["arguments"]["backend"] == "star"
    assert (outcome["status"], outcome["executed"]) == ("failed", "no")
    assert recorded.LAB.backend == "chatterbox"


# ------------------------------------------------------------- C run record


def test_record_lines_chain_and_tampering_is_detected(recorded, tmp_path):
    run(recorded.mcp.call_tool("plr_setup_deck", {}))
    res = run(recorded.mcp.call_tool("plr_transfer", {**TRANSFER, "action_id": "t-1"}))[1]
    assert res["record_seqs"] == [3, 4] and res["replayed"] is False

    path = tmp_path / RECORD_FILE
    check = check_record(path.read_bytes())
    lines = check.lines
    assert [(ln["seq"], ln["phase"]) for ln in lines] == [
        (1, "intent"), (2, "outcome"), (3, "intent"), (4, "outcome")
    ]  # fmt: skip
    assert check.torn == [] and check.chain_ok is True and check.first_break_seq is None
    for ln in lines:
        assert ln["run_id"] == "test-run" and ln["simulated"] is True
        assert ln["backend"] == "chatterbox" and set(ln["versions"]) == {"plr_mcp", "pylabrobot"}
    assert (lines[2]["status"], lines[2]["executed"]) == ("started", "no")
    assert (lines[3]["status"], lines[3]["executed"]) == ("completed", "yes")

    log = run(recorded.mcp.call_tool("plr_run_log", {"last": 2}))[1]
    assert log["count"] == 4 and log["chain_ok"] is True and len(log["lines"]) == 2

    # Edit 1 field of line 2: the chain breaks at seq 2.
    raw = path.read_text().splitlines()
    edited = json.loads(raw[1])
    edited["executed"] = "no"
    path.write_text("\n".join([raw[0], json.dumps(edited), *raw[2:]]) + "\n")
    log = run(recorded.mcp.call_tool("plr_run_log", {}))[1]
    assert log["chain_ok"] is False and log["first_break_seq"] == 2

    # Remove line 2 instead: the chain breaks at the line after the gap.
    path.write_text("\n".join([raw[0], *raw[2:]]) + "\n")
    removed = check_record(path.read_bytes())
    assert (removed.chain_ok, removed.first_break_seq) == (False, 3)


def test_a_torn_last_line_does_not_break_reading_but_holds_the_run(recorded, tmp_path):
    run(recorded.mcp.call_tool("plr_setup_deck", {}))
    path = tmp_path / RECORD_FILE
    with open(path, "ab") as f:
        f.write(b'{"seq": 3, "time": "2026-')  # a crash in the middle of a write
    log = run(recorded.mcp.call_tool("plr_run_log", {}))[1]
    assert log["count"] == 2 and log["torn_lines"] == [3]  # reading still works
    # A fragment and an edit look the same, so the record cannot show what the line said.
    assert log["chain_ok"] is False and log["hold"] is True and log["first_break_line"] == 3
    with pytest.raises(ToolError, match="ends in a line that is not a record line"):
        run(recorded.mcp.call_tool("plr_transfer", {**TRANSFER, "action_id": "t-1"}))


def test_a_server_finishing_its_own_action_seals_a_fragment_left_by_another(tmp_path):
    mine = RunLog(str(tmp_path), run_id="mine")
    begun = mine.begin("plr_transfer", TRANSFER, "t-1", "chatterbox", True)
    with open(tmp_path / RECORD_FILE, "ab") as f:
        f.write(b'{"seq": 2, "time": "2026-')  # another process crashed mid-write
    mine.finish(begun.intent, "completed", "yes", {}, "chatterbox", True)
    check = mine.check()
    assert check.chain_ok is True and check.torn == [2] and len(check.lines) == 2
    assert "sealed" in check.lines[1]  # the outcome line lists the fragment's sha256


def test_an_edited_last_line_cannot_lift_a_hold(recorded, tmp_path):
    """1 changed byte used to turn a held last line into a skipped crash fragment."""
    run(recorded.mcp.call_tool("plr_setup_deck", {}))
    other = RunLog(str(tmp_path), run_id="other-run")
    other.begin("plr_transfer", {**TRANSFER, "tips": None}, "T9", "chatterbox", True)
    path = tmp_path / RECORD_FILE
    held = path.read_bytes()
    lines = held.splitlines()
    colon = b"\n".join(lines[:-1] + [lines[-1].replace(b":", b";", 1)]) + b"\n"
    for edited in (held[:-2] + b"\n", colon):  # the closing brace removed; 1 ':' made ';'
        path.write_bytes(edited)
        log = run(recorded.mcp.call_tool("plr_run_log", {}))[1]
        assert log["chain_ok"] is False and log["hold"] is True
        with pytest.raises(ToolError, match="does not verify"):
            run(recorded.mcp.call_tool("plr_transfer", {**TRANSFER, "action_id": "T9"}))
        assert path.read_bytes() == edited
    # An edit hidden by turning every later line into text is caught too.
    hidden = check_record(b"\n".join(lines[:1] + [b"xx", b"yy"]) + b"\n")
    assert hidden.chain_ok is False and hidden.first_break_line == 2
    assert hidden.first_break_seq is None and hidden.where == "line 2"


def record_with_3_transfers(server, path):
    run(server.mcp.call_tool("plr_setup_deck", {}))
    for aid in ("T1", "T2", "T3"):
        run(server.mcp.call_tool("plr_transfer", {**TRANSFER, "action_id": aid}))
    return path.read_bytes().splitlines()


@pytest.mark.parametrize(
    "edit",
    [
        lambda ls: ls[:2] + ls[4:],  # delete T1's 2 lines from the middle
        lambda ls: ls[:2] + [rename(ls[2]), rename(ls[3])] + ls[4:],  # rename T1
        lambda ls: ls[:2] + [b"xx", b"yy"] + ls[4:],  # T1's lines turned to garbage
        lambda ls: ls[:4] + [b"garbage{"] + ls[4:],  # a non-JSON line inserted
        lambda ls: ls[:2] + ls[4:6] + ls[2:4] + ls[6:],  # T1 and T2 swapped
    ],
    ids=["delete", "rename", "garbage", "insert", "reorder"],
)
def test_a_broken_chain_holds_the_run_and_nothing_runs_again(recorded, tmp_path, edit):
    """An edited record proves nothing, so the server fails closed: no second dispense."""
    path = tmp_path / RECORD_FILE
    lines = record_with_3_transfers(recorded, path)
    path.write_bytes(b"\n".join(edit(lines)) + b"\n")
    before = path.read_bytes()
    log = run(recorded.mcp.call_tool("plr_run_log", {}))[1]
    assert log["chain_ok"] is False and log["hold"] is True
    assert isinstance(log["first_break_line"], int)
    for call in [("plr_transfer", {**TRANSFER, "action_id": "T1"}), ("plr_setup_deck", {})]:
        with pytest.raises(ToolError, match="does not verify"):
            run(recorded.mcp.call_tool(*call))
    status = run(recorded.mcp.call_tool("plr_action_status", {"action_id": "T1"}))[1]
    assert status["hold"] is True and status["may_run"] is False and status["chain_ok"] is False
    assert path.read_bytes() == before  # refused calls write nothing


def rename(raw):
    line = json.loads(raw)
    line["action_id"] = "Z"
    return json.dumps(line).encode()


def test_a_seq_that_is_not_a_number_is_reported_not_raised(recorded, tmp_path):
    path = tmp_path / RECORD_FILE
    lines = record_with_3_transfers(recorded, path)
    last = json.loads(lines[-1])
    last["seq"] = "nine"
    last["hash"] = line_hash(last)  # even with a recomputed hash
    path.write_bytes(b"\n".join([*lines[:-1], json.dumps(last).encode()]) + b"\n")
    log = run(recorded.mcp.call_tool("plr_run_log", {}))[1]
    assert log["chain_ok"] is False and log["first_break_seq"] is None
    assert log["first_break_line"] == 8 and "not a whole number" in log["break_reason"]
    with pytest.raises(ToolError, match="does not verify"):
        run(recorded.mcp.call_tool("plr_setup_deck", {}))


# --------------------------------------------------- D action_id and at most once


def test_failed_before_execution_may_run_again(recorded, tmp_path):
    # No deck yet: the adapter refuses before any command, so executed is "no".
    with pytest.raises(ToolError):
        run(recorded.mcp.call_tool("plr_transfer", {**TRANSFER, "action_id": "t-1"}))
    status = run(recorded.mcp.call_tool("plr_action_status", {"action_id": "t-1"}))[1]
    assert (status["state"], status["executed"], status["may_run"]) == ("failed", "no", True)
    run(recorded.mcp.call_tool("plr_setup_deck", {}))
    res = run(recorded.mcp.call_tool("plr_transfer", {**TRANSFER, "action_id": "t-1"}))[1]
    assert res["ok"] is True and res["replayed"] is False
    status = run(recorded.mcp.call_tool("plr_action_status", {"action_id": "t-1"}))[1]
    assert status["state"] == "completed" and status["possible_executions"] == 1


def test_same_action_id_with_other_arguments_is_refused(recorded):
    run(recorded.mcp.call_tool("plr_setup_deck", {}))
    run(recorded.mcp.call_tool("plr_transfer", {**TRANSFER, "action_id": "t-1"}))
    with pytest.raises(ToolError, match="different call"):
        run(recorded.mcp.call_tool("plr_transfer", {**TRANSFER, "volume": 20, "action_id": "t-1"}))


def test_a_command_pylabrobot_refuses_never_reached_the_backend(recorded, tmp_path, capsys):
    """No tips: PyLabRobot refuses before the backend, so executed is no and nothing holds."""
    run(recorded.mcp.call_tool("plr_setup_deck", {}))
    with pytest.raises(ToolError, match="does not have a tip"):
        args = {"wells": "A1:H1", "volume": 10, "action_id": "asp-1"}
        run(recorded.mcp.call_tool("plr_aspirate", args))
    status = run(recorded.mcp.call_tool("plr_action_status", {"action_id": "asp-1"}))[1]
    assert (status["state"], status["executed"], status["hold"]) == ("failed", "no", False)
    assert [e["state"] for e in status["device_record"]] == ["not_sent"]
    assert "Aspirating" not in capsys.readouterr().out  # the chatterbox backend never got it
    res = run(recorded.mcp.call_tool("plr_pick_up_tips", {"wells": "A1:H1", "action_id": "p-1"}))
    assert res[1]["ok"] is True and res[1]["replayed"] is False
    run(recorded.mcp.call_tool("plr_drop_tips", {"wells": "A1:H1", "action_id": "d-1"}))
    # 7 tips for 8 wells: the tips move, then the aspirate fails. That did reach the backend.
    with pytest.raises(ToolError, match="does not have a tip"):
        run(recorded.mcp.call_tool("plr_transfer", {**TRANSFER, "tips": "B1:H1", "action_id": "x"}))
    status = run(recorded.mcp.call_tool("plr_action_status", {"action_id": "x"}))[1]
    assert (status["state"], status["executed"], status["hold"]) == ("failed", "maybe", True)


def test_status_reads_are_not_recorded_and_work_on_hold(recorded, tmp_path):
    for tool in ("plr_thermocycler", "plr_heater_shaker"):
        assert run(recorded.mcp.call_tool(tool, {"action": "status"}))[1]["ok"] is True
    assert not (tmp_path / RECORD_FILE).exists()  # nothing was written
    other = RunLog(str(tmp_path), run_id="other-run")
    other.begin("plr_transfer", {**TRANSFER, "tips": None}, "T9", "chatterbox", True)
    for tool in ("plr_thermocycler", "plr_heater_shaker"):
        assert run(recorded.mcp.call_tool(tool, {"action": "status"}))[1]["ok"] is True
    with pytest.raises(ToolError, match="on hold"):
        run(recorded.mcp.call_tool("plr_heater_shaker", {"action": "stop"}))


def test_recorded_by_names_the_same_line_in_a_replay_and_in_action_status(recorded):
    run(recorded.mcp.call_tool("plr_setup_deck", {}))
    run(recorded.mcp.call_tool("plr_transfer", {**TRANSFER, "action_id": "t-1"}))
    replay = run(recorded.mcp.call_tool("plr_transfer", {**TRANSFER, "action_id": "t-1"}))[1]
    status = run(recorded.mcp.call_tool("plr_action_status", {"action_id": "t-1"}))[1]
    assert replay["recorded_by"] == status["recorded_by"]


@pytest.mark.skipif(sys.platform != "darwin", reason="F_FULLFSYNC is macOS only")
def test_each_line_is_flushed_with_full_fsync_on_macos(tmp_path, monkeypatch):
    calls = []
    real = runlog.fcntl.fcntl
    monkeypatch.setattr(
        runlog.fcntl, "fcntl", lambda fd, op, *a: calls.append(op) or real(fd, op, *a)
    )
    RunLog(str(tmp_path), run_id="r").begin("plr_transfer", TRANSFER, "t-1", "chatterbox", True)
    assert runlog.fcntl.F_FULLFSYNC in calls


def test_an_uncertain_action_holds_the_run_for_every_other_action_id(recorded, tmp_path):
    """A move resent under a new action_id is refused while the record holds an uncertain one."""
    run(recorded.mcp.call_tool("plr_setup_deck", {}))
    run(recorded.mcp.call_tool("plr_transfer", {**TRANSFER, "action_id": "T0"}))
    # Another server process on the same run directory wrote T1's intent and never
    # its outcome (it is still running, or it died after it may have dispensed).
    other = RunLog(str(tmp_path), run_id="other-run")
    args = {**TRANSFER, "tips": None}  # the arguments the server records for this call
    assert other.begin("plr_transfer", args, "T1", "chatterbox", True).decision == "run"
    path = tmp_path / RECORD_FILE
    before = path.read_bytes()

    with pytest.raises(ToolError, match="still running in another server process"):
        run(recorded.mcp.call_tool("plr_transfer", {**TRANSFER, "action_id": "T1"}))
    for call in [("plr_transfer", {**TRANSFER, "action_id": "T2"}), ("plr_setup_deck", {})]:
        with pytest.raises(ToolError, match="this run directory is on hold: action_id 'T1'"):
            run(recorded.mcp.call_tool(*call))
    # The refusal names the folder and the step a person takes, and the ID caveat.
    with pytest.raises(ToolError) as refused:
        run(recorded.mcp.call_tool("plr_transfer", {**TRANSFER, "action_id": "T2"}))
    text = " ".join(str(refused.value).split())
    assert str(tmp_path) in text and "restarts the plr-mcp server" in text
    assert "never re-send an ID from the old record" in text
    status = run(recorded.mcp.call_tool("plr_action_status", {"action_id": "T2"}))[1]
    assert (status["state"], status["may_run"], status["hold"]) == ("not_seen", False, True)
    assert status["held_by"] == ["T1"]
    log = run(recorded.mcp.call_tool("plr_run_log", {}))[1]
    assert log["hold"] is True and log["held_by"] == ["T1"]
    # A completed action still replays: that sends nothing to the instrument.
    replay = run(recorded.mcp.call_tool("plr_transfer", {**TRANSFER, "action_id": "T0"}))[1]
    assert replay["replayed"] is True
    assert path.read_bytes() == before

    # When the other process writes T1's outcome, the hold lifts.
    other.finish(json.loads(before.splitlines()[-1]), "completed", "yes", {}, "chatterbox", True)
    res = run(recorded.mcp.call_tool("plr_transfer", {**TRANSFER, "action_id": "T2"}))[1]
    assert res["ok"] is True and res["replayed"] is False


def test_completed_action_is_replayed_not_run_again_across_a_restart(tmp_path):
    errlog = tmp_path / "stderr.log"
    t1 = {**TRANSFER, "action_id": "t-1"}
    first = run(
        stdio_calls(
            tmp_path,
            [("plr_setup_deck", {}), ("plr_transfer", t1), ("plr_transfer", t1)],
            errlog,
        )
    )
    assert first[1].structuredContent["replayed"] is False
    assert first[2].structuredContent["replayed"] is True
    assert first[2].structuredContent["record_seqs"] == [3, 4]
    # A fresh server on the same run directory: still replayed, never dispensed again.
    # Action IDs are shared by every session on the run directory, so the replay
    # names the session that ran it.
    second = run(stdio_calls(tmp_path, [("plr_transfer", t1)], errlog))
    assert second[0].isError is False and second[0].structuredContent["replayed"] is True
    assert [ln["phase"] for ln in lines_for(tmp_path, "t-1")] == ["intent", "outcome"]
    ran_by = lines_for(tmp_path, "t-1")[1]["session"]
    assert second[0].structuredContent["recorded_by"]["session"] == ran_by
    assert errlog.read_text().count("Dispensing") == 1


def test_uncertain_action_is_refused_across_a_restart(tmp_path):
    errlog = tmp_path / "stderr.log"
    t1 = {**TRANSFER, "action_id": "t-1"}
    lost = run(
        stdio_calls(
            tmp_path,
            [("plr_setup_deck", {}), ("plr_transfer", t1)],
            errlog,
            fault="lose_ack_after_execute",
        )
    )
    assert isinstance(lost[-1], Exception)  # no reply: the server exited after the dispense
    after = run(
        stdio_calls(
            tmp_path,
            [("plr_action_status", {"action_id": "t-1"}), ("plr_transfer", t1)] * 2,
            errlog,
        )
    )
    status, retry = after[0].structuredContent, after[1]
    assert status["state"] == "uncertain" and status["hold"] is True
    assert status["device_record"] == [] and status["possible_executions"] == 1
    assert retry.isError is True and "uncertain" in retry.content[0].text
    assert after[3].isError is True  # asking again changes nothing
    assert [ln["phase"] for ln in lines_for(tmp_path, "t-1")] == ["intent"]
    assert errlog.read_text().count("Dispensing") == 1


def test_a_pcr_run_whose_outcome_was_never_recorded_holds_the_run(tmp_path):
    """Its script moves liquid, so it holds the run like a liquid-handling call."""
    errlog = tmp_path / "stderr.log"
    run_dir = tmp_path / "run"
    # The stand-in's transfer ends the server process, as a crash or a kill would.
    env = {"PLR_MCP_STARLAB_DIR": str(pcr_script(tmp_path, "os._exit(1)"))}
    pcr = {"mode": "pcr1-mm", "action_id": "pcr-1"}
    lost = run(stdio_calls(run_dir, [(PCR, pcr)], errlog, env=env))
    assert isinstance(lost[-1], Exception)  # no reply
    assert [ln["phase"] for ln in lines_for(run_dir, "pcr-1")] == ["intent"]
    calls = [("plr_run_log", {}), ("plr_setup_deck", {}), (PCR, {**pcr, "action_id": "pcr-2"})]
    log, setup, again = run(stdio_calls(run_dir, calls, errlog, env=env))
    assert log.structuredContent["hold"] is True
    assert log.structuredContent["held_by"] == ["pcr-1"]
    for refused in (setup, again):
        assert refused.isError is True and "on hold: action_id 'pcr-1'" in refused.content[0].text
    assert lines_for(run_dir, "pcr-2") == []


def test_lost_reply_after_the_outcome_is_recovered_from_the_record(tmp_path):
    errlog = tmp_path / "stderr.log"
    t1 = {**TRANSFER, "action_id": "t-1"}
    lost = run(
        stdio_calls(
            tmp_path,
            [("plr_setup_deck", {}), ("plr_transfer", t1)],
            errlog,
            fault="lose_ack_after_record",
        )
    )
    assert isinstance(lost[-1], Exception)
    after = run(stdio_calls(tmp_path, [("plr_transfer", t1)], errlog))
    assert after[0].structuredContent["replayed"] is True
    assert errlog.read_text().count("Dispensing") == 1


def test_2_calls_with_the_same_action_id_close_together_run_once(tmp_path):
    async def go():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "plr_mcp.server"],
            env=server_env(PLR_MCP_RUN_DIR=str(tmp_path)),
        )
        with open(tmp_path / "stderr.log", "w") as err:
            async with stdio_client(params, errlog=err) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    await session.call_tool("plr_setup_deck", {})
                    t1 = {**TRANSFER, "action_id": "t-1"}
                    pair = await asyncio.gather(
                        session.call_tool("plr_transfer", t1), session.call_tool("plr_transfer", t1)
                    )
                    status = await session.call_tool("plr_action_status", {"action_id": "t-1"})
        return pair, status.structuredContent

    pair, status = run(go())
    ran = [r for r in pair if not r.isError and r.structuredContent["replayed"] is False]
    assert len(ran) == 1
    assert len(status["device_record"]) == 4 and status["possible_executions"] == 1
    assert [ln["phase"] for ln in lines_for(tmp_path, "t-1")] == ["intent", "outcome"]


def test_2_servers_on_1_run_dir_cannot_both_claim_an_action_id(tmp_path):
    # Each RunLog stands in for its own server process; the file lock decides.
    logs = [RunLog(str(tmp_path), run_id="test-run") for _ in range(8)]
    decisions = []
    barrier = threading.Barrier(len(logs))

    def claim(log):
        barrier.wait()
        decisions.append(log.begin("plr_transfer", TRANSFER, "t-1", "chatterbox", True).decision)

    threads = [threading.Thread(target=claim, args=(log,)) for log in logs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(decisions) == ["refuse"] * 7 + ["run"]
    assert len(lines_for(tmp_path, "t-1")) == 1


# --------------------------------------------------- E simulated fault guard


def test_sim_fault_is_refused_off_chatterbox():
    from plr_mcp.server import sim_fault_mode

    armed = {"PLR_MCP_SIM_FAULT": "lose_ack_after_execute"}
    for backend in ("star", "ot2", "evo"):
        with pytest.raises(SystemExit, match="simulation-only"):
            sim_fault_mode(backend, armed, True)
    with pytest.raises(SystemExit, match="unknown"):
        sim_fault_mode("chatterbox", {"PLR_MCP_SIM_FAULT": "drop_everything"}, True)
    # Without a run record the fault could never fire, so both modes are refused.
    for mode in ("lose_ack_after_execute", "lose_ack_after_record"):
        with pytest.raises(SystemExit, match="needs PLR_MCP_RUN_DIR"):
            sim_fault_mode("chatterbox", {"PLR_MCP_SIM_FAULT": mode}, False)
    assert sim_fault_mode("chatterbox", {}, False) is None
    assert sim_fault_mode("chatterbox", armed, True) == "lose_ack_after_execute"


def test_server_start_runs_the_fault_check(tmp_path):
    # An unknown mode, or a fault with no run record (it could never fire), on
    # chatterbox shows the check runs at startup, before any tool.
    for extra in (
        {"PLR_MCP_SIM_FAULT": "drop_everything", "PLR_MCP_RUN_DIR": str(tmp_path)},
        {"PLR_MCP_SIM_FAULT": "lose_ack_after_execute"},
    ):
        proc = subprocess.run(
            [sys.executable, "-m", "plr_mcp.server"],
            env=server_env(**extra),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode != 0 and "PLR_MCP_SIM_FAULT" in proc.stderr
        assert proc.stdout == ""
