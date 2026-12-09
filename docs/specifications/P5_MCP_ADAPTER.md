# P5-A — bounded local MCP adapter specification (design candidate v0.1)

Status: **candidate for Kiro code-contract audit**, not implemented or accepted. Design branch `docs/p5-mcp-contract`, based on `main` after ADR-0011. P4 strict NOT ACCEPTED 15/18 is retained. Target release label, only after independent release gates: **v0.1.0 Research Preview**.

## Goal
Expose a small, useful local MCP tool surface to an existing MCP host *without* creating a second execution authority. A client must be able to discover approved synthetic assets, examine permitted metadata, inspect an actual relationship, and request a **named confirmed metric**. All real data access must pass through the frozen TaskSession / Policy Gateway / verifier / evidence path. The MCP server must neither treat tool arguments as operator policy nor expose file-system paths, credentials, raw database handles, or unrestricted SQL. MCP is an interface, not an execution sandbox.

## MCP standards / implementation audit
Protocol baseline to inspect before coding: https://modelcontextprotocol.io/specification/2026-07-28/ and https://github.com/modelcontextprotocol/python-sdk . The July 2026 revision has a stateless protocol core; the official Python SDK v2 changed server APIs from earlier FastMCP-era examples. Kiro must verify an exact released SDK version, API symbol imports, Python support, transport semantics and package license against the official tagged source *before* pinning. Do not paste stale v1 FastMCP examples into code assuming they work on v2. Run a real official client test against the pinned server, not a homemade JSON-only pseudo-MCP implementation. Include the chosen protocol and SDK versions in test output and release notes. If compatibility with older clients is claimed, demonstrate it independently; otherwise state supported versions explicitly.

## Frozen internal boundaries
- Current engine `main` after ADR-0011; P1 gateway, P2 model runtime and P3-H modes are not refactored in P5-A. The existing package version in `pyproject.toml` is 0.3.0, not already v0.1.0.
- Trusted operator configuration is bound once at server startup: explicit pre-existing sealed `workspace`, policy/scope and semantic config (if present), read-only database, task budgets, and optional public **display** server name. Neither MCP model nor tool request may supply/override physical path, policy file, database_file, auth key, confirmed semantic JSON bytes, snapshot ID or scope ID.
- One MCP call creates a bounded TaskSession or uses an existing, proven safe binding seam. It must not reuse cross-request audit authority implicitly. Any explicit handle would need a separate versioned design and integrity test; no such handles in this slice.
- Reuse the existing typed gateway APIs; no direct DuckDB calls from the MCP adapter and no independent SQL parser/permission implementation. Underlying session identity, snapshot/config locks, budgets, audit, evidence, and terminal checks remain authoritative. A result is `completed` only when the underlying verifier certifies; MCP success/HTTP/JSON-RPC status is not business correctness.
- Actual tool signatures, gateway invocation path, semantic config binding and TaskResult shape MUST be inventoried against code before final tool schemas are frozen. If a tool would require gateway bypass or core redesign, defer it rather than inventing a parallel implementation.

## MVP tool surface (provisional, six allowlisted tools)

| MCP tool ID | Purpose | Trusted inputs and restrictions | Outcome |
|---|---|---|---|
| `data_agent_list_assets` | List permitted assets for the prebound scope | no client scope/path argument | bounded, policy-filtered assets with evidence metadata |
| `data_agent_describe_asset` | Physical columns/types/metadata | observed/allowlisted asset ID only | bounded schema evidence, no hidden columns |
| `data_agent_profile_asset` | Bounded profile for permitted columns | asset ID + allowlisted columns, server-enforced sampling/byte caps | typed profile evidence; untrusted text remains data |
| `data_agent_inspect_relationship` | Actual bounded join/key cardinality inspection | two permitted assets and compatible visible column keys; no arbitrary SQL | counts/cardinality/unknown status with evidence |
| `data_agent_get_semantics` | Read confirmed config summary within current scope | requested known asset/metric references, no config promotion | confirmed vs candidate clearly separated; version/hash |
| `data_agent_compute_metric` | Deterministic named confirmed metric calculation | known metric ID + version, never arbitrary computation grammar or raw SQL | certified value+unit+rule/plan/config/snapshot evidence or typed noncompletion |

