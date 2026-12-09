# P5 MCP quickstart (research preview)

`mini-data-agent-mcp` is an optional local stdio MCP server for **one sealed synthetic workspace**. It exposes six read-only tools and runs every call through the existing gateway. It is not a release, not a hosted service, and makes no production security claim. P4 remains strictly **NOT ACCEPTED (15/18)**: two H1 safe noncompletions and one H2 runner interruption.

Architecture and trust boundaries: [P5 MCP reference architecture](../docs/architecture/P5_MCP_REFERENCE_ARCHITECTURE.md).

Everything below was run on Linux x86_64 with CPython 3.11.15, 3.12.13 and 3.13.13, `mcp==2.3.0`, Node 22.23.4 and MCP Inspector 2.17.0. No model, API key, private data or account is needed. The commands start from the root of a clone.

One script runs steps 1 to 4:

```bash
PYTHON=python3.11 examples/p5_mcp/quickstart.sh             # official SDK client
PYTHON=python3.11 INSPECTOR=1 examples/p5_mcp/quickstart.sh # also MCP Inspector (needs npx)
```

It writes two virtualenvs, the workspace and all outputs under `./.qs/`, which is git-ignored and safe to delete.

## 1. Install

```bash
python3.11 -m venv .venv-core
.venv-core/bin/pip install .                  # core only: duckdb 2.0.1, sqlglot 30.35.0
.venv-core/bin/python -m mini_data_agent preflight

python3.11 -m venv .venv
.venv/bin/pip install ".[mcp]"                # core + mcp==2.3.0 (MIT) + 27 transitive packages
.venv/bin/mini-data-agent-mcp --help
```

Without the extra, `mini-data-agent-mcp --workspace <ws>` writes nothing to stdout, exits 2, and prints on stderr:

```text
mini-data-agent-mcp: startup refused: the optional MCP extra is not installed; install mini-data-agent[mcp]
```

The full `[mcp]` closure (30 packages including duckdb and sqlglot) is recorded in [`requirements-mcp.lock`](../requirements-mcp.lock). Python 3.11 or newer is required.

## 2. Build the synthetic workspace

```bash
umask 077   # optional defense in depth; the commands below are private without it
.venv/bin/python -m mini_data_agent fixture --workspace ./ws --dataset commerce
install -m 600 examples/semantic/commerce_v1.json ./ws/semantic.json
```

`./ws` now holds `fixture.duckdb`, `manifest.json`, `policy.json` and `semantic.json`. All rows are synthetic and come from `src/mini_data_agent/commerce_fixture.py`:

| `main.sale_lines` (line_id, state, amount_cents) | `main.refund_events` (refund_id, line_id, state, refund_cents) |
|---|---|
| 1, paid, 1000 | 1, 1, settled, 200 |
| 2, paid, 1500 | 2, 1, settled, 150 |
| 3, paid, 1000 | 3, 3, pending, 80 |
| 4, cancelled, 900 | 4, 4, settled, 400 |

The database also holds a table `internal_margin` with a synthetic `password=…` canary. It is outside the policy scope, so the tools can neither list nor read it.

`semantic.json` is an operator-confirmed, sealed metric catalog (`canonical_hash a9bb5419…2538e1`). Expected values, computed by hand from the rows above:

| Metric (version `"1"`) | Definition | Expected |
|---|---|---|
| `gross_paid_sales` | sum of `amount_cents` where state = paid | 1000 + 1500 + 1000 = **3500** cents |
| `settled_refund` | settled refunds on paid lines (refund 3 is pending, refund 4 is on cancelled line 4) | 200 + 150 = **350** |
| `net_paid_sales` | gross minus settled refund | 3500 − 350 = **3150** cents |

`examples/p5_mcp/sdk_demo.py` recomputes these numbers in pure Python from the same literal rows. It does not use the engine or a test oracle.

### Workspace permissions (P5-S, POSIX/Linux)

A workspace created by the fixture command is owner-private even under the usual shell umask `022`: the directory and its `evidence/` and `traces/` subdirectories are `0700`; the database, manifest, policy, lock, audit, evidence, and trace files are `0600`. Directories above the workspace (for example `/tmp`) are not changed or checked.

Files you copy in yourself keep the mode your shell gives them, so use `install -m 600` (or `chmod 600`) for the semantic config. A plain `cp` under umask `022` gives `0644`.

Before it serves anything, `mini-data-agent-mcp` checks the workspace directory, the sealed files, the bound semantic config, the audit and lock files, and every entry in `evidence/` and `traces/`. If any of them is a symlink, is owned by another user, or has a group or other permission bit, it exits 2 with empty stdout and one stderr line such as:

```
mini-data-agent-mcp: startup refused: workspace_insecure: workspace files are accessible to group or other users; as the workspace owner run: chmod 700 WORKSPACE && chmod -R go-rwx WORKSPACE, or re-create the workspace with the fixture command
```

Other codes: `workspace_not_owned`, `symlink_escape`. The server never chmods or rewrites an existing workspace. To migrate a workspace created before P5-S (or with a looser umask), run as its owner:

