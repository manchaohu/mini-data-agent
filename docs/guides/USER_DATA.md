# Your own data

## Import config (`mda.import.1`)

The operator writes this file. Nothing in a data file, a column name, a comment or a model reply can change it.

```json
{
  "schema": "mda.import.1",
  "dataset_id": "saas_billing",
  "scope_id": "scope-saas",
  "sources": [
    {"path": "accounts.csv",      "format": "csv", "asset": "accounts"},
    {"path": "invoices.csv",      "format": "csv", "asset": "invoices"},
    {"path": "billing_notes.csv", "format": "csv", "asset": "billing_notes", "visibility": "hidden"}
  ],
  "limits": {"max_rows": 100000}
}
```

| Field | Rule |
|---|---|
| `path` | Relative paths resolve next to the config file. No `..` component, no control characters. A symlink at **any** component is refused (pass the resolved real path). Must be a regular file. |
| `format` | `csv`, `parquet` or `duckdb`. The file's leading/trailing bytes must match (`PAR1`, `DUCK`, valid UTF-8 without NUL for CSV). |
| `asset` | The table/asset name: `[A-Za-z_][A-Za-z0-9_]{0,47}`, unique case-insensitively. The asset id is `main.<asset>`. |
| `table` | DuckDB sources only: the base table to copy (from schema `main`). Views and macros are never read. |
| `visibility` | `authorized` (default) puts the asset in the policy scope. `hidden` stores it in the snapshot but outside the scope, so every tool refuses it. At least one source must be authorized. |
| `exclude_columns` | Columns that are never copied. A name that does not exist is an error, not ignored. |
| `column_types` | CSV only. Override a detected type with one of `BIGINT INTEGER SMALLINT TINYINT DOUBLE BOOLEAN DATE TIMESTAMP VARCHAR DECIMAL(p,s)` (for example `VARCHAR` to keep leading zeros). |
| `delimiter` | CSV only: `,` `;` `\|` or `tab`. |
| `limits` | Optional. Each value may be lowered, or raised up to a program ceiling. Default / ceiling: `max_file_bytes` 64 MiB / 512 MiB, `max_rows` 1,000,000 / 10,000,000, `max_columns` 100 / 500, `max_sources` 16 / 32, `max_snapshot_bytes` 256 MiB / 1 GiB, `timeout_s` 120 / 600. |

Shorthand without a config file: `mda import --workspace ws --scope-id scope-x --source csv:orders=orders.csv --source parquet:items=items.parquet --source duckdb:cust=crm.duckdb#customers`.

### What the importer does

1. Checks the target: it must be new, or an existing **empty, owner-private (0700)** directory. Non-empty, insecure, foreign-owned or symlinked targets are refused and never changed.
2. Copies each source (bounded size, hash computed on the copied bytes, a change during the copy is refused) into a private staging directory next to the target. The original is opened read-only.
3. Loads the copy in a separate worker process: DuckDB with external access disabled and locked, one readable path, no ATTACH of anything else, no extensions, no network, bounded memory, CPU and file size. Column names, cell values and comments are never placed in SQL text; columns are addressed by position.
4. Sanitizes column names to lower-case ASCII identifiers (`Order ID` becomes `order_id`) and records the original name as an escaped, truncated display string.
5. Verifies the snapshot (exact table set, no views, sequences or extra schemas), writes `manifest.json` and `policy.json` (0600) in the kernel format and checks them with the kernel loaders and the permission check.
6. Renames the staging directory to the target. Any failure before this removes the staging directory; the target never exists half-built.

The workspace holds `fixture.duckdb` (the snapshot), `manifest.json` (snapshot hash, per-source SHA-256, size, schema, row counts, limits, importer version; the source *paths* are not recorded) and `policy.json`. DuckDB sources must have no `.wal` file next to them (run `CHECKPOINT` and close the database first). Unsupported column types (`LIST`, `STRUCT`, `BLOB`, `HUGEINT`, time zones, ...) are refused; cast them in the source or exclude the column.

### CSV records are read strictly

