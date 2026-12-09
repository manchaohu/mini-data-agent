# Professional data apps (MDA-02)

Four local applications for data engineers on top of the governed kernel. They share one workspace, one query path and one report format.

| App | Question it answers | Real third-party calls | Command group |
|---|---|---|---|
| Data Quality Agent | Do my confirmed rules hold on the whole table? | Great Expectations Core 1.25.0, DuckDB | `mda quality` |
| Data Diagnosis Agent | Why did this measure move between two windows? | SciPy 1.17.1, ruptures 1.1.10, DuckDB | `mda diagnose` |
| SQL Advisor | Is there a safer or faster form of this SELECT, and is it equal on my data? | SQLGlot 30.35.0 (parser and optimizer rules), DuckDB (plans) | `mda sql` |
| Semantic Assistant | Which metrics can I define, and can I reuse a MetricFlow-style config? | MetricFlow 0.214.0 semantic-interfaces parser and validator | `mda semantic propose / import-metricflow / approve` |

Status: research-preview candidate. Not production certified. Public release is blocked.

## Install

```bash
python3 -m venv .venv                                   # Python 3.11+, Linux/POSIX
.venv/bin/pip install ".[dev,mcp,ui,professional]"      # the core install, `pip install .`, needs none of the professional libraries
.venv/bin/pip check
.venv/bin/mda pro doctor                                # real installed versions and licenses; exit 5 if a component is missing
```

Pinned closure and licenses: [`requirements-professional.lock`](../../requirements-professional.lock). Without the extra, the core, MDA-01 apps and MCP work as before. `quality` falls back to the deterministic DuckDB rules and says `BLOCKED` for the third-party adapter; `diagnose` and `semantic import-metricflow` report `BLOCKED` and run nothing.

## End to end in one command

```bash
.venv/bin/mda pro journey --domain retail_sales --workdir ./journey-retail      # about 50 s
.venv/bin/mda pro journey --domain logistics    --workdir ./journey-logistics   # second, independent schema
```

It builds a synthetic domain twice (a raw load with planted faults, and the corrected load), then runs: import, audit with confirmed rules, diagnosis of a planted business change, SQL advice, MetricFlow-style definition with operator approval, Trusted BI. The MetricFlow import brings in the two simple metrics; its derived metric has a filtered parent, so the importer rejects it (see the Semantic Assistant section) and the journey then defines a separately named native metric as the trusted operator (`revenue_after_refunds_parent_grain` / `fees_after_incidents_parent_grain`). Raw load: two of the three metrics are withheld; corrected load: all three are certified.

## The apps one by one

All commands take `--workspace WS` (a sealed workspace from `mda import`) and `--json`.

### Data Quality Agent

```bash
mda demo prepare --domain retail_sales --variant journey --out files && mda import --workspace ws --config files/import.json
mda quality draft   --workspace ws --description "order_id must be unique; customer_id is required"   # proposals only
mda quality confirm --workspace ws --file files/quality_rules.json          # the operator's act (or --draft ID --accept ...)
mda quality run     --workspace ws --rules retail_sales_quality-v1 [--executor auto|duckdb|gx] [--fail-on-findings]
mda pro verify      --workspace ws --report data_quality_agent-RUNID        # re-reads every evidence record and re-hashes it
```

Rule types and executors:

| Rule | Counted as failure | Denominator | Great Expectations | Governed SQL |
|---|---|---|---|---|
| `not_null` | NULL | all rows | yes | yes |
| `unique` (1 to 3 columns) | rows inside duplicate groups | rows with all key columns non-null | yes | yes (also counts groups) |
| `value_set` (text or integer) | non-null value outside the set | non-null rows | yes | yes |
| `range` (number or date, min and/or max) | non-null value outside | non-null rows | yes | yes |
| `not_blank` (text) | empty after trim | non-null rows | yes | yes |
| `cross_field` (`> >= < <= = !=`) | comparison false, both non-null | rows with both non-null | yes, except `!=` | yes |
| `referential` (child column to parent column) | non-null child key without a parent | non-null child rows | no (cross-table) | yes |
| `row_count` | count outside min/max | table | yes | yes |

