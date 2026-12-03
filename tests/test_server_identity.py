"""The server names itself, carries the agent rules, and keeps an explicit backend.

The name, version and rules are read from a real initialize over stdio, as a
client sees them. The backend checks import the server in a fresh interpreter,
so the backend choice is read from the environment each time. Nothing connects
to an instrument: every server here runs on chatterbox, and importing the
module only reads the environment.
"""

import asyncio
import os
import subprocess
import sys
from importlib.metadata import version

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


def _env(overrides: dict) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PLR_MCP_")}
    env.update(overrides)
    return env


def _backend_with(env_overrides: dict) -> str:
    out = subprocess.run(
        [sys.executable, "-c", "import plr_mcp.server as s; print(s.SERVER_BACKEND)"],
        env=_env(env_overrides),
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip().splitlines()[-1]


def test_server_reports_its_own_name_version_and_rules():
    async def initialize():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "plr_mcp.server"],
            env=_env({"PLR_MCP_BACKEND": "chatterbox"}),
        )
        with open(os.devnull, "w") as errlog:
            async with stdio_client(params, errlog=errlog) as (read, write):
                async with ClientSession(read, write) as session:
                    return await asyncio.wait_for(session.initialize(), 60)

    init = asyncio.run(initialize())
    assert init.serverInfo.name == "plr-mcp"
    assert init.serverInfo.version == version("plr-mcp")
    rules = init.instructions or ""
    for phrase in ("plr_setup_deck", "action_id", "plr_action_status", "on hold", "confirm=true"):
        assert phrase in rules


def test_explicit_backend_wins_over_the_legacy_simulate_variable():
    assert _backend_with({"PLR_MCP_BACKEND": "chatterbox", "PLR_MCP_SIMULATE": "0"}) == "chatterbox"


def test_legacy_simulate_variable_still_works_when_no_backend_is_set():
    assert _backend_with({"PLR_MCP_SIMULATE": "0"}) == "star"
    assert _backend_with({}) == "chatterbox"
