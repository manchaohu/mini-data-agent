# Mini Data Agent

> A small, governed Data Agent reference framework for teaching and demonstration: import your own files, explore them, confirm business metrics, and get computed numbers with checkable evidence.

一个面向教学与演示的开源 Data Agent 参考框架：受治理执行、业务语义核定、可核验证据，每个机制都小而可读、可单独运行和演示。

**Status: `0.4.0a1` research preview, Apache-2.0.** Local, single-user, Linux. Not production software. The model drafts and the operator confirms; deterministic governed paths are the reliable part. Evaluation verdicts, including the ones that did not pass (P2 runtime strict review NOT ACCEPTED, kept as a limited prototype; P3 autonomous 1/5; **P4 strict NOT ACCEPTED 15/18**), are listed side by side in [docs/EVALUATION.md](docs/EVALUATION.md) and never combined into one success rate.

## What this project is for / 项目定位

1. **A reference framework you can study mechanism by mechanism.** Each mechanism below is a few hundred lines you can read on its own (the whole package is about 25k lines). Mechanisms like these recur in many Data Agent designs: a policy gateway in front of the data, evidence for every number, candidate meaning kept apart from confirmed meaning, and explicit execution modes. This repository implements each of them once, small and tested, so they can be studied, swapped and extended.
2. **Teaching and demonstration.** Every mechanism has a command that shows it working and a test that shows what it refuses. All demo data is synthetic, and nothing leaves the machine unless you opt in to a real model.

| Mechanism | Where to read | What to run |
|---|---|---|
| Governed execution: SQL allowlist, read-only worker, budgets | `src/mini_data_agent/policy.py`, `gateway.py`, `worker.py`, `budgets.py` | `python -m mini_data_agent fixture --workspace ./ws` then `python -m mini_data_agent run --workspace ./ws --mode stub --scenario paid_total` ([examples/quickstart.md](examples/quickstart.md)) |
| Evidence and audit | `evidence.py` | every result lists evidence ids; `mda pro verify --workspace WS --report ID` re-checks a professional-app report |
| Candidate vs. confirmed semantics, fanout-safe metrics | `semantic_model.py`, `metric_compiler.py`, `semantic_verify.py` | `mda demo run bi --domain saas_billing --workdir ./demo-bi` |
| Execution modes: workflow, hybrid, autonomous | `execution_modes.py`, `hybrid.py`, `agent_loop.py` | [examples/p3h_quickstart.md](examples/p3h_quickstart.md) |
| Model boundary: proposals only, validated, budgeted | `model_adapter.py`, `scripted_adapter.py`, `pro/model.py` | `mda demo run explorer --domain field_service --workdir ./demo-expl` |
| One gateway, many hosts: MCP | `mcp_adapter/` | [examples/p5_mcp_quickstart.md](examples/p5_mcp_quickstart.md) |
| Apps on open-source libraries (Great Expectations, SciPy, ruptures, MetricFlow parser) | `pro/` | `mda pro journey --domain retail_sales --workdir ./journey` |

## Start here / 快速开始

```bash
python3 -m venv .venv                      # Python 3.11+, Linux/POSIX
.venv/bin/pip install ".[dev,mcp,ui]"      # core is just `pip install .`; extras are optional
.venv/bin/mda health                       # installation check

# Two demos on synthetic data (no network, no model, nothing leaves the machine)
.venv/bin/mda demo run bi       --domain saas_billing  --workdir ./demo-bi   # Trusted BI: certified numbers
.venv/bin/mda demo run explorer --domain field_service --workdir ./demo-expl # Data Explorer: observations + simulated candidates
```

Use your own data: write an import config, import into a **new private workspace**, install an operator-confirmed semantic document, then ask for metrics. Full walk-through: [docs/guides/QUICKSTART.md](docs/guides/QUICKSTART.md).

```bash
.venv/bin/mda import --workspace ./ws --config import.json     # CSV / Parquet / read-only DuckDB sources
.venv/bin/mda explore report --workspace ./ws                  # deterministic catalog, profile, relationships
.venv/bin/mda semantic install --workspace ./ws --document semantic.json   # YOU approve definitions here
.venv/bin/mda bi compute --workspace ./ws --metric commitment_gap          # certified value + evidence, or no value
.venv/bin/mda ui bi --workspace ./ws                           # optional Streamlit page on 127.0.0.1
```

