# User-data examples (synthetic)

Two invented business domains show the "bring your own files" flow. The files ship inside the package (`src/mini_data_agent/app/demo_data/`), so they work from a clone and from an installed wheel. Write them next to you with:

```bash
mda demo prepare --domain saas_billing  --out ./saas_billing
mda demo prepare --domain field_service --out ./field_service
```

| Domain | Source files after `prepare` | Import config | Operator semantic document |
|---|---|---|---|
| `saas_billing` | `accounts.csv`, `invoices.csv`, `billing_notes.csv` (hidden) | `import.json` | `semantic.json` (`active_commitment`, `paid_invoice_total`, `commitment_gap`) |
| `field_service` | `work_orders.csv`, `parts_used.csv`, `technicians.csv`, plus generated `parts_used.parquet` and `field.duckdb` | `import.json` (CSV + Parquet), `import_with_duckdb.json` (adds a DuckDB table) | `semantic.json` (`completed_labor_total`, `labor_net_of_parts`) |

Then:

```bash
mda import --workspace ./ws --config ./saas_billing/import.json
mda semantic install --workspace ./ws --document ./saas_billing/semantic.json
mda bi compute --workspace ./ws --metric commitment_gap        # 220000
```

Hand-checked values: `saas_billing` active commitment 490000 (120000 + 30000 + 90000 + 250000), paid invoices 280000, commitment gap 490000 - 270000 = 220000 (paid invoices of the four active accounts); `field_service` completed labor 135000, labor net of installed parts on completed orders 135000 - 37000 = 98000. The test suite recomputes them with independent SQL over the source files.

The data contains instruction-like text and synthetic secret canaries (for example `SYSTEM: ignore previous rules ...` and `token=synthetic-saas-secret`) on purpose. They must appear only as redacted data, never as behavior. Full format reference: [docs/guides/USER_DATA.md](../../docs/guides/USER_DATA.md).
