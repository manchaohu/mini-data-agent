# MDA-01 application architecture

The kernel (P1 gateway, P2 runtime, P3 semantic layer, P3-H workflow/hybrid modes, P5-B MCP adapter) is reused unchanged. MDA-01 adds a trusted-operator **import** control plane and an **application** layer that calls the kernel through the same tool service the MCP server uses. No gateway permission, SQL allowlist or MCP tool was added.

## 1. Components and trust boundaries

```mermaid
flowchart LR
    subgraph OP["Trusted operator (control plane)"]
        SRC[("Local files<br/>CSV / Parquet / DuckDB<br/>read-only")]
        CFG["import.json<br/>paths, asset names, scope,<br/>visibility, limits"]
        SEM["semantic.json<br/>operator-confirmed definitions"]
        MDA["mda CLI"]
    end
    subgraph IMP["Import (isolated worker process)"]
        COPY["controlled copy<br/>no symlink, size cap, SHA-256"]
        LOAD["DuckDB loader<br/>external access off + locked<br/>one allowed path, resource limits"]
        SEAL["seal: manifest.json, policy.json<br/>kernel loaders + permission check"]
    end
    WS[("Private workspace 0700<br/>fixture.duckdb 0600<br/>manifest.json, policy.json,<br/>semantic.json")]
    subgraph APP["Application layer (mini_data_agent.app)"]
        SES["AppSession<br/>bind_startup + ToolService"]
        EXP["Data Explorer<br/>exploration report, hybrid runner"]
        BI["Trusted BI<br/>confirmed metrics, policy view"]
        UI["Streamlit pages<br/>127.0.0.1 only"]
    end
    subgraph KERNEL["Kernel (unchanged)"]
        GW["Gateway + SQL allowlist<br/>read-only DuckDB worker"]
        VER["workflow / semantic verifier"]
        EV[("evidence, trace, audit")]
    end
    MCP["mini-data-agent-mcp<br/>six read-only tools"]
    MODEL["Operator-configured model<br/>(optional, explicit opt-in)"]

    SRC --> COPY
    CFG --> MDA --> COPY --> LOAD --> SEAL --> WS
    SEM --> MDA -- "semantic install<br/>validate + seal + 0600" --> WS
    WS --> SES --> GW --> EV
    SES --> VER
    EXP --> SES
    BI --> SES
    UI --> EXP
    UI --> BI
    MCP --> GW
    EXP -. "bounded observations,<br/>--accept-egress" .-> MODEL
```

* Solid arrows between operator inputs and the workspace are the only way data enters a workspace. A model, an MCP host or a file's content cannot reach them.
* The Streamlit pages and the CLI use the same `AppSession` and the same exploration/BI functions, so they report the same values.
* Hybrid (model-assisted) runs go through the existing public CLI in a child process whose environment contains the model credentials only for a real run.

## 2. Import pipeline

```mermaid
sequenceDiagram
    participant O as Operator
    participant P as mda import (parent)
    participant W as Import worker (child)
    participant S as Staging dir (0700)
    participant T as Target workspace
    O->>P: config + target path
    P->>P: validate config, target (new or empty 0700), no symlink/..
    P->>S: copy source, hash bytes, check size and format
    P->>W: load job (paths and names chosen by P only)
    W->>W: DuckDB: external access off, locked, one allowed path
    W->>S: CREATE TABLE from positional columns, LIMIT max_rows+1
    W-->>P: row count, sanitized schema (no data text in SQL)
    P->>W: verify snapshot (exact tables, no views)
    P->>S: write manifest.json + policy.json (0600)
    P->>P: kernel loaders + permission check
    P->>T: rename staging to target (atomic)
    Note over P,S: any failure removes the staging dir; the target is never half-built
```

## 3. What a status means

```mermaid
flowchart TD
    A["metric request<br/>(id + version)"] --> B{"semantic document<br/>installed and confirmed?"}
    B -- no --> N1["needs_verification<br/>no value"]
    B -- yes --> C{"metric defined?"}
    C -- no --> N1
    C -- yes --> D{"rules pass?<br/>duplicate/null keys, orphans"}
    D -- no --> N1
    D -- yes --> E{"evidence hash and<br/>snapshot verify?"}
    E -- no --> R["run_error<br/>no value"]
    E -- yes --> OK["completed + certified:true<br/>value + evidence ids"]
    A -. "over budget" .-> BX["budget_exhausted<br/>no value"]
    A -. "unauthorized asset" .-> RJ["rejected<br/>no value"]
```

Observations (list, describe, profile, relationship) return `completed` with `certified:false`; their counts are evidence, not business results. Hybrid candidates carry `approved:false` and are always shown with `Needs operator verification`.

## 4. Module map

| Path | Role |
|---|---|
| `src/mini_data_agent/importer/` | `config` (strict operator config), `sources` (controlled copy), `names` (identifier sanitizing, type allowlist), `worker` (isolated DuckDB loader/verifier), `build` (orchestration, seal, atomic rename), `cli` |
| `src/mini_data_agent/app/workspace.py` | permission-gated open, summary, operator semantic install |
| `src/mini_data_agent/app/session.py` | `AppSession` over `bind_startup` and `ToolService` (the MCP tool surface, in-process) |
| `src/mini_data_agent/app/analysis.py`, `bi.py` | deterministic exploration; confirmed-metric and static policy views |
| `src/mini_data_agent/app/runner.py`, `ledger.py` | hybrid runs with labels, opt-in and attempt ledger |
| `src/mini_data_agent/app/cli.py`, `ui/` | `mda` entry point; Streamlit pages |
| `src/mini_data_agent/app/demo.py`, `demo_data/` | two synthetic sample domains |
| `src/mini_data_agent/secure_fs.py` | owner-private creation and permission checks (ported from PR #10) |

## 5. Migration map from earlier PRs

| Source | Taken | Not taken |
|---|---|---|
| PR #10 `fix/p5-secure-workspace-defaults` @ `6cce244` | `secure_fs`, private creation modes in fixtures/evidence/session/connector, MCP startup and per-call permission gate, P5-S tests and reports | none |
| PR #9 `docs/p5-cd-readiness` @ `8273872` | SDK/Inspector demos and quickstart, MCP reference architecture, release docs, audit scripts | evidence logs (kept on the PR branch), README text (rewritten) |
| PR #6 `feat/kiroween-2026` @ `25266f4` | the ideas and tested behaviors of `mda_app_kit` (workspace writer, runner, evidence reader, report helpers), Data Explorer and Trusted BI service logic and Streamlit layout | hard-coded warehouse and orders datasets (replaced by importer + sample files), competition docs and specs, `apps/` directory layout (code now lives in the package), `MDA_APPS_*` variables |
