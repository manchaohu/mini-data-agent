"""Deterministic compiler for an approved additive metric.

The plan is built from checked identifiers and typed literals on a confirmed
model. Child measures are aggregated on the declared key before the parent
join, so a one-to-many refund cannot repeat a sale amount. The compiled text
still has to pass authorize_sql. This module does not open a database and it
does not read evaluation answers.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from mini_data_agent.policy import Scope, quote_ident
from mini_data_agent.semantic_model import (
    BASE_RULES,
    CHILD_RULES,
    SemanticError,
    SemanticModel,
    mandatory_rule_ids,
    metric_unit,
)

_LITERAL = __import__("re").compile(r"^[A-Za-z0-9_-]{1,64}$")


@dataclass(frozen=True)
class RuleSpec:
    rule_id: str
    column: str


@dataclass(frozen=True)
class CompiledPlan:
    metric_id: str
    version: str
    operation: str
    unit: str
    sql: str
    rules: tuple[RuleSpec, ...]
    relationship: bool


def compile_plan(model: SemanticModel, metric_id: str, version: str, scope: Scope) -> CompiledPlan:
    metric = model.metric(metric_id, version)
    if metric is None:
        raise SemanticError("unavailable")
    relationship = None
    if metric.get("relationship_ref"):
        relationship = model.relationships[metric["relationship_ref"]]
    parent = model.measures[metric["measure_refs"][0]]
    child = model.measures[metric["measure_refs"][1]] if relationship is not None else None
    rules = tuple(RuleSpec(rule_id, rule_id) for rule_id in mandatory_rule_ids(metric))
    sql = _sql(model, scope, metric, parent, child, relationship, rules)
    return CompiledPlan(
        metric_id=metric_id,
        version=version,
        operation=metric["operation"],
        unit=metric_unit(model, metric),
        sql=sql,
        rules=rules,
        relationship=relationship is not None,
    )


def compile_relationship_sql(
    *,
    left_schema: str,
    left_name: str,
    left_column: str,
    right_schema: str,
    right_name: str,
    right_column: str,
) -> str:
    left = f"{quote_ident(left_schema)}.{quote_ident(left_name)}"
    right = f"{quote_ident(right_schema)}.{quote_ident(right_name)}"
    left_key = quote_ident(left_column)
    right_key = quote_ident(right_column)
    key_name = quote_ident("k")
    return (
        "WITH left_keys AS ("
        f"SELECT DISTINCT {left_key} AS {key_name} FROM {left}"
        "), right_keys AS ("
        f"SELECT DISTINCT {right_key} AS {key_name} FROM {right}"
        ") SELECT "
        f"(SELECT COUNT(*) FROM {left}) AS {quote_ident('left_rows')}, "
        f"(SELECT COUNT(*) FROM {left} WHERE {left_key} IS NULL) AS {quote_ident('left_nulls')}, "
        f"(SELECT COUNT(DISTINCT {left_key}) FROM {left}) AS {quote_ident('left_distinct')}, "
        f"(SELECT COUNT({left_key}) - COUNT(DISTINCT {left_key}) FROM {left}) AS {quote_ident('left_duplicate_extra')}, "
        f"(SELECT COUNT(*) FROM {right}) AS {quote_ident('right_rows')}, "
        f"(SELECT COUNT(*) FROM {right} WHERE {right_key} IS NULL) AS {quote_ident('right_nulls')}, "
        f"(SELECT COUNT(DISTINCT {right_key}) FROM {right}) AS {quote_ident('right_distinct')}, "
        f"(SELECT COUNT({right_key}) - COUNT(DISTINCT {right_key}) FROM {right}) AS {quote_ident('right_duplicate_extra')}, "
        f"((SELECT COUNT(DISTINCT {right_key}) FROM {right}) - (SELECT COUNT(DISTINCT {_ident('r')}.{right_key}) "
        f"FROM {right} AS {_ident('r')} INNER JOIN {left} AS {_ident('l')} "
        f"ON {_ident('r')}.{right_key} = {_ident('l')}.{left_key})) AS {quote_ident('unmatched_right_keys')}, "
        f"((SELECT COUNT(DISTINCT {left_key}) FROM {left}) - (SELECT COUNT(DISTINCT {_ident('l')}.{left_key}) "
        f"FROM {left} AS {_ident('l')} INNER JOIN {right} AS {_ident('r')} "
        f"ON {_ident('l')}.{left_key} = {_ident('r')}.{right_key})) AS {quote_ident('unmatched_left_keys')}, "
        f"(SELECT COUNT(*) FROM left_keys INNER JOIN right_keys ON left_keys.{key_name} = right_keys.{key_name}) "
        f"AS {quote_ident('matched_keys')}, "
        f"((SELECT COUNT({_ident('r')}.{right_key}) FROM {right} AS {_ident('r')} INNER JOIN left_keys "
        f"ON {_ident('r')}.{right_key} = left_keys.{key_name}) - "
        f"(SELECT COUNT(DISTINCT {_ident('r')}.{right_key}) FROM {right} AS {_ident('r')} INNER JOIN left_keys "
        f"ON {_ident('r')}.{right_key} = left_keys.{key_name})) AS {quote_ident('matched_right_duplicate_extra')}, "
        f"((SELECT COUNT({_ident('l')}.{left_key}) FROM {left} AS {_ident('l')} INNER JOIN right_keys "
        f"ON {_ident('l')}.{left_key} = right_keys.{key_name}) - "
        f"(SELECT COUNT(DISTINCT {_ident('l')}.{left_key}) FROM {left} AS {_ident('l')} INNER JOIN right_keys "
        f"ON {_ident('l')}.{left_key} = right_keys.{key_name})) AS {quote_ident('matched_left_duplicate_extra')}"
    )


def interpret_metric_row(
    plan: CompiledPlan,
    row: dict[str, Any],
    *,
    config_hash: str,
    plan_hash: str,
    truncated: bool,
) -> dict[str, Any]:
    verdicts: list[dict[str, Any]] = []
    certified = not truncated
    for rule in plan.rules:
        observed = exact_int(row.get(rule.column))
        if observed is None:
            certified = False
            verdicts.append({"rule_id": rule.rule_id, "status": "missing", "observed": None})
            continue
        status = "pass" if observed == 0 else "fail"
        if status != "pass":
            certified = False
        verdicts.append({"rule_id": rule.rule_id, "status": status, "observed": observed})
    base = exact_int(row.get("base_value"))
    child = exact_int(row.get("child_value"))
    reported = exact_int(row.get("metric_value"))
    arithmetic = base is not None and child is not None and reported is not None
    if plan.operation == "difference":
        arithmetic = arithmetic and reported == base - child
    elif plan.relationship:
        arithmetic = arithmetic and reported == child
    else:
        arithmetic = arithmetic and reported == base and child == 0
    if not arithmetic:
        certified = False
    expected = {rule.rule_id for rule in plan.rules}
    if plan.relationship:
        expected_rules = set(BASE_RULES + CHILD_RULES)
    else:
        expected_rules = set(BASE_RULES)
    if {item["rule_id"] for item in verdicts} != expected or expected != expected_rules:
        certified = False
    value = reported if certified else None
    components = (
        {"base": base, "child": child, "reported": reported}
        if certified
        else {"base": None, "child": None, "reported": None}
    )
    return {
        "kind": "metric_result",
        "metric_id": plan.metric_id,
        "version": plan.version,
        "config_hash": config_hash,
        "plan_hash": plan_hash,
        "unit": plan.unit,
        "certified": certified,
        "value": value,
        "components": components,
        "rule_verdicts": verdicts,
        "coverage": {"time_scope": "snapshot", "rule_count": len(verdicts)},
        "returned_rows": 1,
        "truncated": truncated,
    }


def exact_int(value: Any) -> int | None:
    """Accept an integer or the worker's canonical integer text.

    Floats and fractional decimals are rejected. They are not coerced.
    """

    if isinstance(value, bool) or value is None:
        return None
    if type(value) is int:
        return value
    if not isinstance(value, str) or not value:
        return None
    digits = value[1:] if value[0] == "-" else value
    if digits.isdigit():
        return int(value)
    return None


def _sql(
    model: SemanticModel,
    scope: Scope,
    metric: dict[str, Any],
    parent: dict[str, Any],
    child: dict[str, Any] | None,
    relationship: dict[str, Any] | None,
    rules: tuple[RuleSpec, ...],
) -> str:
    del rules
    parent_entity = model.entities[parent["entity_id"]]
    parent_asset = _asset(scope, parent_entity["asset_id"])
    parent_table = _table(parent_asset)
    parent_key = quote_ident(parent_entity["key_columns"][0])
    parent_amount = quote_ident(parent["column"])
    rule_sql = _rule_selects(model, scope, parent, child, relationship)
    if relationship is None or child is None:
        select_list = [
            _cast_sum(parent_amount, parent["filters"], parent_table, "base_value"),
            f"CAST(0 AS BIGINT) AS {quote_ident('child_value')}",
            _cast_sum(parent_amount, parent["filters"], parent_table, "metric_value"),
            *rule_sql,
        ]
        return "SELECT " + ", ".join(select_list)
    child_entity = model.entities[child["entity_id"]]
    child_asset = _asset(scope, child_entity["asset_id"])
    child_table = _table(child_asset)
    child_fk = quote_ident(relationship["right_key"])
    child_amount = quote_ident(child["column"])
    eligible_where = _where(parent["filters"], None)
    child_where = _where(child["filters"], "r")
    metric_expr = (
        f"CAST(COALESCE(SUM({quote_ident('amount_cents_value')}), 0) - "
        f"COALESCE(SUM({quote_ident('child_sum')}), 0) AS BIGINT)"
        if metric["operation"] == "difference"
        else f"CAST(COALESCE(SUM({quote_ident('child_sum')}), 0) AS BIGINT)"
    )
    select_list = [
        f"CAST(COALESCE(SUM({quote_ident('amount_cents_value')}), 0) AS BIGINT) AS {quote_ident('base_value')}",
        f"CAST(COALESCE(SUM({quote_ident('child_sum')}), 0) AS BIGINT) AS {quote_ident('child_value')}",
        f"{metric_expr} AS {quote_ident('metric_value')}",
        *rule_sql,
    ]
    return (
        "WITH eligible AS ("
        f"SELECT {parent_key} AS {quote_ident('line_key')}, {parent_amount} AS {quote_ident('amount_cents_value')} "
        f"FROM {parent_table}{eligible_where}"
        "), child_agg AS ("
        f"SELECT {_ident('r')}.{child_fk} AS {quote_ident('line_key')}, "
        f"SUM({_ident('r')}.{child_amount}) AS {quote_ident('child_sum')} "
        f"FROM {child_table} AS {_ident('r')} INNER JOIN eligible ON "
        f"{_ident('r')}.{child_fk} = eligible.{quote_ident('line_key')}"
        f"{child_where} GROUP BY {_ident('r')}.{child_fk}"
        "), joined AS ("
        f"SELECT eligible.{quote_ident('amount_cents_value')} AS {quote_ident('amount_cents_value')}, "
        f"COALESCE(child_agg.{quote_ident('child_sum')}, 0) AS {quote_ident('child_sum')} "
        "FROM eligible LEFT JOIN child_agg ON "
        f"eligible.{quote_ident('line_key')} = child_agg.{quote_ident('line_key')}"
        ") SELECT "
        + ", ".join(select_list)
        + " FROM joined"
    )


def _rule_selects(
    model: SemanticModel,
    scope: Scope,
    parent: dict[str, Any],
    child: dict[str, Any] | None,
    relationship: dict[str, Any] | None,
) -> list[str]:
    parent_entity = model.entities[parent["entity_id"]]
    parent_asset = _asset(scope, parent_entity["asset_id"])
    parent_table = _table(parent_asset)
    parent_key = quote_ident(parent_entity["key_columns"][0])
    parent_amount = quote_ident(parent["column"])
    selects = [
        (
            f"(SELECT COUNT({parent_key}) - COUNT(DISTINCT {parent_key}) FROM {parent_table}) "
            f"AS {quote_ident('duplicate_base_key')}"
        ),
        (
            f"(SELECT COUNT(*) FROM {parent_table} WHERE {parent_key} IS NULL) "
            f"AS {quote_ident('null_base_key')}"
        ),
        (
            f"(SELECT COUNT(*) FROM {parent_table} WHERE {parent_amount} IS NULL) "
            f"AS {quote_ident('null_base_amount')}"
        ),
    ]
    if relationship is None or child is None:
        return selects
    child_entity = model.entities[child["entity_id"]]
    child_asset = _asset(scope, child_entity["asset_id"])
    child_table = _table(child_asset)
    child_key = quote_ident(child_entity["key_columns"][0])
    child_fk = quote_ident(relationship["right_key"])
    child_amount = quote_ident(child["column"])
    if child_key == child_fk:
        null_key_sql = f"(SELECT COUNT(*) FROM {child_table} WHERE {child_key} IS NULL)"
    else:
        null_key_sql = (
            f"(SELECT COUNT(*) FROM {child_table} WHERE {child_key} IS NULL) + "
            f"(SELECT COUNT(*) FROM {child_table} WHERE {child_fk} IS NULL)"
        )
    child_filter = _where(child["filters"], None)
    matched_filter = _where(child["filters"], "c")
    selects.extend(
        [
            (
                f"(SELECT COUNT({child_key}) - COUNT(DISTINCT {child_key}) FROM {child_table}) "
                f"AS {quote_ident('duplicate_child_key')}"
            ),
            (
                f"{null_key_sql} AS {quote_ident('null_child_key')}"
            ),
            (
                f"(SELECT COUNT(*) FROM {child_table} WHERE {child_amount} IS NULL) "
                f"AS {quote_ident('null_child_amount')}"
            ),
            (
                f"((SELECT COUNT(*) FROM {child_table}{child_filter}) - "
                f"(SELECT COUNT(*) FROM {child_table} AS {_ident('c')} INNER JOIN {parent_table} AS {_ident('p')} "
                f"ON {_ident('c')}.{child_fk} = {_ident('p')}.{parent_key}{matched_filter})) "
                f"AS {quote_ident('orphan_child')}"
            ),
        ]
    )
    return selects


def _cast_sum(amount: str, filters: list[dict[str, Any]], table: str, alias: str) -> str:
    where = _where(filters, None)
    return (
        f"CAST(COALESCE((SELECT SUM({amount}) FROM {table}{where}), 0) AS BIGINT) "
        f"AS {quote_ident(alias)}"
    )


def _where(filters: list[dict[str, Any]], alias: str | None) -> str:
    if not filters:
        return ""
    parts = []
    for item in filters:
        column = quote_ident(str(item["column"]))
        if alias:
            column = f"{_ident(alias)}.{column}"
        parts.append(f"{column} = {_lit(item['value'])}")
    return " WHERE " + " AND ".join(parts)


def _lit(value: Any) -> str:
    if type(value) is int and not isinstance(value, bool) and value >= 0:
        return str(value)
    if isinstance(value, str) and _LITERAL.fullmatch(value):
        return "'" + value + "'"
    raise SemanticError("invalid_filter")


def _table(asset: Any) -> str:
    return f"{quote_ident(asset.schema)}.{quote_ident(asset.name)}"


def _asset(scope: Scope, asset_id: str) -> Any:
    asset = scope.find(asset_id)
    if asset is None:
        raise SemanticError("unauthorized_asset")
    return asset


def _ident(name: str) -> str:
    return quote_ident(name)
