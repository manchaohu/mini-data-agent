# ADR-0014: MDA-02 open-source-first professional apps

Status: accepted for the MDA-02 candidate (PR #13), pending independent review. Date 2026-12-07.

## Decision

1. Reuse real libraries and call their APIs: Great Expectations Core for rule validation, SciPy and ruptures for statistics and change points, SQLGlot for SQL analysis and rewrite rules, DuckDB for plans, and the MetricFlow semantic-interfaces parser and validator for configuration import. Everything new is an optional extra `professional` with a pinned closure; the core pins (`duckdb`, `sqlglot`) are unchanged.
2. No new runtime, no second gateway. The apps use one query path over the existing tasks, gateway, worker, evidence and budgets. The only kernel change is `plan_query`, a fixed, parameterless operation gated by a trusted task kind.
3. Third-party libraries see only authorized, bounded, in-memory data that the gateway returned. Great Expectations runs ephemeral, without analytics, and its result lists are not stored. A third-party result is never certified; a disagreement between executors is `needs_verification`.
4. Drafts are never definitions. Approval is an explicit operator command that binds the draft hash, version, scope and snapshot.

## Selection record

| Capability | Chosen | Version, license | Not chosen and why |
|---|---|---|---|
| Quality rules | Great Expectations Core | 1.25.0, Apache-2.0 (upstream https://github.com/fivetran/great_expectations) | Pandera 0.36.0 (MIT) installed and importable in a scratch environment, not integrated: one library is enough, and GX's ephemeral in-memory pandas path met the boundary |
| Statistics | SciPy | 1.17.1, BSD-3-Clause | |
| Change points | ruptures | 1.1.10, BSD-2-Clause | whylogs: no gap that needed it |
| SQL | SQLGlot, DuckDB | 30.35.0 MIT, 2.0.1 MIT (existing core pins) | no second optimizer |
| Semantics | metricflow (semantic-interfaces parser and validator) | 0.214.0, Apache-2.0 (https://github.com/dbt-labs/metricflow) | MetricFlow's query engine: needs a SQL client and adapter and emits SQL outside the kernel gate; **not integrated** |

## Consequences

* The kernel SQL gate rejects `AND`/`OR` (they are in the node allowlist but fail the function check in the pinned SQLGlot, limitation G1). The gate was not changed; the apps generate SQL without them and the SQL Advisor gives static findings only for such statements. Fixing it is a one-line exemption and a security-boundary decision for the architect.
* Equality of a SQL rewrite is shown on one snapshot only.
* Real model use is bounded by the existing attempt ledger; no credentials were available in the development environment, so the real-model path is BLOCKED there and was exercised against a local simulated provider only.

## Addendum (MDA-02-R, after the independent review)

* The review's five MAJOR findings were fixed without changing the architecture or the kernel gate (G1 stays). Shared mechanisms added: `app/deadline.py` (one absolute monotonic deadline per application operation, `run_supervised` for non-preemptible library calls), the reserve/settle `AttemptLedger` (file lock, strict validation, fail closed), and a raw-YAML field allowlist in `pro/mf_import.py`.
* Kernel-adjacent change: `agent_loop._clamp_query_timeout` also covers `plan_query` (same clamp as `execute_query`). Nothing else in the kernel changed.
* Superseded by MDA-02-RF3: a daemon thread that is merely abandoned keeps process-global state and accumulates, so the supervised-thread design was replaced. Great Expectations, SciPy, ruptures and the MetricFlow parser now run in a local child process (`app/isolated.py`) that is killed and reaped at the deadline, with a worker cap, resource limits, no credentials and private temporary files; late results are rejected and ledger admission is bounded by the deadline.
* MDA-02-RF: a main-query LIMIT/OFFSET follows the same stable-selection rule as any nested layer (RF1); a derived MetricFlow metric over a filtered parent is rejected instead of being installed with a disclosed loss, and the operator may define the kernel's parent-grain subtraction natively under its own name (RF2).
