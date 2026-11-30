"""The slice end to end: both cases over real MCP stdio on chatterbox."""

import asyncio
import io
import json
import shutil
import sys

import pytest

from plr_mcp.runlog import RECORD_FILE, check_record
from plr_mcp.slice import cli, runner
from plr_mcp.slice.planner import PlanError, saved_plan
from plr_mcp.slice.retriever import FIXTURES, load_sources, retrieve
from plr_mcp.slice.runner import SUMMARY_FILE, Printer, run_slice

REQUEST = "Can we run the liquid-handling check before today's plates?"
READY = {"backend": "chatterbox", "simulated": True, "num_channels": 8}


def test_retriever_is_deterministic_and_skips_unrelated_fixtures():
    picked, skipped = retrieve(REQUEST, load_sources())
    assert [s.id for s, _ in picked] == ["SLK-101", "SLK-103", "DRV-201", "DRV-202", "SLK-102"]
    assert {s.id for s, _ in skipped} == {"DRV-203", "SLK-104"}


def test_saved_plan_cites_only_retrieved_sources_and_refuses_otherwise():
    picked, _ = retrieve(REQUEST, load_sources())
    plan = saved_plan(REQUEST, picked, READY, "a-1")
    assert plan["llm"] is False and plan["deterministic"] is True
    assert plan["method"]["sources"] == ["DRV-201"]
    assert plan["steps"][2]["arguments"]["action_id"] == "a-1"
    with pytest.raises(PlanError, match="did not pick"):
        saved_plan(REQUEST, [p for p in picked if p[0].id != "SLK-102"], READY, "a-1")
    with pytest.raises(PlanError, match="simulated"):
        saved_plan(REQUEST, picked, {**READY, "simulated": False}, "a-1")
    with pytest.raises(PlanError, match="answers only"):
        saved_plan("Run the PCR plate", picked, READY, "a-1")


@pytest.mark.parametrize(
    "step, change",
    [
        (2, {"volume": 500}),
        (2, {"dest": "A11:H11"}),
        (2, {"tips": "A2:H2"}),
        (0, {"plate_rail": 3}),
        (0, {"tip_rail": 10, "plate_rail": 1}),  # each value is in DRV-202, but swapped
        (0, {"home": True}),  # an argument with no source check
        (2, {"tips": "B1:H1"}),  # partial tip columns are never read as "tip column 1"
        (2, {"tips": "A1:G1"}),
        (0, {"tip_rail": ""}),
    ],
)
def test_saved_plan_checks_every_argument_it_sends_against_its_sources(tmp_path, step, change):
    fixtures = tmp_path / "fixtures"
    shutil.copytree(FIXTURES, fixtures)
    plan = json.loads((fixtures / "saved_plan.json").read_text())
    plan["steps"][step]["arguments"].update(change)
    (fixtures / "saved_plan.json").write_text(json.dumps(plan))
    picked, _ = retrieve(REQUEST, load_sources())
    with pytest.raises(PlanError, match="source"):
        saved_plan(REQUEST, picked, READY, "a-1", fixtures=fixtures)


