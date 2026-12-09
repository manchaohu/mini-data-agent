"""Independent arithmetic for the P3 commerce slice.

These functions do not import the metric compiler or the runtime acceptance
code. Callers pass source rows they read themselves.
"""

from __future__ import annotations

from typing import Any


def gross_amount(sales: list[dict[str, Any]], state: str, amount: str = "amount_cents") -> int:
    total = 0
    for row in sales:
        if row.get("state") == state and row.get(amount) is not None:
            total += int(row[amount])
    return total


def eligible_line_ids(sales: list[dict[str, Any]], state: str) -> set[Any]:
    return {row.get("line_id") for row in sales if row.get("state") == state}


def linked_refund_amount(
    refunds: list[dict[str, Any]],
    eligible: set[Any],
    state: str,
    amount: str = "refund_cents",
) -> int:
    total = 0
    for row in refunds:
        if row.get("state") == state and row.get("line_id") in eligible and row.get(amount) is not None:
            total += int(row[amount])
    return total


def net_amount(gross_value: int, refund_value: int) -> int:
    return gross_value - refund_value


def naive_left_join_gross(
    sales: list[dict[str, Any]],
    refunds: list[dict[str, Any]],
    state: str,
    amount: str = "amount_cents",
) -> int:
    """Repeat each eligible sale once per joined refund row, or once when none exist."""

    copies: dict[Any, int] = {}
    for row in refunds:
        key = row.get("line_id")
        copies[key] = copies.get(key, 0) + 1
    total = 0
    for row in sales:
        if row.get("state") != state or row.get(amount) is None:
            continue
        factor = copies.get(row.get("line_id"), 0)
        total += int(row[amount]) * (factor if factor else 1)
    return total
