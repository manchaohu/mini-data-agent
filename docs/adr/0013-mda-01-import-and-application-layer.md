# ADR-0013: MDA-01 import control plane and application layer

Status: accepted for the engineering candidate (implementer decision under the MDA-01 stage SDD; final ruling by ChatGPT and the owner). Date: 2026-12-06.

## Context

The kernel (P1 gateway, P3 semantics, P3-H workflow/hybrid, P5-B MCP) is accepted and must not be rewritten. Users need to bring their own local files and get checked numbers. Earlier work exists in PR #6 (two apps over hard-coded data), PR #9 (MCP quickstart, release audit) and PR #10 (owner-private defaults).

## Decisions

1. **Import is an operator control plane, not a tool.** `mini_data_agent.importer` is reachable only from the `mda import` command and the Python API. No gateway, MCP, orchestrator or hybrid module imports it (enforced by a test). Paths, asset names, scope, visibility, column exclusion, type overrides and resource limits come from an operator config or flags.
2. **Copy, then load the copy in an isolated worker.** The source is opened without following symlinks, copied with a size cap and hashed; DuckDB reads only the copy, in a child process with external access disabled and locked, one allowed path, resource limits and a scrubbed environment. Source text never enters SQL text (positional columns, generated identifiers). DuckDB sources: only named base tables, `.wal` refused.
3. **Seal in the existing kernel format.** `fixture.duckdb`, `manifest.json` (extra `import` provenance block), `policy.json`; verified with the kernel loaders and the P5-S permission check; installed by atomic rename of a private staging directory. Existing directories are never overwritten or chmod-ed.
4. **The application layer calls the same tool service as MCP, in-process.** `AppSession` = `bind_startup` + `ToolService`. This gives the permission gate, snapshot binding, evidence identity checks, budgets and status mapping for free, and keeps CLI and UI values identical. No new gateway permission.
5. **Semantics stay operator-authored.** `mda semantic install` validates with the kernel validator and seals; candidates (hybrid output, `proposal_id`, non-`confirmed`) cannot be installed. Hybrid output is always labelled needs-verification.
6. **Real model use is opt-in at three levels:** credentials in the environment, an explicit `--accept-egress`, and an attempt ledger with per-model and total caps. Missing credentials or opt-in produce BLOCKED/REFUSED and never a scripted substitute.
7. **Optional UI.** Streamlit is an extra (`ui`), pages live in the package, bind 127.0.0.1, take the workspace from the command line and render data as text.
8. **Version stays 0.3.0; license stays inactive.** Candidates are staged under `docs/release/candidates/`.

## Consequences

* Reuse over rewrite: About 3,400 lines of new package code and 1,400 lines of tests, zero changes to Gateway/policy/semantic/verifier logic. Changed existing source files are the P5-S port only.
* Kernel measure limits (integer measures, one-to-many, snapshot scope) are inherited and documented, not worked around.
* The legacy `python -m mini_data_agent run` CLI still does not gate an existing insecure workspace (P5-S open decision). The application and MCP entry points do.
* Rejected alternatives: letting a model propose import paths or SQL (violates the trust boundary); ATTACH-ing the user's DuckDB in the serving process (violates read-only isolation); a new routing layer for tasks (out of scope, mode stays explicit).
