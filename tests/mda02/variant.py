"""Independent synthetic workspace for the MDA-02-R regressions (the reviewer-style variant).

The data is generated here from fixed formulas, not read from the domain generators, so every expected number in the
tests is computed from these rows directly (north/south orders, three refunds, a wide 'checks' table).
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from mini_data_agent.app.session import AppSession
from mini_data_agent.importer import ImportConfig, SourceSpec, import_workspace

SCOPE = "review-scope"


@dataclass
class Variant:
    root: Path
    workspace: Path
    orders: list[list]
    refunds: list[list]
    checks: list[list]

    def session(self, **budget) -> AppSession:
        return AppSession.open(self.workspace, budget={"max_rows": 1000, **budget})


def _csv(root: Path, name: str, fields: list[str], rows: list[list]) -> Path:
    path = root / f"{name}.csv"
    with path.open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(fields)
        writer.writerows(rows)
    return path


def build_variant(root: Path, *, pending_orders: tuple[int, ...] = ()) -> Variant:
    """``pending_orders``: order ids whose status is 'pending' instead of 'completed' (amount and refunds unchanged)."""

    root.mkdir(parents=True, exist_ok=True)
    orders: list[list] = []
    for i in range(28):
        day = date(2026, 3, 1) + timedelta(days=i)
        for region, amount, units in [("north", 1000 + 10 * (i % 7), 10), ("south", (500 if i < 14 else 250) + 5 * (i % 7), 5)]:
            orders.append([len(orders) + 1, str(day), str(day + timedelta(days=1)), 1, region, "completed", amount, units])
    for row in orders:
        if row[0] in pending_orders:
            row[5] = "pending"
    refunds = [[1, 1, "2026-03-03", 100, "damaged"], [2, 2, "2026-03-04", 50, "damaged"], [3, 30, "2026-03-18", 25, "late"]]
    checks = [[i + 1, i // 3, None if i % 11 == 0 else "ok", -1 if i % 13 == 0 else 2, 1, None if i % 17 == 0 else (999 if i % 19 == 0 else 1), "review-synthetic-hidden"] for i in range(1257)]
    paths = {
        "orders": _csv(root, "orders", ["order_id", "order_date", "ship_date", "customer_id", "region", "status", "amount_cents", "units"], orders),
        "refunds": _csv(root, "refunds", ["refund_id", "order_id", "refund_date", "refund_cents", "reason"], refunds),
        "customers": _csv(root, "customers", ["customer_id", "name"], [[1, "synthetic customer"]]),
        "checks": _csv(root, "checks", ["id", "dup", "flag", "x", "y", "fk", "secret_col"], checks),
        "internal_notes": _csv(root, "internal_notes", ["id", "note"], [[1, "hidden synthetic note"]]),
    }
    specs = tuple(
        SourceSpec(str(p), "csv", name, visibility="hidden" if name == "internal_notes" else "authorized", exclude_columns=("secret_col",) if name == "checks" else ())
        for name, p in paths.items()
    )
    ws = import_workspace(ImportConfig("review-variant", SCOPE, specs), root / "ws").workspace
    return Variant(root, ws, orders, refunds, checks)