* The governed aggregate (exact over the whole table) always runs. For rules Great Expectations supports, the authorized columns are read through the gateway in bounded, fully ordered pages and validated in memory; the verdict comes from Great Expectations only when every row was read and both executors agree. A disagreement is `needs_verification`.
* No sampling anywhere. A table above the in-memory budget (`--gx-max-rows`, default 12,000) or a truncated page makes the third-party run `skipped_over_budget` or `incomplete`; the exact DuckDB aggregate still covers the whole table and the report says which executor decided.
* An empty table, an all-NULL column, an executor disagreement, a missing statement or a worker failure is never `passed`.
* `rule_failed` is a finding (run status `completed`, verdict `rule_failed`, exit 0, or 7 with `--fail-on-findings`). `run_error` is an execution problem (exit 1).
* Samples: at most 5 failing rows per rule, rule columns plus the asset's first column, secret-looking text redacted.

### Data Diagnosis Agent

```bash
mda diagnose run --workspace ws --analysis files/analysis.json --reference 2026-03-01:2026-03-14 --target 2026-03-15:2026-03-28
mda diagnose run --workspace ws --metric completed_revenue --time-column order_date --dimension region --reference ... --target ...   # from an installed metric
```

An analysis definition (`mda.analysis.1`) names a table, a time column, a measure (`sum` of a numeric column or a row `count`), at most one equality filter, a key column (for duplicate checks), a volume column and up to four dimensions. Windows must have the same length and must not overlap.

What it reports: facts (windowed totals, change, change %, rows, missing days); Welch t, Mann-Whitney, Cohen's d and a seeded bootstrap interval on the daily values (SciPy); robust-z anomalies; change points at three penalties with a stability check (ruptures PELT); an exact price-volume-mix identity (volume effect + price effect + new/lost = change, residual 0, rational arithmetic); and hypotheses with supporting and counter-evidence: duplicated rows, missing values, negative values, missing days, volume, price, mix and concentration in one segment. Fewer than 7 days per window gives the facts and no inference (`needs_verification`). A zero reference total has no percentage. Associations are never presented as proven causes.

### SQL Advisor

```bash
mda sql advise --workspace ws --sql "SELECT ... UNION SELECT ..." [--candidate-file better.sql] [--no-measure] [--repeats 3]
```

1. The kernel SQL gate decides first. Writes, a second statement, external reads, hidden or unknown assets and unknown functions are rejected without any execution. A harmless SELECT that only uses syntax the gate does not support (`AND`/`OR`, limitation G1) gets static findings only.
2. SQLGlot lint (select star, NOT IN with a subquery, UNION vs UNION ALL, function on a filter column, LIMIT without ORDER BY, join without condition, redundant DISTINCT, HAVING without aggregate, ORDER BY in a subquery) and candidate rewrites (IN to EXISTS, NOT IN to NOT EXISTS, UNION to UNION ALL, drop redundant DISTINCT, HAVING to WHERE, drop subquery ORDER BY, SQLGlot optimizer rules). Operator or model candidates are added and gated like the original.
3. Each candidate is compared with the original on the bound snapshot, through the gateway (MDA-02-R01):
   * both `DESCRIBE` results must be complete and unambiguous: not truncated by the byte ceiling, at most 64 columns, plain column names that are unique even ignoring letter case. Otherwise the report says `cannot_compare` and nothing is called equal (a 480-column result at the default 16 KiB budget is refused, not compared on a partial column list);
   * the full result multiset (duplicates and NULLs included) plus an independent `SELECT COUNT(*)` row count of each side, which must agree with the comparison totals (a disagreement is `run_error`, not trusted). Internal marker aliases are chosen so they cannot collide with a result column;
   * integers, DECIMAL, strings, dates and every other type are compared **exactly**. Only DOUBLE, FLOAT and REAL columns use `ROUND(x, 6)`; the report says `mode` (`exact` or `tolerance`), lists `approximate_columns`, and for a tolerance comparison runs an exact check and reports `agreement: exact` or `agreement: tolerance`;
   * row order when the original has a top-level ORDER BY (float columns rounded the same way).
   Different, incomplete (over a ceiling or the deadline), ambiguous or unrepeatable never counts as equal, and the recommendation never names such a candidate. `candidate_verdicts` lists every candidate's verdict next to the overall verdict (the optimizer's own normalization of your statement is often equal; that does not say anything about a candidate you supplied).
   * Stability (MDA-02-R02, R06): every layer is checked, for the original and for each candidate: main query, subqueries, CTEs, set operation branches. A layer with `LIMIT`/`OFFSET`, **the main query included**, needs an ORDER BY that provably covers every selected column (or every GROUP BY key), or must be a single-row aggregate or `LIMIT 0`. Otherwise, and for random, time dependent (`now`, `current_date`, ...), sampling and unordered order-dependent expressions (`row_number() OVER ()`, `string_agg` without ORDER BY, ...), the statement is `not_repeatable`: it is not compared and not recommended. There is no top-level exception (MDA-02-RF1): `ORDER BY status LIMIT 1` over tied rows can select a different row on each execution, even on this same snapshot, so the original is `not_repeatable` / `keep_original` and a candidate with such a cut is `rejected`; nothing is compared or recommended. An ORDER BY without any cut (no LIMIT/OFFSET) stays comparable: the rows are the same and only their order among tied rows is undefined, so a different sequence among tied rows is `incomplete`, never `different`.
