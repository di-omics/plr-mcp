"""Runnable slice of the agentic-lab path, on the chatterbox simulation backend.

A scientist's request goes through context (fictional Slack and Drive fixtures
with source IDs, picked by a deterministic retriever), readiness (read from the
instrument adapter over MCP), a proposed plan (a saved, deterministic plan; no
LLM), 1 real MCP tool call to the plr-mcp server over stdio, the instrument
adapter (Lab on chatterbox), and the run record the server writes.

Run it with `uv run plr-mcp-slice` (see cli.py and the README).
"""