The first logical record is the header; the loader may not skip lines or rewrite it. The file is scanned once, record by record, with a standard CSV reader (quoted delimiters, quoted newlines, `""` escapes, CRLF and a UTF-8 BOM are fine; physical lines are never counted). Every record must have exactly as many fields as the header. The import is refused with `source_parse_error` (and no workspace, no manifest, nothing left behind) for: a note or any other line before the header, a record with more or fewer fields at any position, an unclosed quote, a blank line between records, text after a closing quote, an empty file, a NUL byte, or invalid UTF-8. Trailing blank lines at the end of the file are ignored. After loading, the column names and the number of rows DuckDB read are compared with the scan; a difference is refused too, so a smaller successful import cannot happen. A header-only file imports as an empty table.

**Empty strings are NULL.** DuckDB reads an unquoted or quoted empty field as NULL; a field with a space is a string. An empty cell in a measure column therefore becomes NULL and the metric is withheld by the `null_base_amount` / `null_child_amount` rules instead of being counted as zero. This is existing behavior, now documented; it is not changed. If an empty string must stay a value, convert it in the source before import.

## Operator semantic document

A semantic document is the **only** place a metric gets its meaning. It uses the existing `p3.semantic.1` format and is installed with `mda semantic install`, which validates it with the kernel, seals it with a canonical hash and writes it 0600. Candidates cannot be installed: a document with `proposal_id` or a non-`confirmed` status is refused.

Rules enforced by the kernel validator (`src/mini_data_agent/semantic_model.py`): every asset must be in the scope; keys are one column each; measures are `sum` over an **integer** column with at most one `eq` filter; relationships are `one_to_many` with `reject` null and orphan policies; metrics are `sum` (single table, or parent plus child) or `difference` (parent measure minus child measure over a relationship) in the same unit; no SQL, formulas, paths or free-form expressions.

Single-table metric (excerpt from `saas_billing`):

```json
{"measure_id": "paid_invoice_amount", "entity_id": "invoice", "column": "amount_cents", "unit": "cents",
 "aggregation": "sum", "null_policy": "reject", "filters": [{"column": "status", "op": "eq", "value": "paid"}], "status": "confirmed"}
{"metric_id": "paid_invoice_total", "version": "1", "label": "Paid invoice total", "definition": "Sum of paid invoice amounts in cents.",
 "base_entity": "invoice", "measure_refs": ["paid_invoice_amount"], "operation": "sum", "time_scope": "snapshot",
 "status": "confirmed", "provenance": {"authority": "operator"}}
```

Joined metric: relationship `account_invoices` (`account.account_id` to `invoice.account_id`) plus a metric with `"operation": "difference"`, `"relationship_ref": "account_invoices"` and `"measure_refs": ["active_commit", "paid_invoice_amount"]` (parent measure first). The compiler aggregates children per parent before joining, so a parent with several children is counted once. The full documents are in `src/mini_data_agent/app/demo_data/*/semantic.json`; `mda demo prepare` copies them out.

Metric values are certified only when every mandatory rule passes: `duplicate_base_key`, `null_base_key`, `null_base_amount` and, for joined metrics, `duplicate_child_key`, `null_child_key`, `null_child_amount`, `orphan_child`. If your data has an orphan child or a duplicate parent, the answer is `needs_verification` with no value.

## Sample domains

| Domain | Files | Shows |
|---|---|---|
| `saas_billing` | `accounts.csv`, `invoices.csv`, hidden `billing_notes.csv` | CSV, one-to-many, a hidden asset, instruction-like text and a synthetic secret inside data |
| `field_service` | `work_orders.csv`, `parts_used.parquet` (generated from CSV), optional `field.duckdb` with `technicians` | Parquet and DuckDB sources, a two-line order, instruction-like text in a note |

Create them with `mda demo prepare --domain <name> --out <new dir>`. All values are invented.

## Making your data work with the metric rules

* Money as integer minor units (cents). Decimal money columns are not valid measures; convert them in the source before import. This is a kernel limit.
* Keys that identify a row must be unique and non-null. Child keys must exist in the parent, or the metric is withheld. Run `mda explore report` first: it shows duplicate, null and orphan counts before you write definitions.
* Text filter literals use `[A-Za-z0-9_-]{1,64}`.
