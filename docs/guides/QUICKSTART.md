# Quickstart

Research preview, Linux/POSIX, Python 3.11 or newer. Everything below runs locally. The default path makes no network call and no model call.

## 1. Install

```bash
git clone https://github.com/manchaohu/mini-data-agent.git && cd mini-data-agent
git checkout impl/mda-01-application-integration          # candidate branch
python3 -m venv .venv
.venv/bin/pip install ".[dev]"                            # core + tests
.venv/bin/pip install ".[dev,mcp]"                        # + official MCP SDK (mcp==2.3.0)
.venv/bin/pip install ".[dev,mcp,ui]"                     # + Streamlit pages (streamlit==1.67.0)
.venv/bin/mda health                                      # prints versions, kernel preflight, optional extras
```

The core needs only `duckdb==2.0.1` and `sqlglot==30.35.0`. Observed dependency closures are recorded in `requirements.lock`, `requirements-mcp.lock` and `requirements-ui.lock`. To install from a built wheel instead of a clone: `python -m build` (or `pip wheel . --no-deps`), then `pip install dist/mini_data_agent-0.3.0-py3-none-any.whl` in a fresh virtualenv. The sample domains ship inside the wheel.

## 2. Two demos (synthetic data)

```bash
.venv/bin/mda demo run bi       --domain saas_billing  --workdir ./demo-bi
.venv/bin/mda demo run explorer --domain field_service --workdir ./demo-expl
```

Each command writes ordinary sample files (CSV; Parquet and DuckDB generated from CSV for `field_service`), imports them into a new private workspace, installs the sample's operator-confirmed semantic document, and runs one application. They print the mode (`workflow (deterministic, zero model calls)` or `scripted adapter (offline, simulated; not a model)`), the status, the evidence ids and the limitations. `--workdir` must not exist.

Expected certified values (hand-checked, also verified by independent SQL in the test suite):

| Domain | Metric | Value (cents) | Meaning |
|---|---|---|---|
| saas_billing | `active_commitment` | 490000 | sum of commitments of active accounts |
| saas_billing | `paid_invoice_total` | 280000 | sum of paid invoices |
| saas_billing | `commitment_gap` | 220000 | active commitments minus paid invoices of those accounts (one-to-many, fanout-safe) |
| field_service | `completed_labor_total` | 135000 | labor on completed work orders |
| field_service | `labor_net_of_parts` | 98000 | completed labor minus installed parts on those orders |

## 3. Your own data, step by step

```bash
mda demo prepare --domain saas_billing --out ./sample     # optional: starting files to copy and edit
mda import --workspace ./ws --config ./sample/import.json
mda inspect --workspace ./ws                              # schema, row counts, source hashes, hidden assets
mda explore report --workspace ./ws                       # observations, flags, unconfirmed relationships
mda explore candidates --workspace ./ws                   # candidate proposals (scripted, offline)
# You read the evidence, then write your definitions in a semantic document (docs/guides/USER_DATA.md):
mda semantic install --workspace ./ws --document ./sample/semantic.json
mda bi metrics --workspace ./ws
mda bi compute --workspace ./ws --metric commitment_gap
mda bi policy  --workspace ./ws                           # what the SQL gate allows and denies
```

* `mda import` writes only to a **new** directory (or an empty owner-private one). It never overwrites, never follows a symlink to a source, never modifies a source file. See [USER_DATA.md](USER_DATA.md).
* Candidates are proposals. Nothing approves them except you, by writing and installing a semantic document.
* Add `--json` to `health`, `inspect`, `semantic`, `explore`, `bi` and `demo` for one JSON document. `mda import` has no `--json`: it always prints one JSON document on stdout (the report, or `{"status": "refused", ...}`), and the usage error of an unknown flag is exit 2. Exit codes: `0` completed, `1` run_error, `2` rejected or refused input, `3` needs_verification (also: completed but not certified), `4` budget_exhausted, `5` BLOCKED (credentials or attempt cap missing, nothing ran), `6` REFUSED (explicit opt-in not given, nothing ran).