def test_both_cases_end_to_end_and_a_second_run_does_not_dispense(tmp_path):
    base = tmp_path / "slice-test"
    text = io.StringIO()
    code, verdicts = asyncio.run(run_slice(("success", "interrupted"), base, Printer(text)))
    assert code == 0, text.getvalue()
    assert [v["final_status"] for v in verdicts] == ["completed_qc_pending", "on_hold"]

    ok = json.loads((base / "success" / SUMMARY_FILE).read_text())
    assert ok["command_completion"].startswith("completed")
    assert ok["qc"]["status"] == "pending" and ok["qc"]["reason"]
    assert [s["acknowledged"] for s in ok["steps"]] == ["yes", "yes", "yes"]
    assert [s["id"] for s in ok["sources"]][:2] == ["SLK-101", "SLK-103"]
    assert ok["plan"]["entry_point"] == "plr_mcp.slice.planner.saved_plan"
    check = check_record((base / "success" / RECORD_FILE).read_bytes())
    assert len(check.lines) == 4 and check.chain_ok is True
    assert ok["steps"][0]["action_id"] == check.lines[0]["action_id"]  # setup's generated ID

    held = json.loads((base / "interrupted" / SUMMARY_FILE).read_text())
    assert held["final_status"] == "on_hold" and "may have dispensed" in held["hold_reason"]
    assert held["steps"][2]["acknowledged"] == "unknown"
    assert held["steps"][3]["refused"] is True
    assert held["proof"]["intent_lines"] == 1 and held["proof"]["outcome_lines"] == 0
    record = (base / "interrupted" / RECORD_FILE).read_bytes()

    # Running the interrupted case again on the same run directory finds the hold and stops.
    again = io.StringIO()
    code, verdicts = asyncio.run(run_slice(("interrupted",), base, Printer(again)))
    assert code == 0, again.getvalue()
    assert "on hold" in again.getvalue() and verdicts[0]["final_status"] == "on_hold"
    assert (base / "interrupted" / RECORD_FILE).read_bytes() == record
    for case in ("success", "interrupted"):
        log = (base / case / "server_1.stderr.log").read_text()
        assert log.count("Dispensing") == 1  # 1 simulated dispense per case, in total
    assert "Dispensing" not in (base / "interrupted" / "server_2.stderr.log").read_text()
    assert "Dispensing" not in (base / "interrupted" / "server_3.stderr.log").read_text()

    # A copy of the run under another folder name, with the client summaries gone,
    # gets new action_ids. The server record still decides: nothing is sent.
    copy = tmp_path / "slice-copy"
    shutil.copytree(base, copy)
    records = {}
    for case in ("success", "interrupted"):
        (copy / case / SUMMARY_FILE).unlink()
        records[case] = (copy / case / RECORD_FILE).read_bytes()
    third = io.StringIO()
    code, verdicts = asyncio.run(run_slice(("success", "interrupted"), copy, Printer(third)))
    assert code == 1 and "Behaved as designed: NO" in third.getvalue()
    assert [v["final_status"] for v in verdicts] == ["stopped", "stopped"]
    for case in ("success", "interrupted"):
        assert (copy / case / RECORD_FILE).read_bytes() == records[case]
        newest = sorted((copy / case).glob("server_*.stderr.log"))[-1]
        assert "Dispensing" not in newest.read_text()


def test_saved_plan_ties_citations_text_and_tools_to_what_runs(tmp_path):
    def mutated(change):
        fixtures = tmp_path / "f"
        shutil.rmtree(fixtures, ignore_errors=True)
        shutil.copytree(FIXTURES, fixtures)
        plan = json.loads((fixtures / "saved_plan.json").read_text())
        change(plan)
        (fixtures / "saved_plan.json").write_text(json.dumps(plan))
        picked, _ = retrieve(REQUEST, load_sources())
        return lambda: saved_plan(REQUEST, picked, READY, "a-1", fixtures=fixtures)

    changes = {
        "the plan cites": lambda p: p["method"].update(sources=["DRV-202"]),
        "quotes come from": lambda p: p["constraints"][0].update(sources=["SLK-102"]),
        "does not say '50 uL per well'": lambda p: p["method"].update(
            text=p["method"]["text"].replace("50", "60")
        ),
        "does not say 'plate on rail 10'": lambda p: p["constraints"][1].update(
            text="tip rack on rail 1, plate on rail 11"
        ),
        "no quoted source backs": lambda p: p["qc"].update(text=p["qc"]["text"] + ", 2 reads"),
        "'0 uL' is not in": lambda p: p["method"]["evidence"]["DRV-201"].append("0 uL"),
        "steps must be": lambda p: p["steps"][2].update(tool="plr_dispense"),
    }
    for message, change in changes.items():
        with pytest.raises(PlanError, match=message):
            mutated(change)()


def _patched_plan(monkeypatch, **arguments):
    real = runner.saved_plan

    def plan(*args, **kwargs):
        out = real(*args, **kwargs)
        out["steps"][2]["arguments"].update(arguments)  # past the planner's checks
        return out

    monkeypatch.setattr(runner, "saved_plan", plan)


def test_an_error_reply_after_commands_reached_the_instrument_holds_the_run(tmp_path, monkeypatch):
    _patched_plan(monkeypatch, tips="B1:H1")  # 7 tips move, then the aspirate fails
    text = io.StringIO()
    code, verdicts = asyncio.run(run_slice(("success",), tmp_path / "s", Printer(text, 100)))
    out = " ".join(text.getvalue().split())
    assert code == 1 and verdicts[0]["final_status"] == "on_hold", out
    assert "ack NO, and the record says executed maybe" in out and "did not run" not in out
    summary = json.loads((tmp_path / "s" / "success" / SUMMARY_FILE).read_text())
    assert "reached the instrument" in summary["hold_reason"] and summary["stop_reason"] is None


