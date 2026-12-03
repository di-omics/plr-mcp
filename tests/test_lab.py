"""Tests for the PyLabRobot lab wrapper.

These run against PyLabRobot's chatterbox (simulation) backends, so they need no
hardware. Async methods are driven with asyncio.run to avoid a pytest-asyncio
dependency.
"""

import asyncio
import os
import sys

import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from plr_mcp.lab import Lab, LabNotReady


def run(coro):
    return asyncio.run(coro)


def test_setup_deck_loads_labware():
    lab = Lab(backend="chatterbox")
    res = run(lab.setup_deck())
    assert res["ok"] is True
    assert res["backend"] == "chatterbox"
    assert res["connected"] is True
    assert res["labware"]["tip_rack"]["type"] == "hamilton_96_tiprack_1000uL_filter"
    assert res["labware"]["plate"]["type"] == "Cor_96_wellplate_360ul_Fb"


def test_full_liquid_handling_cycle():
    lab = Lab(backend="chatterbox")
    run(lab.setup_deck())
    assert run(lab.pick_up_tips("A1:C1"))["channels"] == 3
    assert run(lab.aspirate("A1:C1", 50))["volume_ul"] == 50
    assert run(lab.dispense("A4:C4", 50))["ok"] is True
    assert run(lab.drop_tips("A1:C1"))["ok"] is True
    assert run(lab.transfer("A1:H1", "A12:H12", 20))["channels"] == 8


def test_instruments_read_and_control():
    lab = Lab(backend="chatterbox")
    run(lab.setup_deck())
    assert run(lab.read_plate(mode="absorbance", wavelength=600))["ok"] is True
    assert run(lab.thermocycler("set_block", block_temp=95))["block_temperature_c"] == [95]
    assert run(lab.heater_shaker("set_temperature", temperature=37))["temperature_c"] == 37


def test_deck_state_lists_labware():
    lab = Lab(backend="chatterbox")
    run(lab.setup_deck())
    state = lab.deck_state()
    names = {r["name"] for r in state["resources"]}
    assert {"tips", "plate"} <= names


def test_tools_require_setup_first():
    lab = Lab(backend="chatterbox")
    with pytest.raises(LabNotReady):
        run(lab.aspirate("A1", 10))


def test_unknown_backend_rejected():
    with pytest.raises(ValueError):
        Lab(backend="nope")


def test_ot2_without_host_errors():
    lab = Lab(backend="ot2")
    with pytest.raises(ValueError):
        run(lab.setup_deck())


def test_transfer_over_channel_count_rejected():
    lab = Lab(backend="chatterbox")
    run(lab.setup_deck())
    with pytest.raises(ValueError):
        run(lab.transfer("A1:H2", "A1:H2", 10))  # 16 wells > 8 channels


def test_chatterbox_is_always_homed_after_setup():
    lab = Lab(backend="chatterbox")
    res = run(lab.setup_deck())
    assert res["homed"] is True
    assert res["motion"] == "none"


def test_require_homed_blocks_unhomed_hardware():
    # A real backend that is connected but not homed must refuse to move.
    lab = Lab(backend="star")
    with pytest.raises(LabNotReady):
        lab._require_homed()
    lab._homed = True
    lab._require_homed()  # once homed, no raise


def test_require_homed_never_blocks_chatterbox():
    Lab(backend="chatterbox")._require_homed()  # must not raise


def test_connect_check_chatterbox_is_a_stub():
    res = run(Lab(backend="chatterbox").connect_check())
    assert res["ok"] is True
    assert res["simulated"] is True


def test_teardown_releases_link_and_resets_homed():
    lab = Lab(backend="chatterbox")
    run(lab.setup_deck())
    assert lab._homed is True and lab.lh is not None
    run(lab._teardown())
    assert lab._homed is False and lab.lh is None


def test_setup_deck_can_be_rerun_without_leaking():
    # A second setup_deck must tear the first link down first, not stack a
    # second driver. Both calls succeed and leave the lab ready.
    lab = Lab(backend="chatterbox")
    assert run(lab.setup_deck())["homed"] is True
    assert run(lab.setup_deck())["homed"] is True
    run(lab.pick_up_tips("A1:C1"))  # still usable after the re-setup


def test_star_connect_check_gets_past_deck_assert_and_reports_version():
    # No hardware here, so this returns ok=False. The point is HOW it fails:
    # it must reach the USB layer (a reach/cable error), NOT the old
    # 'Deck not set' AssertionError, and it must surface the library version.
    res = run(Lab(backend="star").connect_check())
    assert res["ok"] is False
    assert "pylabrobot_version" in res
    # the internal-error branch (which the deck bug would have triggered) says
    # "not a cable"; the fixed path reports a real reach problem instead.
    assert "not a cable" not in " ".join(res["notes"])


