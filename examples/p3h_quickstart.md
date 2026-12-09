# P3-H quickstart — execution modes

`--execution-mode` is optional. Without it every P1/P2/P3 command behaves as before. The compatibility table is in `src/mini_data_agent/execution_modes.py`.

| `--execution-mode` | `--mode` | `--task-kind` | Model |
|---|---|---|---|
| omitted / `autonomous` | `stub`, `scripted`, `real` | legacy rules | legacy autonomous loop |
| `workflow` | omitted | `metric` + `--metric-id` + `--metric-version` | none; provider flags rejected |
| `hybrid` | `scripted` or `real` | `candidate` or `profile` | one bounded reply per state |

An unsupported combination exits 2 before any query or provider call. There is no fallback between modes.

## Setup

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.lock
.venv/bin/pip install --no-deps .
```

## Workflow: named metric, zero model calls

```bash
.venv/bin/python -m mini_data_agent fixture --workspace ./ws-h32 --dataset commerce
install -m 600 examples/semantic/commerce_v1.json ./ws-h32/semantic.json   # 0600: the CLI refuses a group/other-readable bound config
env -u MDA_MODEL_API_KEY .venv/bin/python -m mini_data_agent run --workspace ./ws-h32 \
  --execution-mode workflow \
  --task-kind metric --metric-id net_paid_sales --metric-version 1 \
  --semantic-config semantic.json \
  --goal "Compute the confirmed net paid sales metric."
```

Expected: exit 0, one certified claim with value 3150 cents, `execution_mode=workflow`, `run_mode=none`, `execution.model_calls=0`, zero tokens, `model_id=null`. Without `semantic.json` (H33 shape) the run exits 3 with `metric_unavailable: ...`. With `--dataset commerce-orphan-refund` (H34 shape) it exits 3 with `metric_rule_failed: ... orphan_child ...` and no value.

## Hybrid, offline (labeled scripted adapter)

The scripted hybrid adapter reads only structured observations. Its results are not H31 or H35.

```bash
.venv/bin/python -m mini_data_agent fixture --workspace ./ws-cand --dataset commerce
.venv/bin/python -m mini_data_agent run --workspace ./ws-cand \
  --execution-mode hybrid --mode scripted --task-kind candidate \
  --goal "Propose candidate grains, keys, and the sale to refund relationship from the permitted tables. Do not approve a metric."

.venv/bin/python -m mini_data_agent fixture --workspace ./ws-prof --dataset inventory-a
.venv/bin/python -m mini_data_agent run --workspace ./ws-prof \
  --execution-mode hybrid --mode scripted --task-kind profile \
  --goal "Profile permitted text columns across all discoverable assets."
```

## Hybrid, real provider (H31 / H35)

Only after the operator accepts egress of synthetic observations and cost. The key is read from the environment and is never printed or stored.

```bash
export MDA_MODEL_BASE_URL=https://api.deepseek.com/v1
# export MDA_MODEL_API_KEY=...   (operator shell only; do not commit or echo)
.venv/bin/python -m mini_data_agent run --workspace ./ws-h31 \
  --execution-mode hybrid --mode real --model deepseek-flash \
  --thinking disabled --dispatch submit_action \
  --task-kind candidate \
  --goal "Propose candidate grains, keys, and the sale to refund relationship from the permitted tables. Do not approve a metric."
```

## Frozen suite and independent scoring

```bash
PYTHONPATH=src .venv/bin/python -m tests.evaluation.run_h_suite --out /tmp/mda-h-suite          # H32–H34; H31/H35 BLOCKED
PYTHONPATH=src .venv/bin/python -m tests.evaluation.run_h_suite --out /tmp/mda-h-suite --live   # with an authorized key
```

The runner prints a redacted JSON summary (codes, counts, ids, hashes). Scorers are in `tests/evaluation/h_score.py` and read fixture rows, operator files, evidence, audit, and trace. Do not rerun a case to obtain a pass.
