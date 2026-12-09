# P3 quickstart

P1 stub commands and P2 scripted commands are unchanged. The commands below exercise the semantic slice. Scripted mode does not call a provider. A scripted exit code is not an L31–L35 result.

The commerce fixture seeds sale lines and refund events. It does not store the metric total. The operator file `examples/semantic/commerce_v1.json` is a confirmed contract for eligible sale amounts minus settled refunds linked to those lines. Copy it into the workspace as `semantic.json`. Do not point the model at a path outside the workspace.

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.lock
.venv/bin/pip install --no-deps .
.venv/bin/python -m mini_data_agent fixture --workspace ./workspace --dataset commerce
install -m 600 examples/semantic/commerce_v1.json ./workspace/semantic.json   # 0600: the CLI refuses a group/other-readable bound config
.venv/bin/python -m mini_data_agent run --workspace ./workspace --mode scripted \
  --task-kind metric --metric-id net_paid_sales --metric-version 1 \
  --semantic-config semantic.json \
  --goal "Compute the confirmed net paid sales metric."
```

Other scripted tasks:

```bash
.venv/bin/python -m mini_data_agent run --workspace ./workspace --mode scripted \
  --task-kind candidate \
  --goal "Propose candidate grains, keys, and the sale to refund relationship."

.venv/bin/python -m mini_data_agent fixture --workspace ./profile --dataset commerce-coverage
.venv/bin/python -m mini_data_agent run --workspace ./profile --mode scripted \
  --task-kind profile \
  --goal "Profile permitted text columns across all discoverable assets."
```

`commerce-alt` uses different status literals. The same runtime contract shape applies after the operator changes the filter values and reseals the hash. A plan that hardcodes the commerce total does not satisfy `commerce-alt`.

Candidate output stays `status=candidate`. It does not write `semantic.json`. Metric completion requires the confirmed file. Missing config, a stale version, or a failed grain rule ends `needs_verification` and does not publish a certified value.

Real mode is L31–L35. Run it only after accepting egress of synthetic observations. See `docs/implementation/P3_LIVE_HANDOFF.md`. Do not treat the scripted commands above as those gates.
