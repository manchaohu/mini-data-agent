"""``mini-data-agent-mcp`` entry point.

All flags are operator startup configuration written in the MCP host config.
Budget flags can only lower the engine hard ceilings (``budgets.checked_budget``).
On a refused startup nothing is written to stdout and the exit code is 2.
"""

from __future__ import annotations

import argparse
import sys

from mini_data_agent.evidence import redact_text


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mini-data-agent-mcp",
        description="Local stdio MCP server for one sealed Mini Data Agent workspace (research preview).",
        exit_on_error=False,
    )
    parser.add_argument("--workspace", required=True, help="sealed workspace directory (operator-trusted)")
    parser.add_argument("--semantic-config", required=False, help="confirmed semantic JSON file name inside the workspace")
    parser.add_argument("--server-name", required=False, help="public display name, [A-Za-z0-9_.-]{1,64}")
    parser.add_argument("--max-tool-calls", type=int, required=False, help="gateway attempts per MCP call (<= 8)")
    parser.add_argument("--deadline-s", type=float, required=False, help="run deadline per MCP call (<= 90)")
    parser.add_argument("--query-timeout-ms", type=int, required=False, help="query timeout (<= 5000)")
    parser.add_argument("--max-rows", type=int, required=False, help="row cap per query (<= 1000)")
    parser.add_argument("--max-output-bytes", type=int, required=False, help="tool payload byte cap (<= 16384)")
    return parser


def _refuse(message: str) -> int:
    sys.stderr.write("mini-data-agent-mcp: startup refused: " + redact_text(message) + "\n")
    sys.stderr.flush()
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code in (0, None) else _refuse("invalid arguments")
    except argparse.ArgumentError:
        return _refuse("invalid arguments")
    import importlib.util

    if importlib.util.find_spec("mcp") is None or importlib.util.find_spec("mcp_types") is None:
        return _refuse("the optional MCP extra is not installed; install mini-data-agent[mcp]")
    from mini_data_agent.mcp_adapter import server
    from mini_data_agent.mcp_adapter.config import StartupError, bind_startup

    overrides: dict[str, int | float] = {}
    for flag, key in (
        ("max_tool_calls", "max_tool_attempts"),
        ("deadline_s", "run_deadline_s"),
        ("query_timeout_ms", "query_timeout_ms"),
        ("max_rows", "max_rows"),
        ("max_output_bytes", "max_output_bytes"),
    ):
        value = getattr(args, flag)
        if value is not None:
            overrides[key] = value
    try:
        config = bind_startup(
            args.workspace,
            semantic_config=args.semantic_config,
            display_name=args.server_name,
            budget_overrides=overrides,
        )
    except StartupError as exc:
        return _refuse(f"{exc.code}: {exc.safe_message}")
    return server.run(config)


if __name__ == "__main__":
    sys.exit(main())
