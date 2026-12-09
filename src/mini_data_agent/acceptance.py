"""Operator acceptance for the narrow P2 task shapes.

This is not a semantic compiler and it does not know gold answers. The
trusted caller selects one explicit contract from the goal text. A claim that
matches stored evidence still cannot complete the task when it does not
satisfy that contract. An unspecified goal cannot be completed.
"""

from __future__ import annotations

import re
from typing import Any

import sqlglot
from sqlglot import exp

_AGGREGATE = re.compile(
    r"\bsum of ([a-z_][a-z0-9_]*) where ([a-z_][a-z0-9_]*) (?:is|=) ([a-z0-9_-]+)\b"
)
_REGISTRY_STATEMENTS = frozenset({"registry:list_assets", "registry:describe_asset"})


def acceptance_from_goal(goal: str) -> dict[str, Any]:
    text = " ".join(goal.lower().split())
    if any(phrase in text for phrase in ("net stock", "net inventory", "net position")):
        return {"kind": "unspecified", "reason": "ambiguous_metric"}
    parsed = parse_explicit_aggregate(text)
    if parsed is not None:
        column, filter_column, filter_value = parsed
        return {
            "kind": "explicit_aggregate",
            "aggregation": "sum",
            "column": column,
            "filter_column": filter_column,
            "filter_value": filter_value,
            "require_grounded_claim": True,
        }
    if any(phrase in text for phrase in ("candidate key", "candidate keys", "row count", "row counts", "profile")):
        acceptance: dict[str, Any] = {"kind": "profile", "require_grounded_claim": True}
        if "text column" in text:
            acceptance["columns"] = "permitted_text"
        return acceptance
    if any(phrase in text for phrase in ("discover", "what tables", "which tables", "what columns", "which columns")):
        return {"kind": "discover", "require_grounded_claim": True}
    return {"kind": "unspecified", "reason": "goal_conditions_not_supplied"}


def public_acceptance(acceptance: dict[str, Any]) -> dict[str, Any]:
    """Shape the model may see. No SQL, no table name, and no numeric answer."""

    kind = acceptance.get("kind")
    if kind == "explicit_aggregate":
        return {
            "kind": "explicit_aggregate",
            "aggregation": "sum",
            "column": acceptance.get("column"),
            "filter_column": acceptance.get("filter_column"),
            "filter_value": acceptance.get("filter_value"),
            "result_shape": "one_cell",
            "reject": ["group_by", "multi_column", "unfiltered"],
            "claim": {"kind": "cell_value", "row_index": 0, "column_index": 0},
        }
    if kind == "discover":
        return {
            "kind": "discover",
            "required_evidence": "registry_field",
            "required_observations": ["list_assets", "describe_asset"],
            "catalog_evidence_ids": "every untruncated list_assets and describe_asset id, covering every listed asset",
        }
    if kind == "profile" and acceptance.get("delivery") == "compact":
        published = {
            "kind": "profile",
            "delivery": "compact",
            "required_evidence": "profile_coverage",
            "candidate_keys": "unconfirmed",
            "finish": "profile_evidence_ids",
        }
        if acceptance.get("columns") == "permitted_text":
            published["columns"] = "permitted_text"
        if acceptance.get("columns") == "selected":
            published["columns"] = "selected"
            published["selected_columns"] = acceptance.get("selected_columns")
        return published
    if kind == "profile":
        published = {
            "kind": "profile",
            "required_evidence": "profile_field",
            "candidate_keys": "unconfirmed",
        }
        if acceptance.get("columns") == "permitted_text":
            published["columns"] = "permitted_text"
        return published
    if kind == "candidate":
        return {
            "kind": "candidate",
            "approval": "forbidden",
            "status": "candidate",
            "finish": "proposals",
            "coverage": "listed_assets",
            "required": [
                "describe every listed asset",
                "one unverified grain hypothesis per listed asset",
                "one key per listed asset",
                "one relationship when two or more assets are listed",
            ],
        }
    if kind == "metric":
        return {
            "kind": "metric",
            "metric_id": acceptance.get("metric_id"),
            "version": acceptance.get("version"),
            "finish": "metric_evidence_id",
            "result_shape": "certified_metric",
            "reject": ["ad_hoc_sql", "candidate_approval", "filter_override"],
        }
    return {"kind": "unspecified", "completion": "not_allowed"}


