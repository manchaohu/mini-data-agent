"""Operator import command. Stdout carries one JSON document; exit 0 ok, 2 refused."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from mini_data_agent.evidence import redact_text
from mini_data_agent.importer.build import import_workspace
from mini_data_agent.importer.config import (
    ImportConfig,
    ImportLimits,
    ImportRefused,
    load_config_file,
    parse_source_shorthand,
)


def build_parser(prog: str = "mda import") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, description="Import local files into a new private workspace.")
    parser.add_argument("--workspace", required=True, help="new (or empty, owner-private) target directory")
    parser.add_argument("--config", help="import config JSON (schema mda.import.1)")
    parser.add_argument("--source", action="append", default=[], help="FORMAT:ASSET=PATH, duckdb:ASSET=PATH#TABLE")
    parser.add_argument("--scope-id", help="scope id when --source is used without --config")
    parser.add_argument("--dataset-id", help="dataset id when --source is used without --config")
    return parser


def main(argv: list[str] | None = None, prog: str = "mda import") -> int:
    parser = build_parser(prog)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code in (0, None) else 2
    try:
        if args.config:
            if args.source:
                raise ImportRefused("config_invalid", "use --config or --source, not both")
            config = load_config_file(args.config)
        else:
            if not args.source or not args.scope_id:
                raise ImportRefused("config_invalid", "give --config, or --source with --scope-id")
            sources = tuple(parse_source_shorthand(item) for item in args.source)
            config = ImportConfig(args.dataset_id or "dataset", args.scope_id, sources, ImportLimits())
        report = import_workspace(config, Path(args.workspace))
    except ImportRefused as exc:
        sys.stderr.write(f"import refused: {exc.code}: {redact_text(exc.safe_message)}\n")
        sys.stdout.write(json.dumps({"status": "refused", "code": exc.code, "message": redact_text(exc.safe_message)}, sort_keys=True) + "\n")
        return 2
    sys.stdout.write(json.dumps(report.as_dict(), sort_keys=True, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(prog="python -m mini_data_agent.importer"))
