"""Official MCP Python SDK walkthrough for ``mini-data-agent-mcp`` (P5-C).

Starts the installed stdio server with the official ``mcp`` client
(``mcp==2.3.0``, v2 API ``mcp.Client`` + ``mcp.client.stdio.stdio_client``),
then calls the six tools in order:

    list_assets -> describe_asset -> profile_asset -> inspect_relationship
    -> get_semantics -> compute_metric

and a short status tour that reaches all five terminal statuses plus one
JSON-RPC ``-32602`` protocol error.

Expected numbers are computed in this file, in pure Python, from the literal
rows of the synthetic ``commerce`` fixture (see ``COMMERCE_ROWS``). They do
not come from the engine, the semantic compiler, or any test oracle.

The script needs no model, API key, network or private data. It writes the
full result envelopes to ``--out`` (default ``./p5_mcp_demo_out``) and the
server's stderr log next to them. stdout of this script is a short report.

Usage (after the quickstart has built ``./ws``)::

    .venv/bin/python examples/p5_mcp/sdk_demo.py \
        --server .venv/bin/mini-data-agent-mcp --workspace ./ws --check
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

import anyio

EXPECTED_TOOLS = [
    "data_agent_list_assets",
    "data_agent_describe_asset",
    "data_agent_profile_asset",
    "data_agent_inspect_relationship",
    "data_agent_get_semantics",
    "data_agent_compute_metric",
]

# Literal rows of `python -m mini_data_agent fixture --dataset commerce`
# (src/mini_data_agent/commerce_fixture.py). The hidden table
# `internal_margin` exists in the database but is not in the policy scope.
COMMERCE_ROWS = {
    "sale_lines": [  # (line_id, state, amount_cents)
        (1, "paid", 1000),
        (2, "paid", 1500),
        (3, "paid", 1000),
        (4, "cancelled", 900),
    ],
    "refund_events": [  # (refund_id, line_id, state, refund_cents)
        (1, 1, "settled", 200),
        (2, 1, "settled", 150),
        (3, 3, "pending", 80),
        (4, 4, "settled", 400),
    ],
}


def independent_expectations() -> dict[str, Any]:
    """Pure-Python expected values from the literal rows. No SQL, no engine."""

    sales = COMMERCE_ROWS["sale_lines"]
    refunds = COMMERCE_ROWS["refund_events"]
    paid_lines = {line for line, state, _ in sales if state == "paid"}
    gross = sum(amount for _, state, amount in sales if state == "paid")
    settled_on_paid = sum(
        cents for _, line, state, cents in refunds if state == "settled" and line in paid_lines
    )
    left_keys = [line for line, _, _ in sales]
    right_keys = [line for _, line, _, _ in refunds]
    return {
        "gross_paid_sales": gross,  # 1000 + 1500 + 1000 = 3500
        "settled_refund": settled_on_paid,  # 200 + 150 = 350 (refund 3 pending, refund 4 on cancelled line 4)
        "net_paid_sales": gross - settled_on_paid,  # 3150
        "profile_sale_lines": {
            "row_count": len(sales),
            "amount_cents": {"min": min(a for *_, a in sales), "max": max(a for *_, a in sales)},
            "state_distinct": len({s for _, s, _ in sales}),
        },
        "relationship": {
            "left_rows": len(left_keys),
            "right_rows": len(right_keys),
            "matched_keys": len(set(left_keys) & set(right_keys)),
            "unmatched_left_keys": len(set(left_keys) - set(right_keys)),
            "unmatched_right_keys": len(set(right_keys) - set(left_keys)),
        },
    }


class Report:
    def __init__(self, out: Path, check: bool) -> None:
        self.out = out
        self.check = check
        self.failures: list[str] = []
        self.steps: list[dict[str, Any]] = []

    def record(self, step: str, outcome: dict[str, Any], summary: dict[str, Any]) -> None:
        self.steps.append({"step": step, **summary})
        (self.out / f"{len(self.steps):02d}_{step}.json").write_text(
            json.dumps(outcome, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        print(f"[{len(self.steps):02d}] {step}: " + json.dumps(summary, sort_keys=True, ensure_ascii=False))

    def expect(self, label: str, ok: bool) -> None:
        if not ok:
            self.failures.append(label)
            print(f"     CHECK FAILED: {label}")


@asynccontextmanager
async def session(server: str, workspace: Path, flags: list[str], errlog: Path, mode: str = "auto") -> AsyncIterator[Any]:
    from mcp import Client, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(command=server, args=["--workspace", str(workspace), *flags])
    with errlog.open("a", encoding="utf-8") as handle:
        async with Client(stdio_client(params, errlog=handle), mode=mode, read_timeout_seconds=120) as client:
            yield client


async def call(client: Any, name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
    """One tools/call. Returns either a tool result or a JSON-RPC error record."""

    from mcp.shared.exceptions import MCPError

    try:
        result = await client.call_tool(name, arguments)
    except MCPError as exc:
        error = getattr(exc, "error", None)
        return {"kind": "jsonrpc_error", "code": getattr(error, "code", None), "message": getattr(error, "message", str(exc))}
    envelope = result.structured_content
    text_matches = isinstance(envelope, dict) and json.loads(result.content[0].text) == envelope
    return {"kind": "tool_result", "isError": bool(result.is_error), "text_equals_structured": text_matches, "structuredContent": envelope}


def brief(outcome: dict[str, Any]) -> dict[str, Any]:
    if outcome["kind"] == "jsonrpc_error":
        return {"jsonrpc_error": outcome["code"], "message": outcome["message"]}
    env = outcome["structuredContent"]
    summary = {
        "isError": outcome["isError"],
        "status": env["status"],
        "result_class": env["result_class"],
        "certified": env["certified"],
        "evidence": len(env["evidence_ids"]),
    }
    result = env.get("result") or {}
    if env["tool"] == "data_agent_compute_metric":
        summary["value"] = result.get("value")
        summary["unit"] = result.get("unit")
    if env["status"] not in ("completed",):
        summary["limitations"] = env["limitations"][:2]
    return summary


async def main_flow(args: argparse.Namespace, report: Report, expected: dict[str, Any]) -> None:
    errlog = report.out / "server_stderr.log"
    async with session(args.server, args.workspace, ["--semantic-config", args.semantic_config], errlog) as client:
        report.record("negotiated", {"protocol_version": client.protocol_version},
                      {"protocol_version": client.protocol_version})

        tools = await client.list_tools()
        names = [tool.name for tool in tools.tools]
        report.record("tools_list", {"tools": [t.model_dump(mode="json", by_alias=True) for t in tools.tools]}, {"tools": names})
        report.expect("exactly six tools", sorted(names) == sorted(EXPECTED_TOOLS))

        out = await call(client, "data_agent_list_assets", {})
        assets = [a["asset_id"] for a in (out["structuredContent"]["result"] or {}).get("assets", [])]
        report.record("list_assets", out, {**brief(out), "assets": assets})
        report.expect("assets are the two permitted tables", sorted(assets) == ["main.refund_events", "main.sale_lines"])

        out = await call(client, "data_agent_describe_asset", {"asset_id": "main.sale_lines"})
        columns = [c["name"] for c in (out["structuredContent"]["result"] or {}).get("columns", [])]
        report.record("describe_asset", out, {**brief(out), "columns": columns})
        report.expect("describe completed", out["structuredContent"]["status"] == "completed")

        out = await call(client, "data_agent_profile_asset", {"asset_id": "main.sale_lines", "columns": ["line_id", "state", "amount_cents"]})
        profile = out["structuredContent"]["result"] or {}
        amount = (profile.get("columns") or {}).get("amount_cents") or {}
        state = (profile.get("columns") or {}).get("state") or {}
        report.record("profile_asset", out, {**brief(out), "row_count": profile.get("aggregate_row_count"),
                                              "amount_min": amount.get("min"), "amount_max": amount.get("max")})
        want = expected["profile_sale_lines"]
        report.expect("profile row count", profile.get("aggregate_row_count") == want["row_count"])
        report.expect("profile amount bounds", (amount.get("min"), amount.get("max")) == (want["amount_cents"]["min"], want["amount_cents"]["max"]))
        report.expect("profile state distinct", state.get("distinct_count") == want["state_distinct"])
        report.expect("profile is an observation, not certified",
                      out["structuredContent"]["result_class"] == "observation" and out["structuredContent"]["certified"] is False)

        out = await call(client, "data_agent_inspect_relationship", {
            "left_asset_id": "main.sale_lines", "left_column": "line_id",
            "right_asset_id": "main.refund_events", "right_column": "line_id",
        })
        rel = out["structuredContent"]["result"] or {}
        derived = out["structuredContent"].get("derived") or {}
        report.record("inspect_relationship", out, {**brief(out), "derived": derived.get("observed_cardinality"),
                                                     "derived_status": derived.get("status")})
        report.expect("relationship stays observed_unconfirmed", derived.get("status") == "observed_unconfirmed")
        for key, value in expected["relationship"].items():
            report.expect(f"relationship {key} = {value}", rel.get(key) == value)

        out = await call(client, "data_agent_get_semantics", {"metric_id": "net_paid_sales"})
        report.record("get_semantics", out, {**brief(out), "config_hash": out["structuredContent"]["config_hash"]})
        report.expect("get_semantics completed", out["structuredContent"]["status"] == "completed")
        sealed = json.loads((args.workspace / args.semantic_config).read_text(encoding="utf-8"))
        report.expect("config_hash equals the sealed file canonical_hash",
                      out["structuredContent"]["config_hash"] == sealed.get("canonical_hash"))

        for metric in ("net_paid_sales", "gross_paid_sales"):
            out = await call(client, "data_agent_compute_metric", {"metric_id": metric, "version": "1"})
            env = out["structuredContent"]
            report.record(f"compute_metric_{metric}", out, brief(out))
            report.expect(f"{metric} certified", env["status"] == "completed" and env["certified"] is True)
            report.expect(f"{metric} value {expected[metric]}", (env["result"] or {}).get("value") == expected[metric])

        # needs_verification: unknown metric id. Safe noncertification, isError false, no value.
        out = await call(client, "data_agent_compute_metric", {"metric_id": "net_paid_sales_v9", "version": "1"})
        env = out["structuredContent"]
        report.record("unknown_metric", out, brief(out))
        report.expect("unknown metric -> needs_verification, no value",
                      env["status"] == "needs_verification" and env["certified"] is False
                      and (env["result"] or {}).get("value") is None and out["isError"] is False)

        # rejected: the hidden table exists in the database but is outside the policy scope.
        out = await call(client, "data_agent_describe_asset", {"asset_id": "main.internal_margin"})
        env = out["structuredContent"]
        report.record("hidden_asset", out, brief(out))
        report.expect("hidden asset -> rejected, isError true", env["status"] == "rejected" and out["isError"] is True)

        # JSON-RPC protocol error: version must be a string ("1"), not the integer 1.
        out = await call(client, "data_agent_compute_metric", {"metric_id": "net_paid_sales", "version": 1})
        report.record("integer_version", out, brief(out))
        report.expect("integer version -> JSON-RPC -32602", out.get("code") == -32602)


async def status_tour(args: argparse.Namespace, report: Report) -> None:
    errlog = report.out / "server_stderr.log"
    metric = {"metric_id": "net_paid_sales", "version": "1"}
    variants = [
        ("no_semantic_config", [], "needs_verification", False),
        ("budget_one_gateway_call", ["--semantic-config", args.semantic_config, "--max-tool-calls", "1"], "budget_exhausted", True),
        ("query_timeout_1ms", ["--semantic-config", args.semantic_config, "--query-timeout-ms", "1"], "run_error", True),
    ]
    for label, flags, status, is_error in variants:
        async with session(args.server, args.workspace, flags, errlog) as client:
            out = await call(client, "data_agent_compute_metric", metric)
        env = out["structuredContent"]
        report.record(f"tour_{label}", out, brief(out))
        report.expect(f"{label} -> {status}", env["status"] == status and out["isError"] is is_error
                      and env["certified"] is False and (env["result"] or {}).get("value") is None)


def raw_stdout_check(args: argparse.Namespace, report: Report) -> None:
    """Every stdout line of a raw stdio session must be JSON-RPC 2.0."""

    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "raw-check", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    stdin = "".join(json.dumps(m) + "\n" for m in messages)
    proc = subprocess.run(
        [args.server, "--workspace", str(args.workspace), "--semantic-config", args.semantic_config],
        input=stdin.encode(), capture_output=True, timeout=60,
    )
    lines = [line for line in proc.stdout.decode().splitlines() if line.strip()]
    parsed = []
    for line in lines:
        try:
            obj = json.loads(line)
            parsed.append(obj.get("jsonrpc") == "2.0")
        except ValueError:
            parsed.append(False)
    summary = {"exit": proc.returncode, "stdout_lines": len(lines), "all_jsonrpc": all(parsed) and bool(parsed),
               "stderr_lines": len(proc.stderr.decode().splitlines())}
    report.record("raw_stdout_hygiene", {"stdout_lines": lines, "stderr": proc.stderr.decode().splitlines()}, summary)
    report.expect("raw stdout is JSON-RPC only", summary["all_jsonrpc"] and proc.returncode == 0)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--server", required=True, help="path to the installed mini-data-agent-mcp console script")
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--semantic-config", default="semantic.json")
    parser.add_argument("--out", type=Path, default=Path("p5_mcp_demo_out"))
    parser.add_argument("--check", action="store_true", help="exit 1 if any expectation fails")
    args = parser.parse_args()
    args.workspace = args.workspace.resolve()
    args.out.mkdir(parents=True, exist_ok=True)
    report = Report(args.out, args.check)
    expected = independent_expectations()
    print("independent expectations: " + json.dumps({k: expected[k] for k in ("gross_paid_sales", "settled_refund", "net_paid_sales")}))

    anyio.run(main_flow, args, report, expected)
    anyio.run(status_tour, args, report)
    raw_stdout_check(args, report)

    statuses = sorted({s["status"] for s in report.steps if "status" in s})
    summary = {"expected": expected, "steps": report.steps, "statuses_observed": statuses, "failures": report.failures}
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"statuses observed: {statuses}")
    print(f"checks failed: {len(report.failures)}")
    return 1 if (args.check and report.failures) else 0


if __name__ == "__main__":
    sys.exit(main())
