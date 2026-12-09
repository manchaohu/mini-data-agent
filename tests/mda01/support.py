"""MDA-01 test support. Independent of product permission helpers where it matters."""

from __future__ import annotations

import csv
import hashlib
import os
import stat
from pathlib import Path
from typing import Any

import duckdb

from mini_data_agent.app import demo
from mini_data_agent.app.workspace import install_semantic, read_document
from mini_data_agent.importer import ImportConfig, ImportLimits, SourceSpec, import_workspace, load_config_file


def write_csv(path: Path, header: list[str], rows: list[list[Any]]) -> Path:
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)
    return path


def sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def tree_state(root: Path) -> dict[str, tuple[int, int, str]]:
    """(mode, size, sha256) of every entry below root, by relative path."""

    state: dict[str, tuple[int, int, str]] = {}
    for path in sorted(Path(root).rglob("*")):
        info = os.lstat(path)
        digest = "" if stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) else sha256(path)
        state[str(path.relative_to(root))] = (stat.S_IMODE(info.st_mode), info.st_size, digest)
    return state


def csv_source(path: Path, asset: str, **kwargs: Any) -> SourceSpec:
    return SourceSpec(path=str(path), format="csv", asset=asset, **kwargs)


def config(sources: list[SourceSpec], scope: str = "scope-test", limits: ImportLimits | None = None) -> ImportConfig:
    return ImportConfig("test_dataset", scope, tuple(sources), limits or ImportLimits())


def prepared(tmp_path: Path, domain: str) -> Path:
    out = tmp_path / f"files_{domain}"
    if not out.exists():
        demo.prepare(domain, out)
    return out


def imported(tmp_path: Path, domain: str, *, with_semantic: bool = True, name: str | None = None, config_name: str | None = None) -> Path:
    """Import a shipped sample domain into a new workspace, optionally install its semantic document."""

    files = prepared(tmp_path, domain)
    cfg = config_name or ("import_with_duckdb.json" if domain == "field_service" else "import.json")
    report = import_workspace(load_config_file(files / cfg), tmp_path / (name or f"ws_{domain}"))
    if with_semantic:
        install_semantic(report.workspace, read_document(files / "semantic.json"))
    return report.workspace


def query(database: Path, sql: str, params: list[Any] | None = None) -> list[tuple]:
    con = duckdb.connect(str(database), read_only=True)
    try:
        return con.execute(sql, params or []).fetchall()
    finally:
        con.close()


def semantic_document(**override: Any) -> dict[str, Any]:
    """Minimal valid operator document over two assets (orders 1:N payments)."""

    document: dict[str, Any] = {
        "schema_version": "p3.semantic.1",
        "semantic_id": "t",
        "version": "1",
        "scope_id": "scope-test",
        "provenance": {"authority": "operator"},
        "entities": [
            {"entity_id": "order", "label": "Order", "asset_id": "main.orders", "grain": "one order", "key_columns": ["order_id"], "status": "confirmed", "evidence_refs": []},
            {"entity_id": "payment", "label": "Payment", "asset_id": "main.payments", "grain": "one payment", "key_columns": ["payment_id"], "status": "confirmed", "evidence_refs": []},
        ],
        "relationships": [
            {"relationship_id": "order_payments", "left_entity": "order", "right_entity": "payment", "left_key": "order_id", "right_key": "order_id", "cardinality": "one_to_many", "null_policy": "reject", "orphan_policy": "reject", "status": "confirmed", "evidence_refs": []}
        ],
        "measures": [
            {"measure_id": "order_total", "entity_id": "order", "column": "amount_cents", "unit": "cents", "aggregation": "sum", "null_policy": "reject", "filters": [{"column": "status", "op": "eq", "value": "completed"}], "status": "confirmed"},
            {"measure_id": "paid", "entity_id": "payment", "column": "amount_cents", "unit": "cents", "aggregation": "sum", "null_policy": "reject", "filters": [{"column": "state", "op": "eq", "value": "captured"}], "status": "confirmed"},
        ],
        "metrics": [
            {"metric_id": "completed_value", "version": "1", "label": "Completed value", "definition": "Sum of completed order amounts in cents.", "base_entity": "order", "measure_refs": ["order_total"], "operation": "sum", "time_scope": "snapshot", "status": "confirmed", "provenance": {"authority": "operator"}},
            {"metric_id": "outstanding", "version": "1", "label": "Outstanding", "definition": "Completed order value minus captured payments in cents.", "base_entity": "order", "measure_refs": ["order_total", "paid"], "operation": "difference", "relationship_ref": "order_payments", "time_scope": "snapshot", "status": "confirmed", "provenance": {"authority": "operator"}},
        ],
    }
    document.update(override)
    return document


def orders_payments(tmp_path: Path, orders: list[list[Any]], payments: list[list[Any]], name: str = "ws") -> Path:
    """Fresh workspace from two inline CSVs with the shapes used by the BI scenarios."""

    o = write_csv(tmp_path / f"{name}_orders.csv", ["order_id", "status", "amount_cents"], orders)
    p = write_csv(tmp_path / f"{name}_payments.csv", ["payment_id", "order_id", "state", "amount_cents"], payments)
    report = import_workspace(config([csv_source(o, "orders"), csv_source(p, "payments")]), tmp_path / name)
    return report.workspace


CLEAN_ORDERS = [[1, "completed", 5000], [2, "completed", 3000], [3, "completed", 2000], [4, "cancelled", 1500]]
CLEAN_PAYMENTS = [[1, 1, "captured", 2000], [2, 1, "captured", 1000], [3, 2, "captured", 3000], [4, 3, "pending", 500], [5, 4, "captured", 1500]]
