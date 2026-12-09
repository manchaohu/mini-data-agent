# Known limitations

Research-preview candidate. Facts only; no item here is hidden in the delivery report.

## Product scope

* Local, single operator, single workspace per process, calls serialized. No remote access, multi-tenancy, write-back to a source, PostgreSQL, arbitrary SQL tool or background service.
* Linux/POSIX only. Tested on CPython 3.11 (Linux x86_64). Python 3.12/3.13 and macOS were not re-run for MDA-01; Windows is unsupported.
* Measures must be integer columns, aggregation is `sum`, at most one equality filter per measure, relationships are one-to-many with one key column on each side, metrics are `sum` or `difference` at `snapshot` scope. Decimal money, averages, ratios, time windows and multi-key joins are not available. These are kernel limits, not importer limits.
* A snapshot is a copy at import time. Source changes need a new import into a new workspace. There is no incremental refresh.
* Hybrid candidates cover grain, key and relationship hypotheses for up to 8 assets (kernel contract). They never become definitions on their own. A real model may produce a reply the kernel rejects; that is reported as `needs_verification` (2 of 9 real runs in the MDA-01 smoke).
* `mda explore report` suggests relationship probes only from a unique, non-null column to a same-named, same-family column in another asset (at most 12 probes). It does not find relationships between differently named columns.

## Import

* Formats: CSV (UTF-8, header row), Parquet, DuckDB (base tables of schema `main`). No Excel, JSON, remote URLs or database servers.
* Refused types: `LIST`, `STRUCT`, `MAP`, `UNION`, `BLOB`, `JSON`, `UUID`, `HUGEINT`, `INTERVAL`, `TIME`, timestamps with time zone, enums. Cast in the source, exclude the column, or set `column_types` for CSV.
* A DuckDB source with a `.wal` file is refused. Data that is only in the WAL is not imported; checkpoint the source first.
* Default ceilings (file 64 MiB, 1,000,000 rows, 100 columns, 256 MiB snapshot) are conservative; the hard ceilings are 512 MiB, 10,000,000 rows, 500 columns, 1 GiB. Memory use of the loader is capped at 1 GB by DuckDB settings and 8 GiB address space by `RLIMIT_AS`.
* CSV type detection is DuckDB's. A date or number format DuckDB cannot detect becomes `VARCHAR` or is refused; use `column_types`.
* Sanitized column names can collide in meaning (`Order ID` and `order_id`); collisions get numeric suffixes and are reported as renamed.
* Symlink checks cover every component of the path as written and the final component is opened with `O_NOFOLLOW`; an attacker who can modify the operator's source directories while an import runs could still swap an ancestor directory between the check and the open. The copy is hashed and size-checked, but that race is not closed.
* The importer trusts the operator's choice of file. It does not detect sensitive content; use `exclude_columns` and `hidden` deliberately.
* The first and the last source file bytes are checked against the declared format; a malicious file that passes those checks is still parsed by DuckDB's CSV/Parquet reader or opened by DuckDB as a database inside a resource-limited process. This is mitigation, not a sandbox. No claim is made that a crafted file cannot exploit a DuckDB bug.

## Security boundaries

* Local trust model: root, other processes of the same user, ACLs and disk-level access are out of scope. Ancestors of the workspace are not checked.
* Since MDA-01-R the core `python -m mini_data_agent run` CLI refuses a loose, foreign-owned or symlinked workspace (and a loose bound `--semantic-config`) before any model, provider or data work, exactly like the application commands and MCP. `fixture` refuses every existing non-empty directory and every existing workspace; it never overwrites. Ancestors of the workspace, root, ACLs and other processes of the same user stay out of scope. A short-lived race between the check and the later open remains possible for someone who can already write inside the trusted workspace.
* A short window between the pre-call pin check and the semantic bind needs write access to the trusted workspace (P5-C F2, inferred, not demonstrated).
* No prompt-injection immunity for a real model. Instruction-like text in data is flagged and treated as data by the program, but a model's judgment on it is not guaranteed.

## MCP

* One workspace per server process; a second process on the same workspace gets `run_error`.
* Invalid JSON lines on stdin get no `-32700` reply (pinned SDK behavior).
* Closing stdin right after the last request can lose that request's response: in a measured run the server missed it 6 times in 100 (client closed stdin immediately) and 0 times in 100 (client waited for the response first). A real host reads the response before it closes stdin. The MCP-14 test had this race and now waits.
* MCP Inspector CLI needs the `'version="1"'` quoting.

## MDA-02 professional apps

