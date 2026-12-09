# Changelog

## 0.4.0a1 — first public research preview (release candidate)

Positioning and release decisions: ADR-0015. Evaluation verdicts are unchanged (docs/EVALUATION.md).

### Changed
* The project is a teaching and demonstration reference framework. README rewritten around a mechanism-by-mechanism reading map; the stage history moved to an internal record.
* License: Apache-2.0 (`LICENSE`, `NOTICE`, PEP 639 `license`/`license-files` metadata; build requirement `setuptools>=77`).
* Version `0.4.0a1` (`pyproject.toml`, `mini_data_agent.__version__`; the MCP server reports the package version).

### Fixed
* Data Quality: Great Expectations results are paired with rules by a tag in the expectation meta, not by position. Same-column rules that were not adjacent used to get swapped counts and end as `needs_verification` (found by MDA-03). An unpaired or duplicated result fails closed for the asset.
* Semantic Assistant: a model hint for a measure that the deterministic pass already drafted keeps that measure's metric in the draft (`outcome: kept_existing`) instead of being skipped while the ranking dropped the metric (MDA-03 case M04). The draft still needs operator approval.
* Tests: `tests/mda02/test_v040_fixes.py` (both cases fail on the previous code).

### Added
* An internal export script builds the sanitized public tree from an allowlist and rewrites links to internal records into plain text.
* `docs/EVALUATION.md` (public verdict summary), `docs/STATUS.md` (internal current state), `docs/HISTORY.md` (internal stage history).


## MDA-02-RF final targeted fixes (same branch and draft PR #13, after the targeted re-review)

Fixes the three findings the re-review kept open; see `docs/implementation/MDA_02_RF_DELIVERY.md`.

* RF1 (R02): a LIMIT/OFFSET in the main query follows the same stable-selection rule as any nested layer. A tied cut (`ORDER BY status LIMIT 1`) is `not_repeatable`/`keep_original` for the original and `rejected` for a candidate; no equivalence, no recommendation. Total orders, single-row aggregates, `LIMIT 0` and ordinary rewrites still compare.
* RF2 (R03): a MetricFlow derived metric over a filtered parent is rejected at import (the kernel subtracts per parent grain, MetricFlow subtracts the independent child total). It is never installed or certified under the source name. The journey defines a separately named native metric (`<source>_parent_grain`) through the existing native install entry. New helper `semantic_assistant.with_native_difference`.
* RF3 (R05): Great Expectations, SciPy, ruptures and the MetricFlow parser run in a local child process that is killed and reaped at the deadline (new `app/isolated.py`, `pro/isolated_child.py`; `Deadline.run_supervised` removed). Worker cap, resource limits, no credentials, private temp directory, own stdout/stderr, late results rejected. The ledger lock wait is bounded by the deadline and the deadline is rechecked before the transport call; a late model reply is discarded, the attempt stays counted.

## MDA-02-R consolidated revision (same branch and draft PR #13, after the independent review)

Fixes R01-R06 of the review in one batch; see `docs/implementation/MDA_02_R_DELIVERY.md`.

* R01 SQL Advisor equivalence: both DESCRIBE results must be complete, unique case-insensitively and at most 64 columns; collision-free internal markers; exact comparison for integers, DECIMAL and all non-float types, tolerance only for DOUBLE/FLOAT/REAL and reported (`mode`, `agreement`); independent `COUNT(*)` per side cross-checked with the multiset comparison.
* R02/R06 unstable SQL: every layer (subquery, CTE, set-operation branch) of the original and each candidate is checked; unordered or not provably total LIMIT/OFFSET and nondeterministic expressions are `not_repeatable` (not compared, not recommended); the tie wording now covers different executions on the same snapshot.
* R03 MetricFlow import: per-level field allowlists on the raw YAML; derived-metric filter, input-metric filter, `offset_window`, `offset_to_grain`, input `alias` and other unmapped fields reject the element and its dependents; filter dimensions must belong to the measure's own model; the parent-grain subtraction of derived metrics is disclosed as a loss.
* R04 attempt ledger: reserve-before-call under a file lock, strict validation, fail closed, settle after the call; same ledger for the pro path and the app runner; at most 2 models per stage. The ledger gets two new line kinds (`reserve`, `settle`); old lines stay valid.
* R05 one absolute monotonic deadline per application operation (`Deadline`), shared by governed batches, plan measurements, statistics, third-party validation and model calls; `plan_query` is now also clamped by the kernel loop's query-timeout clamp (`agent_loop.py`, same rule as `execute_query`); `budget_exhausted` results are partial and exit 4.
* Tests: `tests/mda02/test_r_*.py` (95 new tests), reviewer counterexamples with normal controls.

## MDA-02 candidate (branch `impl/mda-02-professional-agents`, draft PR #13)

