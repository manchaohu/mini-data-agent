# P2 quickstart

Stub commands in `examples/quickstart.md` are unchanged. The commands below use the P2 runtime.

Scripted mode does not call a provider. It is a deterministic adapter for tests and local inspection. Real mode sends synthetic observations to the endpoint you configure.

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.lock
.venv/bin/pip install --no-deps .
.venv/bin/python -m mini_data_agent fixture --workspace ./workspace --dataset inventory-a
.venv/bin/python -m mini_data_agent run --workspace ./workspace --mode scripted \
  --goal "sum of received_units where receipt_state is completed"
```

Other scripted goals:

- `Discover tables and columns.`
- `Profile row counts and candidate keys.`
- `What is the net stock after adjustments?` (clarifies; it does not invent a net-stock formula)

`inventory-b` renames the tables and changes the values. Use `sum of qty_in where lot_status is posted` there. A plan that hardcodes the inventory-a total does not satisfy inventory-b.

Real mode, only after you accept egress of synthetic observations. Use the same explicit aggregate sentence as the evaluation contract. A free-form question such as "What are the received units for completed receipts?" is not a positive acceptance case.

```bash
export MDA_MODEL_API_KEY=...
export MDA_MODEL_BASE_URL=https://your-endpoint.example/v1
.venv/bin/python -m mini_data_agent run --workspace ./workspace --mode real \
  --goal "sum of received_units where receipt_state is completed" \
  --model your-model-id
```

Missing `MDA_MODEL_API_KEY` exits 2 with `missing_credentials` and does not open a connection. `OPENAI_API_KEY` is not read. Do not treat a scripted exit code 0 as a real-model pass.