## 4. Applications

```bash
mda ui explorer --workspace ./ws        # http://127.0.0.1:8501  (needs the [ui] extra)
mda ui bi       --workspace ./ws --port 8502
```

The page binds `127.0.0.1` only and takes the workspace from the command line, never from the browser. Both pages show the mode, status, limitations and the evidence read back through the kernel's hash check. The CLI and the pages call the same API, so their values agree.

## 5. Optional real model (explicit opt-in)

The default is scripted/offline. A real run sends bounded observations of the **authorized** assets (asset and column names, types, aggregate counts, min/max values) to your provider. It needs all of:

```bash
export MDA_MODEL_API_KEY=...            # read from the environment only; never printed or stored
export MDA_MODEL_BASE_URL=https://...   # OpenAI-compatible; https, or http on localhost
mda explore candidates --workspace ./ws --mode real --model <id> --accept-egress
```

Without the credentials the result is `BLOCKED` (exit 5). Without `--accept-egress` it is `REFUSED` (exit 6). Neither starts the kernel, and a scripted result is never substituted. Attempts are recorded (model id, count, status, tokens; no key, prompt or data) in `$MDA_MODEL_LEDGER` (default `~/.local/state/mini-data-agent/model_ledger.jsonl`); `MDA_MODEL_ATTEMPT_CAP` and `MDA_MODEL_TOTAL_CAP` can only lower the defaults of 20 per model and 40 in total.

## 6. MCP and the P1 CLI

* MCP server (six read-only tools, one bound workspace): [examples/p5_mcp_quickstart.md](../../examples/p5_mcp_quickstart.md). `mini-data-agent-mcp --workspace ./ws --semantic-config semantic.json` serves a workspace made by `mda import` exactly like one made by the fixture command. One command runs the SDK walkthrough: `examples/p5_mcp/quickstart.sh`.
* The original P1/P3-H CLI keeps its commands, flags, JSON and exit codes: `python -m mini_data_agent fixture|run|preflight` (see `examples/quickstart.md`, `examples/p3h_quickstart.md`). Two safety rules were added in MDA-01-R: `run` refuses an unsafe existing workspace before any work (exit 2, `workspace_insecure`, `workspace_not_owned`, `symlink_escape`, `workspace_missing` or `workspace_invalid`), and `fixture` accepts only a new directory or an empty directory you own with mode 0700 (it never overwrites, so rebuild into a new directory). See [SECURITY_AND_CONFIG.md](SECURITY_AND_CONFIG.md#migrating-an-existing-workspace-or-a-script).

## 6b. Professional apps (MDA-02)

Data quality rules, diagnosis of a moving measure, SQL advice and semantic drafting, on the same workspace. Install the optional extra, then one command runs the whole journey on synthetic data:

```bash
.venv/bin/pip install ".[dev,mcp,ui,professional]"
.venv/bin/mda pro doctor
.venv/bin/mda pro journey --domain retail_sales --workdir ./journey-retail
```

The four apps one by one, the rule and hypothesis support matrix, exit codes and storage: [PROFESSIONAL_APPS.md](PROFESSIONAL_APPS.md). UI: `.venv/bin/mda ui pro --workspace ./ws`.

## 7. Tests

```bash
.venv/bin/python -m pytest -q                          # full suite (about 10 minutes)
.venv/bin/python -m pytest tests/mda01 -q              # MDA-01 import, app, CLI and UI tests
.venv/bin/python -m pytest tests/mda02 -q              # MDA-02 professional apps (needs the [professional] extra, else skipped as BLOCKED)
```

Core-only environment (`pip install ".[dev]"`, no `mcp`): run the same command with `--deselect tests/test_p5_mcp_packaging.py::test_mcp_24_reproducible_clean_environment_rerun`. MCP-24 re-runs MCP-01..23 from `git archive HEAD` and compares them with the outer run, so it is meaningful only in an environment that ran them (it also needs a clean git tree).

The UI tests skip without the `[ui]` extra and the MCP tests skip without the `[mcp]` extra. A skipped test is not a pass.
