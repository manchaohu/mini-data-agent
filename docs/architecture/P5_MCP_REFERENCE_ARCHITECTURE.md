# P5 MCP reference architecture (as implemented)

Status: research preview, private. Describes the code merged at `5ac08fb4` (P5-B code `7137902`). It does not describe a hosted service, remote transport, multi-tenant server or production security boundary. P4 remains strict **NOT ACCEPTED (15/18)**.

The diagrams are Mermaid source, so they are editable text and GitHub renders them. Every box names the module that implements it.

## 1. Wire path of one `tools/call`

```mermaid
flowchart LR
    subgraph HOST["MCP host process (untrusted caller)"]
        C["Official SDK client<br/>mcp==2.3.0 Client + stdio_client<br/>or MCP Inspector CLI 2.17.0"]
    end

    subgraph SERVER["mini-data-agent-mcp process (one per workspace)"]
        direction TB
        CLI["cli.main<br/>argparse, exit 2 on refusal<br/>stdout untouched"]
        BIND["config.bind_startup<br/>pins snapshot, scope, policy sha256,<br/>manifest sha256, semantic config sha256,<br/>budget ceilings, startup_config_digest"]
        SRV["server.build_server<br/>SDK low-level Server, stdio only<br/>list_tools: 6 fixed tools<br/>call_tool: anyio.Lock (serial)"]
        SVC["service.ToolService.call<br/>1. validate_arguments (closed schema)<br/>2. current_pin_problem (re-hash pins)<br/>3. one engine task per call"]
        MAP["service._from_task_result<br/>re-read evidence + trace, check task,<br/>snapshot, call ids; certified only if<br/>status=completed AND payload certified"]
    end

    subgraph ENGINE["Existing engine (unchanged by P5)"]
        direction TB
        ORCH["orchestrator.run_bound (5 observation tools)<br/>orchestrator.run_workflow (compute_metric)"]
        LOCK["fixtures.workspace_lock<br/>flock .run.lock, LOCK_NB<br/>busy -> run_error"]
        GW["gateway.Gateway.dispatch<br/>policy scope + column allowlist,<br/>SQLGlot allowlist, budgets"]
        SEM["semantic_runtime.bind_semantic<br/>metric_compiler (fanout-safe plan)<br/>semantic_verify.verify_metric_finish"]
        DB[("DuckDB 2.0.1<br/>read_only connection,<br/>enable_external_access=false")]
        EV["EvidenceStore / trace / audit"]
    end

    C -- "JSON-RPC 2.0 over stdin/stdout<br/>tools/list, tools/call" --> SRV
    CLI --> BIND --> SRV
    SRV --> SVC --> ORCH
    ORCH --> LOCK --> GW
    ORCH --> SEM --> GW
    GW --> DB
    GW --> EV
    SVC --> MAP
    MAP -- "CallToolResult<br/>structuredContent p5.mcp.1<br/>isError per status" --> C
```

Reading the diagram:

* **Trusted startup binding.** The operator writes the server command line (`--workspace`, `--semantic-config`, budget flags) into the host configuration. `bind_startup` validates the sealed workspace and pins its identities once. No tool argument can name a workspace, file, scope, snapshot, SQL text or config; such keys are rejected with JSON-RPC `-32602` (MCP-03, MCP-13).
* **Per-call re-check.** Before each call `current_pin_problem` re-hashes the policy, manifest and semantic config. A change returns `run_error` with `binding_changed: <code>`. The engine also re-hashes the database around each query.
* **Serialization.** One `anyio.Lock` per server process runs one engine task at a time. Across processes the workspace `flock` is the authority and does not queue: a second process gets `run_error` (`workspace busy`). Run one server per workspace (finding F3).
* **Gateway path.** The adapter never opens DuckDB and never builds SQL. Observation tools issue exactly one `Gateway.dispatch`. `compute_metric` runs the same named-metric workflow as `python -m mini_data_agent run --execution-mode workflow` and is certified only by `verify_metric_finish`.
* **Optional extra.** Only `mcp_adapter/server.py` imports the `mcp` SDK. With `pip install .` (no extra) the core CLI works and `mini-data-agent-mcp` refuses with exit 2.

## 2. Trust and write boundaries

```mermaid
flowchart TB
    subgraph OP["Operator-trusted (exclusive write access required)"]
        HOSTCFG["host config: server command line"]
        subgraph WS["Workspace directory"]
            RO["Read-only to the server process<br/>fixture.duckdb, manifest.json,<br/>policy.json, semantic config JSON"]
            RW["Written by the server process<br/>audit.jsonl, evidence/ev-*.json,<br/>evidence/*.payload.json,<br/>traces/mcp-*.json, .run.lock"]
        end
    end
    subgraph UNTRUSTED["Untrusted input"]
        ARGS["tool name + arguments from the host"]
        DATA["text values inside the data<br/>(profile min/max may contain<br/>instruction-like strings)"]
    end
    subgraph OUT["Returned to host"]
        ENV["structuredContent (p5.mcp.1)<br/>+ identical JSON text content"]
        ERR["stderr: one redacted line per call"]
    end
    ARGS -->|closed inputSchema, -32602 on mismatch| RO
    RO --> RW
    DATA --> ENV
    RW --> ENV
```

* **Business data is read-only; the process is not filesystem read-only.** The server writes audit, evidence, trace and lock files inside the workspace (ADR-0012 A7). The database, policy, manifest and semantic config are never modified (verified by digest in MCP-16 and in the P5-B review).
* **Exclusive write access.** Anyone who can write the workspace can change what the next call computes. Startup pins detect most changes, but finding F2 records a narrow window between the pre-call check and the engine's semantic bind. Give only the operator write access to the workspace, for example `umask 077` before creating it. This is a local process binding, not a sandbox or tenant boundary.
* **File modes.** The engine does not set file modes. Files inherit the process umask (0644/0755 under the common 022). Use a 0700 workspace on shared hosts. See the P5-C/D readiness report, item E3.
* **Untrusted data.** Profile values are returned as data. The server instructions and tool descriptions say so, but this is not a guarantee against prompt injection in a model client.

## 3. Result classes and status mapping

| Engine status | `isError` | `result_class` | `certified` | Meaning for a client |
|---|---|---|---|---|
| `completed` (observation tool) | false | `observation` | false | The bounded gateway observation finished with owned, untruncated evidence. Not a business result. |
| `completed` (`compute_metric`) | false | `certified_metric` | true | A confirmed metric passed every mandatory rule and the verifier. This is the only case with a business value. |
| `needs_verification` | false | `none` | false | Safe non-certification: unknown metric/version, no config bound, failed data-quality rule, truncated output. Not a success. Value is `null`. |
| `rejected` | true | `none` | false | Policy denial, for example a hidden table or column. |
| `run_error` | true | `none` | false | Engine or binding failure: query timeout, workspace busy, changed pins. |
| `budget_exhausted` | true | `none` | false | The configured budget cannot cover the required coverage. No partial value. |
| (invalid arguments, unknown tool) | JSON-RPC error `-32602` | — | — | Request shape error, not a tool result. |

`observed_cardinality` from `inspect_relationship` is always `observed_unconfirmed`.

## 4. What is not in this architecture

No HTTP/SSE transport, OAuth, tenant authentication, arbitrary SQL tool, file tool, network tool, approval/admin tool, background job, model loop or auto-approval of semantics. No Windows support: the workspace lock uses `fcntl.flock`.
