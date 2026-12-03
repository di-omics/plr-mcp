"""The server names itself, carries the agent rules, and keeps an explicit backend.

These checks import the server in a fresh interpreter, so the backend choice is
read from the environment each time. Nothing connects to an instrument: importing
the module only reads the environment.
"""

import os
import subprocess
import sys

import plr_mcp
from plr_mcp import server


def _backend_with(env_overrides: dict) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PLR_MCP_")}
    env.update(env_overrides)
    out = subprocess.run(
        [sys.executable, "-c", "import plr_mcp.server as s; print(s.SERVER_BACKEND)"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip().splitlines()[-1]


def test_server_reports_its_own_name_version_and_rules():
    assert server.mcp.name == "plr-mcp"
    assert server.mcp._mcp_server.version == plr_mcp.__version__
    rules = server.mcp.instructions or ""
    for phrase in ("plr_setup_deck", "action_id", "plr_action_status", "on hold", "confirm=true"):
        assert phrase in rules


def test_explicit_backend_wins_over_the_legacy_simulate_variable():
    assert _backend_with({"PLR_MCP_BACKEND": "chatterbox", "PLR_MCP_SIMULATE": "0"}) == "chatterbox"


def test_legacy_simulate_variable_still_works_when_no_backend_is_set():
    assert _backend_with({"PLR_MCP_SIMULATE": "0"}) == "star"
    assert _backend_with({}) == "chatterbox"
