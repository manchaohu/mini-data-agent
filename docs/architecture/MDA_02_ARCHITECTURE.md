# MDA-02 architecture: professional apps on the governed kernel

The kernel (gateway, SQL allowlist, read-only worker, evidence, semantic layer, Trusted BI, MCP) is reused. One fixed internal operation was added (`plan_query`). No MCP tool, no model-facing tool schema and no permission changed.

```mermaid
flowchart LR
    subgraph OP["Trusted operator"]
        RULES["confirmed rule set<br/>mda quality confirm"]
        APPROVE["mda semantic approve<br/>(hash, version, scope, snapshot)"]
        CMD["mda quality | diagnose | sql | semantic"]
    end
    subgraph PRO["mini_data_agent.pro (application layer)"]
        GQ["GovernedQuery<br/>typed statements, statement budget"]
        Q["Data Quality Agent"]
        D["Data Diagnosis Agent"]
        S["SQL Advisor"]
        M["Semantic Assistant"]
        ST["ProStore WS/pro 0700/0600<br/>rules, drafts, approvals, reports"]
        PM["model proposals<br/>none | scripted | real (opt-in, ledger)"]
    end
    subgraph LIB["Third-party libraries (in memory, authorized bounded data only)"]
        GX["Great Expectations Core"]
        SP["SciPy"]
        RU["ruptures"]
        MF["MetricFlow semantic-interfaces<br/>parser + validator"]
        SG["SQLGlot"]
    end
    subgraph KERNEL["Kernel (unchanged boundaries)"]
        GW["Gateway: authorize_sql, budgets, audit"]
        WK["read-only DuckDB worker<br/>+ fixed describe / explain / analyze"]
        EV[("evidence, traces, audit")]
        SEM["semantic validator + Trusted BI"]
    end
    CMD --> Q & D & S & M
    RULES --> ST
    Q & D & S & M --> GQ --> GW --> WK --> EV
    Q --> GX
    D --> SP & RU
    S --> SG
    M --> MF
    M --> ST
    APPROVE --> SEM
    ST --> Q
    PM -. "proposals only" .-> Q & D & S & M
    Q & D & S & M --> ST
```

## Trust boundaries

| Input | Trust | Handling |
|---|---|---|
| Rule set, analysis definition, MetricFlow YAML, SQL text | Operator authored, still untrusted syntax | Strict per-type validation against the bound scope before any statement; the YAML is checked by a strict loader (limits, duplicate keys, anchors, tags, non-finite numbers, templates) before MetricFlow sees it |
| Model reply | Untrusted | Strict JSON, per-task schema, then the same validation as operator input; never changes a number, status or permission |
| Query results, library outputs | Untrusted | Typed, bounded, redacted; third-party results are never stored raw (`partial_unexpected_count` 0, no result lists) |
| Drafts | Not definitions | A wrapper object in the private store; only `approve` calls `install_semantic` |

## One query path

`GovernedQuery` runs statements as `run_bound` tasks (at most 8 statements per task, a statement budget per run). Every statement is one `Gateway.dispatch`: `authorize_sql` on the exact text, snapshot and semantic pin checks, the read-only worker with row, byte, time and memory ceilings, evidence written with a content hash, an audit record with the statement hash. The ceilings are the kernel's hard ceilings (1000 rows, 16 KiB). A result that hit a ceiling is `truncated`; no application analyzes or reports a truncated result as complete.

`plan_query` (describe, explain, analyze) takes SQL that has just passed `authorize_sql`, is refused unless the trusted caller set the task kind `sql_advisor`, is not in any model tool schema or MCP tool, and the worker chooses the fixed statement prefix itself. `analyze` executes the query in the read-only worker under the same limits and reports the worker's own elapsed time.

## Statuses

`completed`, `needs_verification`, `rejected`, `run_error`, `budget_exhausted`, `BLOCKED`, `REFUSED`, as in MDA-01. Domain verdicts ride on top: `rule_failed` (a finding, run status `completed`), `significant_change`, `data_quality_suspected`, `static_only`, `equivalent_on_snapshot`, `different`. Only a Trusted BI value that the semantic verifier certified is `certified: true`; every report of these apps says `certified: false`.

## Module map

| Path | Role |
|---|---|
| `pro/query.py` | `GovernedQuery`, `Statement`, `Outcome` |
| `pro/rules.py`, `quality.py`, `quality_draft.py` | rule model and SQL builders, executors and verdicts, drafts and confirmation |
| `pro/analysis_def.py`, `diagnosis.py`, `diag_stats.py` | analysis definition, governed aggregates and hypotheses, SciPy and ruptures calls |
| `pro/sql_advisor.py` | gate classification, lint, rewrites, snapshot comparison, plans and timings |
| `pro/mf_import.py`, `semantic_assistant.py` | strict YAML check, MetricFlow parse and validate, mapping, drafts, approval |
| `pro/report.py`, `store.py`, `components.py`, `model.py` | reports and verification, private store, component registry, model proposals |
| `pro/domains.py`, `journey.py`, `cli.py` | two synthetic domains with planted faults, the end-to-end journey, command line |
| `app/ui/*_page.py`, `pro_app.py` | Streamlit pages and unified navigation |
| `worker.py`, `tools.py` | the only kernel edits: fixed `sql_mode` prefixes and elapsed time; `plan_query` |