4. Equal candidates get `EXPLAIN` plans and alternating `EXPLAIN ANALYZE` timings (one warm-up, then 3 runs each, raw values reported). "Faster" is claimed only if every candidate run beats every original run.

Equality is for this snapshot only. It is not a proof of equivalence on other data.

### Semantic Assistant

```bash
mda semantic propose --workspace ws --description "total completed revenue of orders"         # draft from observed structure
mda semantic import-metricflow --workspace ws --config files/metricflow.yml --semantic-id retail_mf   # draft from a MetricFlow-style YAML
mda semantic drafts  --workspace ws
mda semantic approve --workspace ws --draft ID --draft-hash HASH --version 1 [--replace-hash INSTALLED_HASH] [--compute]
mda bi compute --workspace ws --metric completed_revenue                                          # Trusted BI, as before
```

Per-level field check (MDA-02-R03): before mapping, the raw YAML is checked against an allowlist of the fields the mapping implements at each level (semantic model, `node_relation`, `defaults`, entity, measure, dimension, metric, `type_params`, input metric of a derived metric). A field outside the list is not ignored: the element is listed under `rejected` with the reason, and every metric that depends on it is rejected too, so it cannot be approved or certified. This covers a `filter` on a derived metric or on an input metric of a derived metric, `offset_window`, `offset_to_grain`, an input `alias`, `fill_nulls_with`, `join_to_timespine`, an entity `role`, `primary_entity` and `config`. A filter dimension must belong to the measure's own model (`Dimension('<its primary entity>__dim')`). To net out only damaged refunds, filter the refund metric itself (`filter` on the simple metric): that maps exactly. A derived metric `a - b` whose parent `a` has a filter is **rejected** (MDA-02-RF2). The kernel's `difference` subtracts only child rows linked to parents that pass the parent filter (parent grain); MetricFlow subtracts the child metric's independent total. They are different definitions that agree only on data where no child row belongs to a filtered-out parent, so a match on one snapshot is not a permit, and the metric is never installed or certified under the MetricFlow name. A derived metric over an unfiltered parent maps (the kernel rejects orphan and null keys, so the two definitions coincide). If you want the parent-grain number, define it natively under its own name: `mda semantic install --workspace WS --document native.json --replace`, with a metric id that is not the source name (`semantic_assistant.with_native_difference` builds the document and refuses the source name); say in its definition that it is not the MetricFlow expression. `mda pro journey` does exactly that and reports the source rejection and the native certification separately. A workspace approved with an older import still holds the old metric under the source name: re-validate it by hand; the importer never rewrites an installed document.

