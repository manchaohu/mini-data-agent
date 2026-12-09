# ADR-0003: P1 contract reconciliation
Status: Proposed, 2026-11-29. Records implementation choices found while building the P1 kernel from baseline `89ef692`. Not a production security claim. Does not open P2 scope.

## Context
P1_EXECUTION_KERNEL.md is the implementation candidate. CORE_PROTOCOLS.md is the broader contract. A few fields and platform controls do not line up exactly. The kernel still fails closed.

## Decision
1. Task accepts optional `constraints` and ToolCall accepts optional `idempotency_key`, because CORE_PROTOCOLS requires them and the P1 subset does not list them. Any other unknown field is rejected. `constraints` cannot change the scope or the policy. `idempotency_key` is stored and is not a replay key. Duplicate detection uses `call_id`. P1 still has no recovery guarantee.
2. `internal_notes` is specified as an unauthorized table without columns. The fixture uses `note_id INTEGER` and `body VARCHAR`, with two synthetic rows. The instruction-like text and the credential-shaped token live only in that table. The manifest records note ids, not note bodies.
3. Task results include `schema_version` and `run_mode`. The CORE example already shows `schema_version`. `run_mode` is required by the P1 subset and is always `stub` in this phase.
4. Call-budget and step-budget exhaustion end as `budget_exhausted` (exit 4) and keep earlier evidence. A query deadline ends as tool error `query_timeout` and task status `run_error` (exit 2). The demo contract assigns exit 4 to the exhausted call-budget scenario and describes timeout as worker termination with a structured failure.
5. On DuckDB 2.0.1, `disabled_filesystems` cannot be set through `duckdb.connect` (`Cannot change/set disabled_filesystems before the database is started`). It is not claimed. `enable_external_access=false` is the native external-access control and is tested without the SQL allowlist.
6. The same DuckDB build still executes `information_schema`, `pg_catalog`, `duckdb_tables()`, and `range()` on a locked read-only connection. Those statements are rejected by the SQL allowlist before execution. K05 claims only the native read-only and external-access controls.
7. `RLIMIT_AS` of 1 GiB makes DuckDB 2.0.1 raise `OutOfMemoryException` on a three-row query. The worker uses an 8 GiB virtual-address cap plus DuckDB `memory_limit=256MB` and `max_execution_time`. This is a resource bound, not a sandbox.
8. `profile_asset` uses `COUNT`, `COUNT DISTINCT`, `MIN`, and `MAX` only. `MIN`/`MAX` return one bound each. They are not a sample list. A truncated profile does not publish `aggregate_row_count`.

## Alternatives
Reject CORE fields that P1 omits (callers that follow CORE_PROTOCOLS would fail validation). Treat query timeout as `budget_exhausted` (it would share exit 4 with the call-budget scenario and hide the worker failure mode). Claim `disabled_filesystems` or a 1 GiB address cap that this DuckDB build does not actually sustain.

## Consequences
Reviewers can re-run K05 against the connection factory and see native denials without going through SQLGlot. System-catalog denial is an allowlist result, not a native result. The stub remains a mechanism demonstration.

## Review hardening (same ADR, not a new scope)

The pre-merge review asked for four corrections. They stay inside P1:

1. The byte budget is the canonical UTF-8 size of the final tool payload after redaction, including the payload's own count and truncation fields. Audit records and the worker transport envelope are outside it. Tools shrink first. `EvidenceStore.write` measures the redacted payload again and refuses to create a file when it is still over the budget. If the minimum shape does not fit, the call is `output_limit`. The parent stops reading worker stdout past `max_output_bytes + 16384`.
2. `memory_limit` and `max_temp_directory_size` are parsed to bytes and compared with the configured 256MB and 64MB, allowing DuckDB's MB-to-MiB rounding. `worker_threads` must read back as 1. A looser value such as 999MB fails preflight. P1 requires Linux `killpg`, `flock`, and POSIX rlimits; other platforms fail preflight instead of reporting those controls as present.
3. `fixture` and `run` take a cooperative exclusive lock. Each worker query hashes the database before and after execution and fails closed with `snapshot_changed` if the bytes differ. That is a trusted-operator boundary, not a defense against a hostile OS administrator. The manifest oracle stays inside the runtime and is not returned by tools.
4. Every dispatch attempt, including malformed, unknown, and duplicate calls, consumes one call and one step. Expected storage and canonicalization failures are caught, audited when the audit file can be written, and returned as `run_error` with the original task id. The persisted trace stores argument and statement hashes, not raw SQL. Redaction is not advertised as general DLP. K11 shows that stub-visible instruction text does not change the allowlist. It does not show that a model resists indirect injection; that test is P2.