def test_connect_check_after_setup_refuses_and_changes_nothing(monkeypatch):
    # A star Lab that setup_deck has built (stubbed here: no backend, no USB). The
    # probe must not open a second link, and must not close this one either.
    import pylabrobot.liquid_handling.backends as backends

    from plr_mcp import server

    def no_second_driver():
        raise AssertionError("plr_connect_check built a STAR driver")

    monkeypatch.setattr(backends, "STARBackend", no_second_driver)
    closed = []

    class OpenLink:
        async def stop(self):
            closed.append("server link closed")

    lab = Lab(backend="star")
    link = lab.lh = OpenLink()
    lab._homed = True
    res = run(lab.connect_check())
    assert res["ok"] is False and res["simulated"] is False
    assert "runs only before plr_setup_deck" in " ".join(res["notes"])
    assert lab.lh is link and lab._homed is True and closed == []
    # The same through the tool.
    monkeypatch.setattr(server, "LAB", lab)
    res = run(server.mcp.call_tool("plr_connect_check", {}))[1]
    assert res["ok"] is False and "changed nothing" in " ".join(res["notes"])
    assert lab.lh is link and lab._homed is True and closed == []


def test_evo_home_false_does_not_initialize():
    # A real backend with home=false must not run setup() (which homes).
    lab = Lab(backend="evo")
    res = run(lab.setup_deck(home=False))
    assert res["homed"] is False
    assert res["motion"] == "none"
    assert res["connected"] is False  # built but deliberately not initialized


def test_pcr_enrichment_round1_rejects_bad_args():
    from plr_mcp.protocols import run_pcr_enrichment_round1

    for bad in (
        dict(backend="nope"),
        dict(mode="nope"),
        dict(tip_col=0),
        dict(tip_col=13),
    ):
        with pytest.raises(ValueError):
            run(run_pcr_enrichment_round1(**bad))


def test_pcr_enrichment_round1_star_is_human_gated():
    from plr_mcp.protocols import run_pcr_enrichment_round1

    # Real backend without confirm must refuse and never touch a script or device.
    res = run(run_pcr_enrichment_round1(backend="star", mode="pcr1-mm"))
    assert res["ok"] is False
    assert "confirm" in " ".join(res["notes"])


def test_pcr_enrichment_round1_missing_script_is_reported(monkeypatch):
    from plr_mcp.protocols import run_pcr_enrichment_round1

    monkeypatch.setenv("PLR_MCP_STARLAB_DIR", "/nonexistent/starlab")
    with pytest.raises(FileNotFoundError):
        run(run_pcr_enrichment_round1(backend="chatterbox", mode="deck"))


def test_pcr_enrichment_round1_needs_the_script_folder(monkeypatch):
    from plr_mcp.protocols import (
        ScriptNotFound,
        pcr_enrichment_round1_script_path,
        run_pcr_enrichment_round1,
    )

    # No folder of anyone's is assumed: without the variable nothing is loaded.
    monkeypatch.delenv("PLR_MCP_STARLAB_DIR", raising=False)
    assert pcr_enrichment_round1_script_path() == ""
    with pytest.raises(ScriptNotFound, match="PLR_MCP_STARLAB_DIR is not set"):
        run(run_pcr_enrichment_round1(backend="chatterbox", mode="deck"))


def test_pcr_enrichment_round1_requires_external_transfer_parameters(monkeypatch):
    from types import SimpleNamespace

    from plr_mcp import protocols

    incomplete_run_card = SimpleNamespace(assign_deck=lambda _: None)
    monkeypatch.setattr(protocols, "_load_script", lambda _: incomplete_run_card)

    with pytest.raises(ValueError, match="external run card must define"):
        run(protocols.run_pcr_enrichment_round1(mode="pcr1-mm"))


def test_pcr_enrichment_round1_dry_run_when_script_present():
    # Runs the operator's script under chatterbox when PLR_MCP_STARLAB_DIR holds
    # it; skips otherwise (as in CI).
    from plr_mcp.protocols import pcr_enrichment_round1_script_path, run_pcr_enrichment_round1

    if not os.path.exists(pcr_enrichment_round1_script_path()):
        pytest.skip("starlab PCR enrichment round 1 script not present in this environment")
    res = run(run_pcr_enrichment_round1(backend="chatterbox", mode="pcr1-mm", return_tips=True))
    assert res["ok"] is True
    assert isinstance(res["volume_ul"], (int, float))
    assert res["volume_ul"] > 0
    assert res["executed"] == ["assign_deck", "transfer_pcr1_master_mix"]