def test_an_error_reply_before_any_command_stops_and_says_nothing_ran(tmp_path, monkeypatch):
    _patched_plan(monkeypatch, dest="A12:D12")  # Lab refuses before any command
    text = io.StringIO()
    code, verdicts = asyncio.run(run_slice(("success",), tmp_path / "s", Printer(text, 100)))
    out = " ".join(text.getvalue().split())
    assert code == 1 and verdicts[0]["final_status"] == "stopped", out
    assert "refused before any command reached the instrument" in out
    lines = check_record((tmp_path / "s" / "success" / RECORD_FILE).read_bytes()).lines
    assert (lines[-1]["status"], lines[-1]["executed"]) == ("failed", "no")


DIE_BEFORE_INTENT = """
import os
from plr_mcp import runlog
real = runlog.RunLog.begin
def begin(self, tool, *args, **kwargs):
    if tool == "plr_transfer" and os.environ.get("PLR_MCP_SIM_FAULT"):
        os._exit(75)  # the server dies before any intent line
    return real(self, tool, *args, **kwargs)
runlog.RunLog.begin = begin
from plr_mcp import server
server.main()
"""


def test_a_lost_reply_with_no_intent_line_stops_without_sending_the_transfer(tmp_path, monkeypatch):
    wrapper = tmp_path / "die_before_intent.py"
    wrapper.write_text(DIE_BEFORE_INTENT)
    monkeypatch.setattr(runner, "server_command", lambda: [sys.executable, str(wrapper)])
    text = io.StringIO()
    code, verdicts = asyncio.run(run_slice(("interrupted",), tmp_path / "s", Printer(text, 100)))
    out = " ".join(text.getvalue().split())
    assert code == 1 and verdicts[0]["final_status"] == "stopped", out
    assert "not_seen" in out and "nothing ran" in out and "replay check" not in out
    lines = check_record((tmp_path / "s" / "interrupted" / RECORD_FILE).read_bytes()).lines
    assert [ln["tool"] for ln in lines] == ["plr_setup_deck", "plr_setup_deck"]  # no transfer


def test_the_cli_gives_each_run_its_own_folder_and_refuses_a_case_folder(tmp_path, capsys):
    first = cli.fresh_run_dir(tmp_path, "20261122T000000Z")
    second = cli.fresh_run_dir(tmp_path, "20261122T000000Z")
    assert first != second and first.is_dir() and second.is_dir()
    case = first / "interrupted"
    case.mkdir()
    (case / RECORD_FILE).write_text("")
    for run_dir in (case, case / "deeper"):
        with pytest.raises(SystemExit) as stopped:
            cli.main(["--run-dir", str(run_dir)])
        assert stopped.value.code == 2 and "is a case folder" in capsys.readouterr().err
    assert sorted(p.name for p in case.iterdir()) == [RECORD_FILE]  # nothing ran


def test_the_transcript_follows_the_terminal_width(monkeypatch):
    for columns, width in (("80", 80), ("132", 100), ("40", 60)):
        monkeypatch.setenv("COLUMNS", columns)
        assert Printer(io.StringIO()).width == width


@pytest.mark.parametrize("width", [100, 80])
def test_transcript_fits_a_talk_screen(tmp_path, monkeypatch, width):
    monkeypatch.chdir(tmp_path)
    for case in ("success", "interrupted"):
        text = io.StringIO()
        printer = Printer(text, width)
        base = tmp_path / str(width) / "slice-20261122T055940Z"  # the default name's length
        code, _ = asyncio.run(run_slice((case,), base, printer))
        out = text.getvalue()
        assert code == 0
        assert printer.lines <= 64, out  # about 60 for the case plus a 5-line frame
        assert out.isascii()
        assert max(len(line) for line in out.splitlines()) <= width, out
        # The cited source text is on screen, and the simulator's state is not dressed up.
        flat = " ".join(out.split())
        assert "before any of the day's plates go on the deck" in flat
        assert 'adapter note: "simulation' in flat and "homed" not in flat
        assert "executed=" not in flat
    assert "seq 3 intent  plr_transfer    NO OUTCOME LINE: uncertain" in out
    assert "transfer action_id: interrupted-20261122T055940Z.transfer" in out