* **G1, kernel SQL gate:** `AND` and `OR` are rejected as `unknown_function` (they are in the node allowlist but fail the function check in the pinned SQLGlot). The gate was not changed. The apps build SQL without them; the SQL Advisor gives static findings only for a statement that uses them; MDA-02 tests pin the behavior. Also outside the gate: window functions, date functions, `EXCEPT`, `EXPLAIN` (the advisor uses the fixed `plan_query` instead).
* **Gateway ceilings:** 1000 rows and 16 KiB per statement, 8 statements per task, 5 s per statement. Whole-table checks therefore use aggregate statements; the Great Expectations adapter reads a table in ordered pages only up to a row budget (default 12,000 rows, read in ordered pages of a few hundred rows). Above it the exact DuckDB aggregate decides and the report says so. An ordered result above the ceiling cannot be order-compared and is `incomplete`.
* **Quality:** rules are single-table plus one parent-child reference; no regex, no schedule, no history. Great Expectations has no mapping for `referential` and `!=`; those run as governed SQL. Pages and evidence redact secret-looking text, so a value that looks like a secret makes the third-party run `incomplete` for that table. GX creates an empty temporary docs directory under the system temp directory for the run and removes it at exit; it sends no analytics (`GX_ANALYTICS_ENABLED=False`) and the apps write no GX files.
* **Diagnosis:** daily grain only; equal-length windows of at most 90 days inside a 180-day series; at least 7 days with data per window for any inference; days are treated as independent (no weekday or autocorrelation model); one equality filter; at most 4 dimensions of at most 40 members; hypotheses overlap and their explained amounts are not additive; a diagnosis is never a certified result and never proves a cause. The data-quality "explained change" figures are labelled estimates.
* **SQL Advisor:** one DuckDB SELECT in the gate-supported subset; equality is checked on the bound snapshot only (multiset with independent row counts, plus order when ORDER BY is present). Results wider than 64 columns, with truncated or ambiguous column lists, or with names that differ only by case are not compared. Only DOUBLE/FLOAT/REAL columns use `ROUND(x, 6)` (a value near a rounding boundary can read as different, and a tolerance agreement is reported as such); nested types (STRUCT, LIST) are compared exactly. The stability check is syntactic and conservative: an ORDER BY on a unique key that is not every selected column is not recognized as total, so a nested `LIMIT` over it is `not_repeatable` (list the key columns or all selected columns in the ORDER BY). A LIMIT/OFFSET anywhere, the main query included, over an ORDER BY that does not cover every selected value is `not_repeatable` and never compared (RF1); only an ORDER BY without a cut stays comparable. Timings are single-machine `EXPLAIN ANALYZE` runs and often show no demonstrable difference.
* **Deadline (R05, RF3):** non-preemptible library work (Great Expectations validation, SciPy, ruptures, the MetricFlow parser) runs in a killable child process and is killed and reaped at the deadline; a late result is rejected. The child is not a security sandbox (it runs the project's own pinned libraries on data that already passed the gateway); it bounds time, memory, files and shared state. Each Great Expectations or statistics run pays the child's start-up (importing the libraries, a few seconds). Resource limits assume Linux (`resource`, process groups); on other platforms the limits that are unavailable are skipped, the kill is not. A kernel batch already running at the deadline is stopped by the kernel's own run deadline, and its statements are then not evidence (`task_not_published`).
* **Attempt ledger (R04):** the ledger needs a local filesystem with `flock`; on a network filesystem without working locks the call is blocked (fail closed). A ledger that was damaged or edited by hand blocks real model calls until the operator repairs or removes it; it is never reset by the program. Completed attempts of the pro path stay counted in full; the existing hybrid runner gives back only the difference to a reliable, smaller kernel count.
* **Semantic Assistant:** MetricFlow's configuration parser and validator are used; its query engine is not integrated and nothing is compiled or executed with it. Only the subset in the support matrix maps; time dimensions are dropped (kernel metrics have snapshot scope); units are guessed from `_cents` and listed as a loss. A derived metric over a filtered parent is rejected, not mapped (RF2); a workspace that approved an older import keeps its installed metric until a human re-validates it. Proposals from the data are name and count heuristics.
* **Models:** no credentials existed in the development environment, so no real model call was made in MDA-02 (0 attempts). The real path is exercised only against a local simulated provider in tests, and is labelled as such.
* **Data:** both demo domains are synthetic with planted faults chosen by the developer; results show the apps find what was planted, not accuracy on unknown data.

## Evaluation status (unchanged and not combined)

P1 accepted; P2 limited integration; P3 autonomous 1/5 NOT ACCEPTED; P3-H 5/5 accepted; P4 15/18 NOT ACCEPTED (exposed, not a blind test); P5-B accepted. The MDA-01 real-model smoke is 9 runs on three synthetic scenarios with one provider and does not estimate accuracy.