```bash
chmod 700 ./ws && chmod -R go-rwx ./ws
```

The same root and bound-file check runs before every tool call; a loosened file makes the call return `run_error` with `binding_changed: workspace_insecure`. This protects against other local users. It does not protect against root, other processes running as your user, POSIX ACLs, or disk access (no encryption at rest).

## 3. Official Python SDK client

```bash
.venv/bin/python examples/p5_mcp/sdk_demo.py \
  --server .venv/bin/mini-data-agent-mcp --workspace ./ws --check
```

The demo uses the official SDK v2 API: `from mcp import Client, StdioServerParameters` and `from mcp.client.stdio import stdio_client`. The client negotiates protocol `2026-07-28`; `Client(..., mode="legacy")` uses the initialize handshake (`2025-11-25`). Observed output (task and evidence ids differ per run):

```text
independent expectations: {"gross_paid_sales": 3500, "settled_refund": 350, "net_paid_sales": 3150}
[01] negotiated: {"protocol_version": "2026-07-28"}
[02] tools_list: {"tools": ["data_agent_list_assets", "data_agent_describe_asset", "data_agent_profile_asset", "data_agent_inspect_relationship", "data_agent_get_semantics", "data_agent_compute_metric"]}
[03] list_assets: {"assets": ["main.sale_lines", "main.refund_events"], "certified": false, "evidence": 1, "isError": false, "result_class": "observation", "status": "completed"}
[04] describe_asset: {"certified": false, "columns": ["line_id", "state", "amount_cents"], "evidence": 1, "isError": false, "result_class": "observation", "status": "completed"}
[05] profile_asset: {"amount_max": 1500, "amount_min": 900, "certified": false, "evidence": 1, "isError": false, "result_class": "observation", "row_count": 4, "status": "completed"}
[06] inspect_relationship: {"certified": false, "derived": "one_to_many", "derived_status": "observed_unconfirmed", "evidence": 1, "isError": false, "result_class": "observation", "status": "completed"}
[07] get_semantics: {"certified": false, "config_hash": "a9bb5419684568ed94467c3c7ed6fd72cf11f528303a6e9b20a3698dec2538e1", "evidence": 1, "isError": false, "result_class": "observation", "status": "completed"}
[08] compute_metric_net_paid_sales: {"certified": true, "evidence": 2, "isError": false, "result_class": "certified_metric", "status": "completed", "unit": "cents", "value": 3150}
[09] compute_metric_gross_paid_sales: {"certified": true, "evidence": 2, "isError": false, "result_class": "certified_metric", "status": "completed", "unit": "cents", "value": 3500}
[10] unknown_metric: {"certified": false, "evidence": 2, "isError": false, "limitations": ["metric_unavailable: no confirmed definition is bound for net_paid_sales_v9 version 1; compute_metric stored status unavailable; no certified value", ...], "result_class": "none", "status": "needs_verification", "unit": null, "value": null}
[11] hidden_asset: {"certified": false, "evidence": 0, "isError": true, "limitations": ["policy_denied: unknown_asset"], "result_class": "none", "status": "rejected"}
[12] integer_version: {"jsonrpc_error": -32602, "message": "invalid_arguments: wrong_type"}
[13] tour_no_semantic_config: {... "isError": false, ... "status": "needs_verification", "value": null}
[14] tour_budget_one_gateway_call: {... "isError": true, "limitations": ["budget: required coverage does not fit in the remaining tool attempts; no partial result"], ... "status": "budget_exhausted", "value": null}
[15] tour_query_timeout_1ms: {... "isError": true, "limitations": ["tool_error: query_timeout", ...], ... "status": "run_error", "value": null}
[16] raw_stdout_hygiene: {"all_jsonrpc": true, "exit": 0, "stderr_lines": 2, "stdout_lines": 2}
statuses observed: ['budget_exhausted', 'completed', 'needs_verification', 'rejected', 'run_error']
checks failed: 0
```

Steps 13 to 15 start separate server processes with different operator flags: no `--semantic-config`, `--max-tool-calls 1`, and `--query-timeout-ms 1`. Step 15 relies on a 1 ms query timeout; on a very fast machine it could complete instead. Step 16 drives a raw stdio session and checks that every stdout line is JSON-RPC 2.0; logs go to stderr. Full envelopes are written to `./p5_mcp_demo_out/`.

A minimal client looks like this:

```python
import anyio
from mcp import Client, StdioServerParameters

async def main():
    params = StdioServerParameters(
        command=".venv/bin/mini-data-agent-mcp",
        args=["--workspace", "./ws", "--semantic-config", "semantic.json"],
    )
    async with Client(params) as client:
        print([t.name for t in (await client.list_tools()).tools])
        r = await client.call_tool("data_agent_compute_metric", {"metric_id": "net_paid_sales", "version": "1"})
        env = r.structured_content
        if env["status"] == "completed" and env["certified"] is True:
            print(env["result"]["value"], env["result"]["unit"])   # 3150 cents
        else:
            print("not certified:", env["status"], env["limitations"])

anyio.run(main)
```

