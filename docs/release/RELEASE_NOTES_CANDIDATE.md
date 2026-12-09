# Mini Data Agent 0.4.0a1 — first public research preview

Release notes. Decisions: [ADR-0015](../adr/0015-teaching-framework-positioning-and-0.4.0a1-release.md).

## What it is

Mini Data Agent is a small, governed Data Agent reference framework for teaching and demonstration. It runs locally over DuckDB. It provides:

- sealed workspaces imported from your own CSV, Parquet or DuckDB files;
- a policy and SQL-allowlist gateway with a read-only worker and budgets;
- evidence for every number;
- operator-confirmed semantics, with fanout-safe metrics and data-quality checks;
- explicit execution modes (workflow, hybrid, autonomous);
- an optional local stdio MCP server;
- example apps: Data Explorer, Trusted BI, and four professional apps (data quality, diagnosis, SQL Advisor, Semantic Assistant) built on Great Expectations Core, SciPy, ruptures and the MetricFlow parser.

The model drafts and the operator confirms. Deterministic governed paths are the reliable part.

## Install

```bash
python3 -m venv .venv && .venv/bin/pip install "mini_data_agent-0.4.0a1-py3-none-any.whl[dev,mcp,ui,professional]"
.venv/bin/mda health
.venv/bin/mda pro journey --domain retail_sales --workdir ./journey
```

The core install needs only `duckdb==2.0.1` and `sqlglot==30.35.0`. All extras are optional. Package-index upload is not part of this release; install from the release assets or from source.

## Evaluation record (unchanged, reported separately)

- P1 kernel: independently accepted.
- P2 runtime: limited prototype; the original strict review was NOT ACCEPTED.
- P3 autonomous experiment: **NOT ACCEPTED (1/5)**.
- P3-H workflow and hybrid modes: independently accepted (5/5).
- **P4 blind evaluation: strict NOT ACCEPTED (15/18).** Two hybrid cases ended in safe non-completion and one case was interrupted by the runner. The P4 tasks are now exposed and cannot be reused as a blind test.
- P5-B MCP adapter: independently accepted.
- MDA-01 and MDA-02 application layers: accepted as research prototypes after independent review.

These results cover different contracts and are not combined into one success rate. See [EVALUATION.md](../EVALUATION.md).

## Fixed since the previous unpublished build

- Great Expectations results are paired with rules by tag, not by position.
- A model hint for an already drafted measure no longer drops that measure's metric.

## Tested environment

Linux x86_64, CPython 3.11: full suite 834 passed, 0 failed, 0 skipped (`pytest`). Python 3.12 and 3.13 are not tested for this release, so they are not declared. macOS is untested. Windows is unsupported.

## Known limitations

- Local, single operator, one workspace per process, Linux/POSIX.
- Measures are integer sums with one equality filter; relationships are one-to-many on one key.
- The SQL gate rejects `AND`/`OR` (G1); it also rejects window functions, date functions and `EXCEPT`.
- No write-back, no arbitrary SQL, no remote access.
- All demo data is synthetic, and real-model experiments used one provider.
- No production security, sandbox, multi-user isolation or prompt-injection immunity is claimed.

Full list: [KNOWN_LIMITATIONS.md](../guides/KNOWN_LIMITATIONS.md).

## License

Apache-2.0. Third-party licenses: [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md).