Supported MetricFlow subset (parser and validator of `metricflow` 0.214.0; its query engine is not used): semantic models with `node_relation` (schema_name, alias); a primary entity with a plain column; foreign entities; `sum` measures over an integer column; categorical dimensions used in one equality filter `{{ Dimension('model__dim') }} = 'literal'`; `simple` metrics; `derived` metrics `a - b` over a parent and a child metric. Everything else (other aggregations, ratio, cumulative, conversion, saved queries, `join_to_timespine`, any other template or macro, YAML anchors, tags, duplicate keys, non-finite numbers) is refused or listed under `rejected`; mapping losses (time dimensions, `agg_time_dimension`, text sanitizing, unit defaults) are listed. A draft is bound to its content hash, scope and snapshot; `approve` requires the hash and version you reviewed, refuses a changed snapshot or scope, and replaces an installed document only if you name its hash. The kernel validator is the only judge; Trusted BI then certifies a value or withholds it.

## Where things are stored

`WS/pro/` (directory 0700, files 0600, strict JSON with a content hash): `rules/`, `drafts/`, `approvals/`, `reports/`. Gateway evidence stays in `WS/evidence` and `WS/traces` as before. A report names its executor versions, scope, snapshot, rule or analysis version, parameters hash, actual coverage and every evidence id.

## Time budget (MDA-02-R05)

One application operation (one `quality run`, `quality draft`, `diagnose`, `sql advise`, `semantic propose` or `import-metricflow`, with its model proposal round) owns **one monotonic absolute deadline**: the session's run deadline, 90 s at most (it is never raised). Every governed batch, query, plan measurement, statistics stage, third-party validation and model call draws from the same clock; a new batch does not restart it, and each kernel task gets only the time that is left. After the deadline no new work starts, the report is `budget_exhausted` (exit 4) with `partial` coverage and is never certified or complete (quality: `rule_failed` if a rule already failed, else `incomplete`; diagnosis: `not_completed`, no hypotheses or statistics; advisor: `partial_deadline`, `keep_original`).

Great Expectations, SciPy, ruptures and the MetricFlow parser cannot be interrupted from inside a process, so since MDA-02-RF3 they run in a **local child process** (`app/isolated.py`, `pro/isolated_child.py`): one child per operation, started on first use, fixed list of operations, one JSON line in and out with size limits, no credentials, database or workspace path, a private temporary directory as `HOME`/`TMPDIR`/cwd, resource limits (CPU, memory, file size, open files, no core files) and its own stdout/stderr pipes. The parent waits only for the time left on the deadline; at the deadline, on a malformed or oversized reply, or on any failure it kills the child's whole process group, reaps it, closes the pipes and removes the directory. A reply that arrives after the deadline is rejected, never published. At most 2 children may exist at once (more fails closed). The ledger lock wait of a model call is bounded by the deadline too, and the deadline is checked again before the transport call; a reply that arrives late is discarded while the attempt stays counted. `mda pro journey` is an orchestration of independent operations: each step records its own deadline and the journey is not one shared budget.

## Model use

Default: zero model calls. `--proposals scripted` is an offline stand-in labelled simulated. `--proposals real --model M --accept-egress` makes one call to the operator-configured OpenAI-compatible endpoint (`MDA_MODEL_API_KEY`, `MDA_MODEL_BASE_URL`); it needs the opt-in and credentials (else `REFUSED` exit 6 or `BLOCKED` exit 5), counts every attempt in the ledger (20 per model, 40 in total, at most 2 models per stage; the cap is reserved under a file lock **before** the call and an interrupted or failed attempt stays counted), never retries, refuses a call that would start with less than about one second of the operation deadline left, and its reply is only a proposal that goes through the same validation as operator input. What leaves the machine under the opt-in: quality draft, the authorized asset and column names and types plus your description; diagnose, the measure label, dimension names, the two windows and the hypothesis catalog; sql advise, the statement text and authorized asset and column names; semantic propose, authorized asset and column names and types plus your description. No row values.

## Exit codes

0 completed, 1 run_error, 2 rejected or refused input, 3 needs_verification, 4 budget_exhausted, 5 BLOCKED, 6 REFUSED, 7 findings with `--fail-on-findings`.

## UI

`mda ui pro --workspace WS` serves the four pages with one navigation on `127.0.0.1` (needs the `[ui]` extra). Single pages: `mda ui quality|diagnosis|sql|semantic --workspace WS`. The pages call the same functions as the CLI; approval of a draft is a CLI step only.
