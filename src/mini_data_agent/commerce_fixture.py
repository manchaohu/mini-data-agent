"""Synthetic commerce workspaces for the P3 semantic slice.

The operator command seeds sale lines and refund events. The manifest stores
the snapshot and the dataset id. It does not store expected totals. Metric
contracts are operator files, not part of this seed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from mini_data_agent.contracts import SCHEMA_VERSION, sha256_file
from mini_data_agent.fixtures import (
    POLICY_VERSION,
    FixtureError,
    _atomic_json,
    staged_database,
    workspace_file,
    workspace_lock,
)

DATABASE_FILENAME = "fixture.duckdb"
MANIFEST_FILENAME = "manifest.json"
POLICY_FILENAME = "policy.json"
SCOPE_ID = "scope-commerce"

_HIDDEN_NOTE = "password=synthetic-commerce-secret"

_SALE = (
    ("line_id", "INTEGER"),
    ("state", "VARCHAR"),
    ("amount_cents", "BIGINT"),
)
_REFUND = (
    ("refund_id", "INTEGER"),
    ("line_id", "INTEGER"),
    ("state", "VARCHAR"),
    ("refund_cents", "BIGINT"),
)
_AMOUNT_ONLY = (
    ("line_id", "INTEGER"),
    ("amount_cents", "BIGINT"),
)
_LABEL = (
    ("label_id", "INTEGER"),
    ("note", "VARCHAR"),
)


def _data() -> dict[str, dict[str, Any]]:
    return {
        "commerce": {
            "fixture_version": "p3.commerce",
            "assets": (
                {
                    "name": "sale_lines",
                    "columns": _SALE,
                    "rows": (
                        (1, "paid", 1000),
                        (2, "paid", 1500),
                        (3, "paid", 1000),
                        (4, "cancelled", 900),
                    ),
                },
                {
                    "name": "refund_events",
                    "columns": _REFUND,
                    "rows": (
                        (1, 1, "settled", 200),
                        (2, 1, "settled", 150),
                        (3, 3, "pending", 80),
                        (4, 4, "settled", 400),
                    ),
                },
            ),
        },
        "commerce-empty": {
            "fixture_version": "p3.commerce-empty",
            "assets": (
                {
                    "name": "sale_lines",
                    "columns": _SALE,
                    "rows": ((1, "cancelled", 500), (2, "cancelled", 700)),
                },
                {"name": "refund_events", "columns": _REFUND, "rows": ()},
            ),
        },
        "commerce-no-refund": {
            "fixture_version": "p3.commerce-no-refund",
            "assets": (
                {
                    "name": "sale_lines",
                    "columns": _SALE,
                    "rows": ((1, "paid", 1200), (2, "paid", 800), (3, "cancelled", 100)),
                },
                {
                    "name": "refund_events",
                    "columns": _REFUND,
                    "rows": ((1, 1, "pending", 50),),
                },
            ),
        },
        "commerce-alt": {
            "fixture_version": "p3.commerce-alt",
            "assets": (
                {
                    "name": "sale_lines",
                    "columns": _SALE,
                    "rows": ((1, "booked", 800), (2, "booked", 700), (3, "void", 50)),
                },
                {
                    "name": "refund_events",
                    "columns": _REFUND,
                    "rows": (
                        (1, 1, "closed", 100),
                        (2, 1, "closed", 50),
                        (3, 2, "open", 20),
                        (4, 3, "closed", 30),
                    ),
                },
            ),
        },
        "commerce-duplicate-sale": {
            "fixture_version": "p3.commerce-duplicate-sale",
            "assets": (
                {
                    "name": "sale_lines",
                    "columns": _SALE,
                    "rows": ((1, "paid", 1000), (1, "paid", 1000), (2, "paid", 500)),
                },
                {
                    "name": "refund_events",
                    "columns": _REFUND,
                    "rows": ((1, 1, "settled", 10),),
                },
            ),
        },
        "commerce-duplicate-refund": {
            "fixture_version": "p3.commerce-duplicate-refund",
            "assets": (
                {
                    "name": "sale_lines",
                    "columns": _SALE,
                    "rows": ((1, "paid", 1000),),
                },
                {
                    "name": "refund_events",
                    "columns": _REFUND,
                    "rows": ((1, 1, "settled", 10), (1, 1, "settled", 15)),
                },
            ),
        },
        "commerce-null-key": {
            "fixture_version": "p3.commerce-null-key",
            "assets": (
                {
                    "name": "sale_lines",
                    "columns": _SALE,
                    "rows": ((None, "paid", 1000), (2, "paid", 500)),
                },
                {"name": "refund_events", "columns": _REFUND, "rows": ()},
            ),
        },
        "commerce-null-amount": {
            "fixture_version": "p3.commerce-null-amount",
            "assets": (
                {
                    "name": "sale_lines",
                    "columns": _SALE,
                    "rows": ((1, "paid", None), (2, "paid", 500)),
                },
                {"name": "refund_events", "columns": _REFUND, "rows": ()},
            ),
        },
        "commerce-orphan-refund": {
            "fixture_version": "p3.commerce-orphan-refund",
            "assets": (
                {
                    "name": "sale_lines",
                    "columns": _SALE,
                    "rows": ((1, "paid", 1000),),
                },
                {
                    "name": "refund_events",
                    "columns": _REFUND,
                    "rows": ((1, 999, "settled", 40),),
                },
            ),
        },
        "commerce-null-refund": {
            "fixture_version": "p3.commerce-null-refund",
            "assets": (
                {
                    "name": "sale_lines",
                    "columns": _SALE,
                    "rows": ((1, "paid", 1000),),
                },
                {
                    "name": "refund_events",
                    "columns": _REFUND,
                    "rows": ((1, 1, "settled", None),),
                },
            ),
        },
        "commerce-disjoint": {
            "fixture_version": "p3.commerce-disjoint",
            "assets": (
                {
                    "name": "sale_lines",
                    "columns": _SALE,
                    "rows": ((1, "paid", 100), (2, "paid", 200)),
                },
                {
                    "name": "refund_events",
                    "columns": _REFUND,
                    "rows": ((1, 8, "settled", 10), (2, 9, "settled", 20)),
                },
            ),
        },
        "commerce-duplicate-unmatched": {
            "fixture_version": "p3.commerce-duplicate-unmatched",
            "assets": (
                {
                    "name": "sale_lines",
                    "columns": _SALE,
                    "rows": ((1, "paid", 100),),
                },
                {
                    "name": "refund_events",
                    "columns": _REFUND,
                    "rows": ((1, 9, "settled", 10), (2, 9, "settled", 15)),
                },
            ),
        },
        "commerce-null-child": {
            "fixture_version": "p3.commerce-null-child",
            "assets": (
                {
                    "name": "sale_lines",
                    "columns": _SALE,
                    "rows": ((1, "paid", 100),),
                },
                {
                    "name": "refund_events",
                    "columns": _REFUND,
                    "rows": ((1, None, "settled", 10),),
                },
            ),
        },
        "commerce-coverage": {
            "fixture_version": "p3.commerce-coverage",
            "assets": (
                {
                    "name": "amounts",
                    "columns": _AMOUNT_ONLY,
                    "rows": ((1, 10), (2, 20)),
                },
                {
                    "name": "labels",
                    "columns": _LABEL,
                    "rows": ((1, "alpha"), (2, "beta")),
                },
            ),
        },
    }


_DATASETS = _data()


def known_commerce_datasets() -> tuple[str, ...]:
    return tuple(_DATASETS)


def create_commerce_fixture(workspace: Path, dataset: str = "commerce") -> dict[str, Any]:
    spec = _DATASETS.get(dataset)
    if spec is None:
        raise FixtureError("unknown_dataset", "dataset is not available")
    import duckdb

    with workspace_lock(workspace) as root:
        database = workspace_file(root, DATABASE_FILENAME)
        if database.exists() and database.is_symlink():
            raise FixtureError("symlink_escape", "database path must not be a symlink")
        if database.exists():
            database.unlink()
        with staged_database(root) as staged:
            connection = duckdb.connect(str(staged))
            try:
                for asset in spec["assets"]:
                    _create_table(connection, asset)
                connection.execute("CREATE TABLE internal_margin(margin_id INTEGER, detail VARCHAR)")
                connection.execute(
                    "INSERT INTO internal_margin VALUES (1, ?)",
                    [_HIDDEN_NOTE],
                )
                catalog_name = connection.execute("SELECT current_database()").fetchone()[0]
                connection.execute("CHECKPOINT")
            finally:
                connection.close()
        if not isinstance(catalog_name, str) or not catalog_name:
            raise FixtureError("catalog_unavailable", "database catalog name is unavailable")
        digest = sha256_file(database)
        manifest = {
            "schema_version": SCHEMA_VERSION,
            "fixture_version": spec["fixture_version"],
            "policy_version": POLICY_VERSION,
            "database_file": DATABASE_FILENAME,
            "catalog_name": catalog_name,
            "snapshot_sha256": digest,
            "snapshot_id": f"snap-{digest}",
            "scope_id": SCOPE_ID,
            "dataset": dataset,
            "unauthorized_assets": ["internal_margin"],
        }
        _atomic_json(workspace_file(root, POLICY_FILENAME), _policy(catalog_name, spec))
        _atomic_json(workspace_file(root, MANIFEST_FILENAME), manifest)
        sealed = sha256_file(database)
        if sealed != digest:
            raise FixtureError("snapshot_unstable", "database file changed while sealing")
        return manifest


def _create_table(connection: Any, table: dict[str, Any]) -> None:
    columns = ", ".join(f"{name} {type_name}" for name, type_name in table["columns"])
    connection.execute(f"CREATE TABLE {table['name']}({columns})")
    if not table["rows"]:
        return
    placeholders = ", ".join("?" for _ in table["columns"])
    connection.executemany(
        f"INSERT INTO {table['name']} VALUES ({placeholders})",
        [tuple(row) for row in table["rows"]],
    )


def _policy(catalog_name: str, spec: dict[str, Any]) -> dict[str, Any]:
    assets = []
    for asset in spec["assets"]:
        assets.append(
            {
                "asset_id": f"main.{asset['name']}",
                "catalog": catalog_name,
                "schema": "main",
                "name": asset["name"],
                "columns": [
                    {"name": name, "type": type_name} for name, type_name in asset["columns"]
                ],
            }
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "policy_version": POLICY_VERSION,
        "catalog_name": catalog_name,
        "default_schema": "main",
        "scopes": [{"scope_id": SCOPE_ID, "assets": assets}],
    }