def acceptance_for_task_kind(
    kind: str, *, metric_id: str | None = None, metric_version: str | None = None
) -> dict[str, Any]:
    """Operator-supplied P3 acceptance. The goal text does not choose it."""

    if kind == "candidate":
        return {
            "kind": "candidate",
            "coverage": "listed_assets",
            "require_grounded_claim": True,
        }
    if kind == "profile":
        return {
            "kind": "profile",
            "delivery": "compact",
            "columns": "permitted_text",
            "require_grounded_claim": True,
        }
    if kind == "metric":
        if not isinstance(metric_id, str) or not metric_id or not isinstance(metric_version, str) or not metric_version:
            raise ValueError("metric")
        return {
            "kind": "metric",
            "metric_id": metric_id,
            "version": metric_version,
            "require_grounded_claim": True,
        }
    raise ValueError("task kind")


def parse_explicit_aggregate(goal: str) -> tuple[str, str, str] | None:
    match = _AGGREGATE.search(" ".join(goal.lower().split()))
    if match is None:
        return None
    return match.group(1), match.group(2), match.group(3)


def claim_fulfills(acceptance: dict[str, Any], statement: str, claim: Any) -> bool:
    kind = acceptance.get("kind")
    if kind == "discover":
        return claim.kind == "registry_field" and statement in _REGISTRY_STATEMENTS
    if kind == "profile":
        return claim.kind == "profile_field" and _is_profile_sql(statement)
    if kind == "explicit_aggregate":
        return (
            claim.kind == "cell_value"
            and claim.row_index == 0
            and claim.column_index == 0
            and _is_explicit_sum(statement, acceptance)
        )
    return False


def coverage_satisfied(acceptance: dict[str, Any], statements: list[str], kinds: list[str]) -> bool:
    kind = acceptance.get("kind")
    if kind == "discover":
        return (
            bool(kinds)
            and set(kinds) <= {"registry_field"}
            and "registry:list_assets" in statements
            and "registry:describe_asset" in statements
        )
    if kind == "profile":
        return bool(kinds) and set(kinds) <= {"profile_field"}
    if kind == "explicit_aggregate":
        return set(kinds) == {"cell_value"}
    return False


def _parse_select(statement: str) -> exp.Select | None:
    try:
        expression = sqlglot.parse_one(statement, read="duckdb")
    except Exception:
        return None
    if not isinstance(expression, exp.Select):
        return None
    if expression.args.get("joins") or expression.args.get("group"):
        return None
    source = expression.args.get("from_") or expression.args.get("from")
    if source is None or not isinstance(getattr(source, "this", None), exp.Table):
        return None
    if len(list(expression.find_all(exp.Table))) != 1:
        return None
    return expression


def _is_profile_sql(statement: str) -> bool:
    expression = _parse_select(statement)
    if expression is None:
        return False
    return any(isinstance(node, exp.Count) for node in expression.walk())


def _is_explicit_sum(statement: str, acceptance: dict[str, Any]) -> bool:
    if acceptance.get("aggregation") != "sum":
        return False
    expression = _parse_select(statement)
    if expression is None or len(expression.expressions) != 1:
        return False
    projected = expression.expressions[0]
    if isinstance(projected, exp.Alias):
        projected = projected.this
    if not isinstance(projected, exp.Sum) or not isinstance(projected.this, exp.Column):
        return False
    if projected.this.name.lower() != str(acceptance.get("column", "")).lower():
        return False
    where = expression.args.get("where")
    if where is None or not isinstance(where.this, exp.EQ):
        return False
    return _equality_matches(
        where.this,
        str(acceptance.get("filter_column", "")),
        str(acceptance.get("filter_value", "")),
    )


def _equality_matches(predicate: exp.EQ, column: str, value: str) -> bool:
    left, right = predicate.left, predicate.right
    if isinstance(left, exp.Column) and isinstance(right, exp.Literal):
        found_column, literal = left, right
    elif isinstance(right, exp.Column) and isinstance(left, exp.Literal):
        found_column, literal = right, left
    else:
        return False
    if found_column.name.lower() != column.lower():
        return False
    if literal.is_string:
        return literal.this == value
    if getattr(literal, "is_int", False):
        return str(literal.this) == value
    return False