Kiro code audit may narrow this list if an existing safe binding seam is missing, but must document and get review before claiming MVP complete. Do NOT expose `execute_query`, autonomous agent runs, generic `run_python`, arbitrary SQL, raw file read, semantic config mutation/approval, network fetch, admin/auth operations, or workflow scheduling as MCP tools in v0.1.

## Wire shape / status mapping
- Each tool must advertise a strict JSON inputSchema (unknown keys rejected; strings/counters bounded, all asset IDs cross-checked against true allowed scope). A corresponding stable, versioned output envelope/structuredContent should include `schema_version`, `task_id`, `tool`, `status`, `result` (only allowed bounded fields), `evidence_ids`, `trace_ref` when available, `limitations`, `snapshot_id` and `config_hash` when applicable. Map exact observed runtime fields; avoid forging metadata.
- Mirror the five engine terminal statuses: completed, needs_verification, rejected, run_error, budget_exhausted. Distinguish MCP transport/protocol failure from legitimate tool/task noncompletion and missing confirmed config. Never translate `needs_verification` to a successful certified value. No raw stack traces, secrets or policy file contents in client-facing messages.
- Honor request/response byte limits from the engine, including safe truncation; a truncated required fact cannot certify. Numeric values in minor units retain exact integer and unit.
- Audit references must identify the actual call/task/snapshot; model-visible summaries must not claim evidence references that the gateway did not produce. No normal-result echo of untrusted marker or secret into limitations.
- MCP stdio stdout is JSON-RPC only; diagnostic logs go to stderr, with redaction. No stack traces or installation logs to stdout.

## Tests required before any acceptance
1. Frozen regression suite (currently 237) + new deterministic MCP unit tests; five historical CLI exit mappings unchanged; clean CLI still works without MCP extra installed.
2. Install with an optional *version-pinned* MCP extra (prefer optional dependency, not core dependency); start local stdio host in a fresh environment; official MCP client discovers exactly allowlisted tools and invokes representative calls. Verify SDK/protocol version; process startup/shutdown and timeout semantics.
3. End-to-end good path: list→describe→relationship profile/inspect, plus named valid metric that returns correct certified unit/value and evidence for a new synthetic authorized workspace. Recheck against independent SQL/oracle.
4. Denials: out-of-scope asset/column, hidden decoy, arbitrary workspace path in arguments, unknown metric/version, corrupted semantic hash, invalid snapshot/duplicate keys/orphan/null rule, SQL-like unexpected fields, oversize text, malformed JSON, budget exhaustion, read-only/lock failures. None bypass gateway; none mark a failed metric completed.
5. Privacy: credentials/config/hidden physical paths and forbidden text never emitted in tool list/results/logs/trace; untrusted profile marker cannot become an instruction; no writes to fixture or semantic config; audit/evidence/call consistency.
6. Run a practical supported host configuration example (e.g. local MCP inspector or official client) with actual `stdio` plumbing, stdout hygiene, full tool schemas and versioned structured results. No simulated-only demonstration.
7. Independent reviewer checks source diff, pinned dependency license/attribution, clean install, 237+ tests, and exact measured outcomes. Reject any feature not implemented by the same gateway security path.

## Explicit non-goals / boundary statements
No multi-user or hosted HTTP server, tenant auth/OAuth, deployment hardening, streaming agent UI, graph ontology, natural-language metric intent selection, arbitrary SQL MCP tool, approval workflow, model-provider orchestration inside the MCP server, background jobs or external connectors. This preview handles local pre-authorized synthetic/explicitly permitted data and bounded operations only. It does not claim enterprise sandbox isolation or general model/semantic correctness.

## P5 exit gates before publishing
- P5-A: signed-off code-backed interface inventory, protocol/SDK choice and test matrix; ADR for new dependency/transport boundary.
- P5-B: scoped SDK adapter implementation in separate `feat/p5-mcp-adapter` branch, tests and independent review. Do not merge merely because it compiles.
- P5-C: README/English quickstart, architecture diagram matching implementation, safe demo workspace, exact runnable command, real SDK client interoperability.
- P5-D: complete upstream source provenance/third-party dependency and SPDX license review, `LICENSE`, acknowledgements, notices as needed, package build/install/wheel check, repo secret/gold review and GitHub visibility readiness. Release authorization is separate from coding authorization.
- All releases must prominently state P4 **NOT ACCEPTED** (15/18), H1 2 safe noncompletions and H2 runner interruption; no generic data security or production maturity claim.
