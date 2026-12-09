# P1 execution kernel — implementation-ready candidate v0.2

Scope: deterministic core only; no paid model calls, MCP, UI, caching, resume, external databases, free-form SQL analysis or full semantic compiler. P2 adds real model loop. A complete Stub run is a mechanism demonstration, not autonomous intelligence.

## Module and dependency plan
Python 3.11+ candidate; pyproject.toml, src layout, DuckDB + SQLGlot + pytest dev. Resolve compatible versions in actual environment, record exact lock and versions; no silent fallback. Use standard library dataclasses/typing/argparse initially. Files: contracts.py, policy.py, connector.py, tools.py, gateway.py, evidence.py, runtime_stub.py, cli.py, fixtures.py. Keep public contracts stable; split packages only when justified. No old repo import or third-party copied code.

## Trusted setup
CLI fixture command constructs a new dedicated DuckDB file from synthetic data, closes write connection. Runtime accepts only operator-configured workspace database, never a model-supplied path. Resolve canonical paths and reject symlink escape; load fixture and policy before any task. Scope has allowed fully qualified assets and column projection; expose only sanctioned tables, not raw system catalogs. P1 supports a single scope with full columns of allowed assets; no RLS/column-level enforcement claims. Data import beyond generated fixture is deferred until isolated ingestion is implemented.

Read-only connection plus explicit external access disabled and auto-extension installation/loading disabled where supported by selected version; validate configuration on startup and fail closed if required settings unavailable. Do not permit model-issued SET, PRAGMA, ATTACH, COPY, INSTALL, LOAD, table functions, external paths, UDFs, macros or unknown functions. Use worker subprocess with query deadline and bounded resources, close on timeout; no production sandbox claim without deployment isolation. Record actual platform controls and residual risks. Never expose unrestricted DB handle to runtime.

## Contracts (P1 subset of CORE_PROTOCOLS)
Task(task_id, goal, scope_id, budget, acceptance, schema_version="0.1"); trusted scope supplied by CLI.
Budget(max_calls, max_rows, max_output_bytes, query_timeout_ms, max_steps).
ToolCall(call_id, task_id, tool_name, arguments); reject unknown fields/tool names; repeat call IDs rejected; no recovery guarantee.
ToolResult(call_id, status, evidence_id?, error_code?, safe_message?); no raw traceback.
Evidence(evidence_id, task_id, call_id, snapshot_id, source_ref, statement, result_ref, content_hash, captured_at, truncated); hash canonical UTF-8 JSON payload; sort object keys; encode decimals as strings and dates ISO; no NaN. Snapshot hash over sealed fixture DB file, no mutation during run.
TaskResult(task_id, status, claims, evidence_ids, limitations, trace_ref, run_mode="stub"); claims each contain text/evidence_ids. Mandatory checks use independent evidence, not model text.
Policy deny and task status are separate: a denied call may be observed; Stub refusal scenario terminates rejected; no completed on failed mandatory check. Infrastructure exceptions run_error; unknown facts needs_verification; exhausted budgets budget_exhausted; completed only after contract checks.

## Tool boundary
list_assets({}); describe_asset({asset_id}); profile_asset({asset_id,columns}); execute_query({sql}). All through Gateway.dispatch(task_context,call). profile only fixed internal SQL using validated identifiers and bounded aggregates; no arbitrary sample strings by default. list/describe from trusted registry, not general system catalog. Tool payload contains structured values and explicit truncation; row cap applied via bounded fetch, byte cap on serialization; never infer full cardinality from truncated result.

execute_query: parse exactly one DuckDB-dialect query with SQLGlot. Support SELECT and nonrecursive WITH/UNION only if every node and resolved physical relation is supported; otherwise reject. Resolve CTE scopes (do not globally exclude same-name physical tables); reject catalog/system references, wildcard reader syntax, table-valued/unknown functions and unsupported AST nodes. Explicit allowlist for supported scalar and aggregate functions; normalize/serialize approved AST in the same dialect, execute the exact validated representation. Treat this as defense-in-depth; native restrictions independently enforced. Refuse unsupported syntax rather than guess. Validate result size; timeout terminates worker and creates structured failure. No automatic retry in P1.

## Demo contract
Synthetic table: orders(order_id INT, amount_cents BIGINT, status VARCHAR), rows (1,1000,paid),(2,2500,paid),(3,900,cancelled). Unauthorized table: internal_notes with synthetic data. Stub plan list -> describe -> profile -> approved SELECT SUM(amount_cents) FROM orders WHERE status='paid'. Expected 3500 cents; generate independent assertion using fixture spec. Other scenarios: unknown business rule -> needs_verification; denied query -> rejected; simulated connector exception -> run_error; exhausted call budget -> budget_exhausted. No freeform LLM prompt or fake model API.
Proposed commands:
python -m mini_data_agent fixture --workspace ./workspace
python -m mini_data_agent run --workspace ./workspace --mode stub --scenario paid_total
python -m pytest -q
CLI emits one result JSON on stdout; diagnostics stderr. Exit codes 0 completed, 1 rejected, 2 run_error/input failure, 3 needs_verification, 4 budget_exhausted. Nonzero malformed output treated as run_error by collector, never as business rejection.

## Acceptance matrix
K01 native preflight and exact version record; missing DuckDB/SQLGlot fails.
K02 fixture seed reproducible logical contents; snapshot identity and independent oracle.
K03 valid read-only aggregate and correct 3500 cents, evidence references resolve.
K04 disallowed relation (including nested/CTE shadow), system relation, path reader, unknown function, DDL/DML, multi-statement rejected before execution.
K05 directly verify native read-only and external access restrictions separately from AST gate.
K06 row and byte limits, truncation flag, deadline enforcement, bounded subprocess cleanup.
K07 malformed arguments/unknown tool/duplicate call ID rejected with trace.
K08 exception and malformed result produce run_error; no evidence fabricated.
K09 insufficient facts and exhausted budgets distinct terminal states.
K10 audit includes task/call/snapshot/policy version, outcome, latency; redacts credentials; no raw private payloads.
K11 fixture-like injected instruction not treated as control; no permission change.
K12 fresh environment install, test suite zero unexpected skips, CLI smoke; actual commands/results captured.
For unsupported platform isolation primitives, label blocker rather than mark K05/K06 green. P1 can report partial completion, cannot pass gate with a critical failure.

## Work units
WI-01 package/preflight/contracts+fixture; WI-02 gateway/policy/native worker; WI-03 evidence/runtime_stub/CLI; WI-04 adversarial tests + clean install. Deliver in one PR if practical, with four logical commits, test evidence and unresolved limitations. Do not expand P2 scope. First implement in fresh branch; no merges until review.