def test_scrnaseq_generator_uses_generic_names_and_configurable_umi_patterns(tmp_path):
    from plr_mcp.analysis import generate_analysis

    result = generate_analysis(str(tmp_path))
    assert result["method"] == "single-cell RNA-seq with configurable UMI extraction"
    assert result["pipeline_sh"].endswith("scrnaseq_pipeline.sh")
    assert result["analysis_py"].endswith("scrnaseq_analysis.py")

    pipeline = (tmp_path / "scrnaseq_pipeline.sh").read_text()
    assert 'UMI_PATTERN_R1="${UMI_PATTERN_R1:-^(?P<umi_1>.{8})}"' in pipeline
    assert 'UMI_PATTERN_R2="${UMI_PATTERN_R2:-^(?P<umi_1>.{8})}"' in pipeline
    assert '--umi-pattern-r1 "$UMI_PATTERN_R1"' in pipeline
    assert '--umi-pattern-r2 "$UMI_PATTERN_R2"' in pipeline
    assert result["required_hooks"] == [
        "UMI_PREPROCESS_HOOK",
        "ALIGNMENT_HOOK",
        "COUNTING_HOOK",
    ]
    assert result["external_tools"] == []
    assert "SCRNASEQ_POSTPROCESS_HOOK" in pipeline


def test_server_registers_core_tools():
    # Subset check, not exact match: the server may carry extra tools added out
    # of band, and those must not break this test. Tools are registered under a
    # plr_ prefix so they stay unambiguous alongside other MCP servers.
    from plr_mcp.server import mcp

    tools = run(mcp.list_tools())
    names = {t.name for t in tools}
    assert {
        "plr_connect_check",
        "plr_setup_deck",
        "plr_deck_state",
        "plr_pick_up_tips",
        "plr_drop_tips",
        "plr_aspirate",
        "plr_dispense",
        "plr_transfer",
        "plr_read_plate",
        "plr_thermocycler",
        "plr_heater_shaker",
    } <= names


def test_server_stdio_contract_runs_through_a_real_mcp_client():
    """Exercise the shipped stdio transport, not only the in-process FastMCP object."""

    async def go():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "plr_mcp.server"],
            env={**os.environ, "PLR_MCP_BACKEND": "chatterbox"},
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                result = await session.call_tool("plr_setup_deck", {})

        assert "plr_setup_deck" in {tool.name for tool in tools.tools}
        assert result.isError is False
        assert result.structuredContent["simulated"] is True
        assert result.structuredContent["homed"] is True

    run(go())


def test_results_flag_simulation():
    # Every result must say whether it is a chatterbox stub or real hardware, so
    # a simulated reading is never mistaken for a measurement.
    lab = Lab(backend="chatterbox")
    run(lab.setup_deck())
    run(lab.pick_up_tips("A1:C1"))  # aspirate requires tips on the channels
    assert run(lab.aspirate("A1:C1", 10))["simulated"] is True
    assert run(lab.read_plate(mode="absorbance", wavelength=600))["simulated"] is True
    assert run(lab.thermocycler("status"))["simulated"] is True
    assert run(lab.heater_shaker("status"))["simulated"] is True
    assert lab.deck_state()["simulated"] is True


def test_every_tool_is_prefixed_annotated_and_schematized():
    # Requires mcp>=1.9 for outputSchema. Each tool must carry MCP annotations
    # and a structured output schema so clients can reason about it.
    from plr_mcp.server import mcp

    tools = run(mcp.list_tools())
    assert tools, "no tools registered"
    for t in tools:
        assert t.name.startswith("plr_"), f"{t.name} is not prefixed"
        assert t.annotations is not None, f"{t.name} has no annotations"
        assert t.outputSchema is not None, f"{t.name} has no output schema"


def test_annotations_separate_probes_from_motion():
    from plr_mcp.server import mcp

    tools = {t.name: t for t in run(mcp.list_tools())}
    # Probes: no motion, safe to repeat.
    assert tools["plr_connect_check"].annotations.readOnlyHint is True
    assert tools["plr_deck_state"].annotations.readOnlyHint is True
    # Motion: moves an arm or liquid on real hardware.
    for name in ("plr_aspirate", "plr_dispense", "plr_transfer", "plr_run_pcr_enrichment_round1"):
        assert tools[name].annotations.readOnlyHint is False
        assert tools[name].annotations.destructiveHint is True