### Added
* Four local professional applications on the governed kernel, shared workspace and CLI: Data Quality Agent (`mda quality`), Data Diagnosis Agent (`mda diagnose`), SQL Advisor (`mda sql`), Semantic Assistant (`mda semantic propose|import-metricflow|drafts|approve`), plus `mda pro doctor|verify|reports|journey`, `mda ui pro|quality|diagnosis|sql|semantic` and `mda demo prepare --domain retail_sales|logistics --variant ...`.
* Real third-party integration through the optional extra `professional` (pinned in `requirements-professional.lock`): Great Expectations Core 1.25.0, SciPy 1.17.1, ruptures 1.1.10, MetricFlow 0.214.0 (semantic-interfaces parser and validator only), with existing SQLGlot 30.35.0 and DuckDB 2.0.1.
* Two synthetic domains with planted faults and exact truth (`retail_sales`, `logistics`); an end-to-end journey over both.
* `tests/mda02` (see the delivery report for counts). ADR-0014, architecture and user guide.

### Changed (kernel)
* `worker.py`: the worker accepts a fixed `sql_mode` (`describe`, `explain`, `analyze`, chosen from a table, never from query text) and reports its own `elapsed_ms`. `tools.py`: one new fixed internal operation `plan_query`, refused unless the trusted caller set the task kind `sql_advisor`; not in any model tool schema or MCP tool. The SQL gate, policy, allowlist, MCP tools, budgets and statuses are unchanged.
* `tests/test_p5_mcp_packaging.py`: the MCP-22 legacy run also ignores `tests/mda02` (post-P5 additions, like `tests/mda01`).

### Known limitation found
* G1: the kernel SQL gate rejects `AND`/`OR` (`unknown_function`). Not changed in this stage; documented and pinned by a test.

## Unreleased: MDA-01-R remediation (same branch, after the I07 review)

### Security and correctness fixes
* **M1** `python -m mini_data_agent run` now refuses an unsafe existing workspace (group/other permission bit, foreign owner, symlink, loose bound `--semantic-config`) before any model, provider, data or workspace work: exit 2, stable code, no path in the message, no chmod, no bypass flag. Valid workspaces keep their JSON and exit codes. `python -m mini_data_agent fixture` accepts only a new directory or an empty owner-private one and never overwrites an existing workspace or non-empty directory.
* **M2** CSV import pins the first logical record as the header, scans every logical record for the header's width with a streaming standard-library reader, and cross-checks DuckDB's columns and row count against it. The three silent-truncation cases of the review now fail with `source_parse_error`, with no workspace left behind.
* m1 duplicate JSON keys (nested too) are refused in import configs and semantic documents (opt-in parser flag; kernel and model-reply parsing unchanged). m3 `verify_clean_clone.sh` is fail-fast, asserts the SHA, requires every step, and never reports BLOCKED as success. m4 MCP-14 and the raw-session helper have real deadlines and clean up processes. m6/m7 documentation (`mda import` has no `--json`; empty strings are NULL). Migration notes in `docs/guides/SECURITY_AND_CONFIG.md`.

## MDA-01 candidate (branch `impl/mda-01-application-integration`)

### Added
* `mda import`: trusted-operator import of operator-selected local CSV, Parquet and read-only DuckDB files into a new owner-private sealed workspace (source copy and hash, isolated DuckDB worker, sanitized identifiers, verified snapshot, atomic rename, rollback on any failure).
* `mda` console script: `health`, `import`, `inspect`, `semantic install|show`, `explore report|describe|candidates`, `bi metrics|compute|policy`, `ui explorer|bi`, `demo prepare|run`. `python -m mini_data_agent.app` is equivalent.
* `mini_data_agent.app`: shared application API (`AppSession` over the MCP tool service), deterministic exploration, BI helpers, hybrid runner with explicit real/scripted labels, egress opt-in, BLOCKED/REFUSED states and an attempt ledger.
* Data Explorer and Trusted BI Streamlit pages (optional extra `ui`, `streamlit==1.67.0`).
* Two synthetic sample domains (`saas_billing`, `field_service`) shipped in the wheel; `requirements-ui.lock`.
* Ported from PR #10: owner-private workspace creation (`secure_fs`), MCP startup and per-call permission gate. Ported from PR #9: MCP SDK and Inspector quickstart, reference architecture, release documents and audit scripts.
* Guides: quickstart, your own data, security and configuration, known limitations; application architecture; release checklist and Apache-2.0 candidate files (not active).

### Changed
* `pyproject.toml`: description, `ui` extra, `mda` script, package data for sample domains. No dependency pin changed.
* Test harness: `operator_secure()` in the MCP test builder and `--ignore` of post-P5 test directories in the MCP-22 legacy run (from PR #10, plus `tests/mda01`); MCP-14 `invalid_json_line` waits for the response before closing stdin (race fix, assertions unchanged).

### Unchanged on purpose
Gateway, SQL allowlist, policy, semantic verifier and compiler, evidence identity, the six MCP tools and schemas, terminal statuses and exit codes of the original CLI, historical results and reports.