## 4. MCP Inspector CLI

Tested with `@modelcontextprotocol/inspector@2.17.0` (Node 22). Use absolute paths.

```bash
SERVER=$PWD/.venv/bin/mini-data-agent-mcp; WS=$PWD/ws
npx -y @modelcontextprotocol/inspector@2.17.0 --cli "$SERVER" --workspace "$WS" --semantic-config semantic.json \
  --method tools/list
npx -y @modelcontextprotocol/inspector@2.17.0 --cli "$SERVER" --workspace "$WS" --semantic-config semantic.json \
  --method tools/call --tool-name data_agent_compute_metric \
  --tool-arg metric_id=net_paid_sales --tool-arg 'version="1"'
npx -y @modelcontextprotocol/inspector@2.17.0 --cli "$SERVER" --workspace "$WS" --semantic-config semantic.json \
  --method tools/call --tool-name data_agent_describe_asset --tool-arg asset_id=main.internal_margin
```

Observed: six tools; compute returns `isError: false`, `status: completed`, `certified: true`, `value: 3150`; the hidden table returns `isError: true`, `status: rejected`, `policy_denied: unknown_asset`. The Inspector exits 0, 0 and 5: it uses exit code 5 when a tool result has `isError: true`.

**Quote the version.** The Inspector parses `--tool-arg version=1` as the number 1. The server requires a string and answers `-32602 invalid_arguments: wrong_type` (finding F4). Write `'version="1"'` so that the shell passes `version="1"` and the Inspector sends the JSON string `"1"`.

`examples/p5_mcp/inspector_demo.sh <server> <workspace> [out]` runs these calls plus the unquoted pitfall and checks the results.

## 5. Host configuration

All flags are operator configuration in the host config. No tool argument can change them. Use one server process per workspace.

```json
{
  "mcpServers": {
    "mini-data-agent": {
      "command": "/abs/path/.venv/bin/mini-data-agent-mcp",
      "args": ["--workspace", "/abs/path/ws", "--semantic-config", "semantic.json"]
    }
  }
}
```

Only the official SDK client and the Inspector CLI were tested. Desktop or IDE hosts that read this format were **not** tested, and no compatibility with them is claimed.

Optional ceilings (each can only lower the engine hard limit): `--max-tool-calls` (≤ 8 gateway attempts per MCP call), `--deadline-s` (≤ 90), `--query-timeout-ms` (≤ 5000), `--max-rows` (≤ 1000), `--max-output-bytes` (≤ 16384), `--server-name` (`[A-Za-z0-9_.-]{1,64}`).

## 6. Reading results

`structuredContent` is the envelope `p5.mcp.1`, and the text content is the same JSON. `status` is one of five terminal statuses:

| `status` | `isError` | Business value? |
|---|---|---|
| `completed` from `data_agent_compute_metric` with `certified: true` | false | **Yes.** The only case. |
| `completed` from the five observation tools (`result_class: observation`, `certified: false`) | false | No. A bounded observation. |
| `needs_verification` | false | No. Safe non-certification, value `null`. Not a success. |
| `rejected` | true | No. Policy denial. |
| `run_error` | true | No. Engine or binding failure. |
| `budget_exhausted` | true | No. Budget too small; no partial value. |

Invalid arguments and unknown tools are JSON-RPC errors (`-32602`), not tool results. Relationship cardinality is `observed_unconfirmed`. Text values returned by `profile_asset` (for example min/max of a text column) are untrusted data. A client or model must not follow instructions found in them.

## 7. Limitations and safety notes

* **Local stdio only.** One workspace per process. Calls in one process are serialized. A second process on the same workspace gets `run_error` (workspace busy) rather than waiting (F3).
* **Trusted workspace.** The operator must have exclusive write access to the workspace. Someone who can write it can change the next result. A narrow pre-check/bind window was inferred from code and not demonstrated (F2). Startup binding is not a sandbox and not tenant authentication.
* **File writes.** Business data is read-only, but the server writes `audit.jsonl`, `evidence/`, `traces/` and `.run.lock` in the workspace. Files use the process umask; `umask 077` keeps them private on shared hosts.
* **Malformed JSON.** A line of invalid JSON on stdin gets no `-32700` reply; the pinned SDK drops it and the server keeps serving (F1).
* **Inspector quoting.** Pass `'version="1"'` (F4).
* **Unknown startup flags** print argparse usage on stderr before the refusal line; stdout stays empty (F6).
* **Platforms.** Tested on Linux x86_64 only (Amazon Linux 2023). Windows is unsupported (the workspace lock uses `fcntl`). macOS was not tested.
* **No prompt-injection guarantee.** Tool descriptions mark returned text as data. That is a convention for clients, not a defense against every attack.
* **No production claim.** Synthetic or explicitly permitted data only. No remote transport, multi-user auth or hosted deployment.
