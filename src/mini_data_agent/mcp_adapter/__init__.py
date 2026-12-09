"""Bounded local stdio MCP adapter (P5, research preview).

This package exposes six allowlisted read-only tools to an MCP host. It is
an interface, not an execution authority: every data operation is one task
run through the existing ``orchestrator.run_bound`` / ``run_workflow`` path,
which opens a ``TaskSession`` and dispatches through ``Gateway.dispatch``.

``config`` and ``service`` import no MCP SDK. Only ``server`` imports the
optional ``mcp`` package, so the core CLI works without the ``[mcp]`` extra.
"""

ADAPTER_SCHEMA_VERSION = "p5.mcp.1"
PINNED_MCP_SDK = "2.3.0"
