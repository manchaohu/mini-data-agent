#!/usr/bin/env bash
# MCP Inspector CLI walkthrough for mini-data-agent-mcp (P5-C, case C05).
#
# Tested with @modelcontextprotocol/inspector@2.17.0 on Node 22. Requires
# network access to the npm registry the first time npx fetches the package.
#
# Usage: examples/p5_mcp/inspector_demo.sh <server-path> <workspace> [out-dir]
#   server-path  installed console script, e.g. .venv/bin/mini-data-agent-mcp
#   workspace    sealed workspace that contains semantic.json
#
# Each step writes the Inspector JSON output to <out-dir>/inspector_<step>.json.
# Exit status is 0 only when all three expectations hold:
#   tools/list -> six tools; compute -> completed + certified 3150;
#   hidden asset -> isError true, status rejected.
set -euo pipefail

SERVER=${1:?server path}
WS=${2:?workspace}
OUT=${3:-p5_mcp_inspector_out}
INSPECTOR="@modelcontextprotocol/inspector@2.17.0"
mkdir -p "$OUT"

# The Inspector CLI exits non-zero when a tool result has isError:true or a
# JSON-RPC error comes back. Record its exit code instead of aborting.
run() {  # run <step> <inspector args...>
  local step=$1; shift
  local code=0
  npx -y "$INSPECTOR" --cli "$SERVER" --workspace "$WS" --semantic-config semantic.json "$@" \
    >"$OUT/inspector_$step.json" 2>"$OUT/inspector_$step.err" || code=$?
  echo "$code" >"$OUT/inspector_$step.exit"
  echo "inspector $step exit=$code"
}

run list --method tools/list

# version must reach the server as the JSON string "1". The Inspector CLI
# parses an unquoted 1 as a number, which the server rejects with -32602.
# The single quotes keep the shell from removing the inner double quotes.
run compute --method tools/call --tool-name data_agent_compute_metric \
  --tool-arg metric_id=net_paid_sales --tool-arg 'version="1"'

run hidden --method tools/call --tool-name data_agent_describe_asset \
  --tool-arg asset_id=main.internal_margin

# Shows the F4 pitfall on purpose: the server answers -32602 wrong_type.
run unquoted_version --method tools/call --tool-name data_agent_compute_metric \
  --tool-arg metric_id=net_paid_sales --tool-arg version=1

python3 - "$OUT" <<'PY'
import json, sys
from pathlib import Path

out = Path(sys.argv[1])
def load(step):
    return json.loads((out / f"inspector_{step}.json").read_text())

tools = sorted(t["name"] for t in load("list")["tools"])
compute = load("compute")
hidden = load("hidden")
unquoted = (out / "inspector_unquoted_version.json").read_text() + (out / "inspector_unquoted_version.err").read_text()
checks = {
    "six tools": tools == sorted([
        "data_agent_list_assets", "data_agent_describe_asset", "data_agent_profile_asset",
        "data_agent_inspect_relationship", "data_agent_get_semantics", "data_agent_compute_metric"]),
    "compute completed+certified 3150": compute.get("isError") is False
        and compute["structuredContent"]["status"] == "completed"
        and compute["structuredContent"]["certified"] is True
        and compute["structuredContent"]["result"]["value"] == 3150,
    "hidden asset rejected": hidden.get("isError") is True
        and hidden["structuredContent"]["status"] == "rejected",
    "unquoted version=1 refused (-32602 wrong_type)": "wrong_type" in unquoted,
}
for name, ok in checks.items():
    print(("PASS " if ok else "FAIL ") + name)
exits = {step: int((out / f"inspector_{step}.exit").read_text()) for step in ("list", "compute", "hidden", "unquoted_version")}
summary = {"tools": tools, "inspector_exit_codes": exits,
           "compute": {k: compute["structuredContent"][k] for k in ("status", "certified")} | {"value": compute["structuredContent"]["result"]["value"], "isError": compute["isError"]},
           "hidden": {"status": hidden["structuredContent"]["status"], "isError": hidden["isError"], "limitations": hidden["structuredContent"]["limitations"]},
           "checks": checks}
(out / "inspector_summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
sys.exit(0 if all(checks.values()) else 1)
PY