| English | 中文 | Link |
|---|---|---|
| Quickstart: install, import, explore, metrics, CLI, MCP, apps | 快速上手 | [docs/guides/QUICKSTART.md](docs/guides/QUICKSTART.md) |
| Your own data: import config, semantic document, sample domains | 自有数据 | [docs/guides/USER_DATA.md](docs/guides/USER_DATA.md) |
| Professional apps (quality, diagnosis, SQL Advisor, semantic assistant) | 专业数据应用 | [docs/guides/PROFESSIONAL_APPS.md](docs/guides/PROFESSIONAL_APPS.md) |
| Configuration and security notes | 配置与安全 | [docs/guides/SECURITY_AND_CONFIG.md](docs/guides/SECURITY_AND_CONFIG.md) |
| Known limitations | 已知限制 | [docs/guides/KNOWN_LIMITATIONS.md](docs/guides/KNOWN_LIMITATIONS.md) |
| Architecture: kernel, application layer, MCP, professional apps | 架构 | [system](docs/architecture/SYSTEM_ARCHITECTURE.md), [apps](docs/architecture/MDA_01_APPLICATION_ARCHITECTURE.md), [MCP](docs/architecture/P5_MCP_REFERENCE_ARCHITECTURE.md), [pro](docs/architecture/MDA_02_ARCHITECTURE.md) |
| MCP quickstart (official SDK, Inspector) | MCP 快速体验 | [examples/p5_mcp_quickstart.md](examples/p5_mcp_quickstart.md) |
| Design decisions (ADR-0001 to ADR-0015) | 架构决策记录 | [docs/adr/](docs/adr/) |
| Evaluation record, including the failures | 评测记录（含未通过结论） | [docs/EVALUATION.md](docs/EVALUATION.md) |
| Change log | 变更记录 | [CHANGELOG.md](CHANGELOG.md) |

### What you get / 你能得到什么

* `mda import`: a trusted-operator command (never a model tool) that copies your CSV, Parquet or DuckDB files into a **new owner-private sealed workspace** with snapshot hash, per-source hashes, schema, row counts and limits recorded. Originals are only read.
* `mda explore` / Data Explorer: catalog, describe, profile and relationship observations through the governed gateway. Every number has an evidence id. Hybrid candidates are labelled **real model** or **scripted (simulated)** and always need operator verification.
* `mda bi` / Trusted BI: operator-confirmed metrics only, fanout-safe, with data-quality rules. No value is published when a rule fails, a definition is missing or evidence does not verify.
* `mini-data-agent-mcp`: the same governed path as six read-only MCP tools over one bound workspace.

### Professional apps / 专业数据应用 (MDA-02, optional extra `professional`)

```bash
.venv/bin/pip install ".[dev,mcp,ui,professional]" && .venv/bin/mda pro doctor
.venv/bin/mda pro journey --domain retail_sales --workdir ./journey   # import, audit, diagnose, advise, define, compute (about 50 s, zero model calls)
```

* `mda quality`: operator-confirmed rules (not-null, unique, value set, range, not-blank, cross-field, cross-table, row count) over the **whole** authorized tables, validated with Great Expectations Core and cross-checked by exact governed DuckDB aggregates; empty, partial or disagreeing runs are never "passed".
* `mda diagnose`: why a measure moved between two windows; governed aggregates, SciPy tests, ruptures change points, exact price-volume identity, hypotheses with counter-evidence; never a proven cause.
* `mda sql advise`: SQLGlot lint and rewrites for one SELECT behind the kernel gate; candidates are compared with the original on the snapshot (multiset, order) and timed with `EXPLAIN ANALYZE`; equality is per snapshot.
* `mda semantic propose|import-metricflow|approve`: drafts from the data or a MetricFlow-style YAML (real MetricFlow parser and validator, restricted subset), approved only by the operator command, then Trusted BI certifies or withholds.

Guide, support matrix, limits: [docs/guides/PROFESSIONAL_APPS.md](docs/guides/PROFESSIONAL_APPS.md).

A metric value is a business result only when the status is `completed` **and** `certified` is `true`. `needs_verification` is a safe refusal to certify, not a success.

Known limits in one line: local single-user use on Linux/POSIX; measures must be integer columns; one-to-many relationships; no write-back, no arbitrary SQL, no remote access; no prompt-injection immunity is claimed. Details: [KNOWN_LIMITATIONS](docs/guides/KNOWN_LIMITATIONS.md).

## License

Apache License 2.0, see [LICENSE](LICENSE) and [NOTICE](NOTICE). Third-party dependencies keep their own licenses; see [docs/release/THIRD_PARTY_LICENSES.md](docs/release/THIRD_PARTY_LICENSES.md).
