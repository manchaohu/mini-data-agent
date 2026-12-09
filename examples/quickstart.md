# P1 quickstart

The stub runtime runs a fixed plan through the gateway. It does not call a model.

```bash
python -m venv .venv
.venv/bin/pip install ".[dev]"
.venv/bin/python -m mini_data_agent fixture --workspace ./workspace
.venv/bin/python -m mini_data_agent run --workspace ./workspace --mode stub --scenario paid_total
.venv/bin/python -m pytest -q
```

`fixture` creates `workspace/fixture.duckdb`, the allowlist, and a snapshot hash, then closes the write connection. `run` prints one JSON object on stdout. Exit codes: `0` completed, `1` rejected, `2` run_error, `3` needs_verification, `4` budget_exhausted.

Scenarios: `paid_total`, `unknown_rule`, `denied_query`, `connector_exception`, `budget_exhausted`.

The paid-total plan is list, describe, profile, then `SELECT SUM(amount_cents) FROM orders WHERE status = 'paid'`. The expected total is the sum of the sealed paid rows (1000 and 2500 cents). `internal_notes` is in the database and is not in the scope.
