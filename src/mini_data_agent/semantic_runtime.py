"""Gateway execution for the P3 semantic tools.

Every count and metric statement goes through the same authorize_sql and
worker path as execute_query. The model cannot pass SQL, a formula, or a
filesystem path. An uncertified result is stored without a business total.
"""

from __future__ import annotations

from typing import Any

from mini_data_agent.contracts import ContractError, ToolCall, ToolResult, canonical_hash
from mini_data_agent.evidence import fit_payload
from mini_data_agent.metric_compiler import (
    compile_plan,
    compile_relationship_sql,
    interpret_metric_row,
)
from mini_data_agent.policy import PolicyDenied
from mini_data_agent.semantic_model import SemanticError, type_family


def task_allows(kind: str | None, tool_name: str) -> bool:
    if tool_name == "compute_metric":
        return kind == "metric"
    if tool_name in {"inspect_relationship", "get_semantics"}:
        return kind in {"candidate", "metric"}
    return False


def execute_inspect(ctx: Any, call: ToolCall, arguments: dict[str, Any]) -> ToolResult:
    left = _require_asset(ctx, arguments["left_asset_id"])
    right = _require_asset(ctx, arguments["right_asset_id"])
    left_column = _require_column(left, arguments["left_column"])
    right_column = _require_column(right, arguments["right_column"])
    left_type = _column_type(left, left_column)
    right_type = _column_type(right, right_column)
    if type_family(left_type) != type_family(right_type) or type_family(left_type) == "other":
        raise ContractError("incompatible_type", "incompatible_type")
    sql = compile_relationship_sql(
        left_schema=left.schema,
        left_name=left.name,
        left_column=left_column,
        right_schema=right.schema,
        right_name=right.name,
        right_column=right_column,
    )
    normalized, data = _run_sql(ctx, sql)
    payload: dict[str, Any] = {
        "kind": "relationship_profile",
        "left_asset_id": left.asset_id,
        "left_column": left_column,
        "right_asset_id": right.asset_id,
        "right_column": right_column,
        "left_type": left_type,
        "right_type": right_type,
        "returned_rows": data.returned_rows,
        "truncated": data.truncated,
        "evidence_scope": "incomplete",
        "note": "Counts are exact aggregates. An observed match is not a confirmed relationship.",
    }
    if not data.truncated and data.returned_rows == 1:
        row = dict(zip(data.columns, data.rows[0]))
        for key in (
            "left_rows",
            "left_nulls",
            "left_distinct",
            "left_duplicate_extra",
            "right_rows",
            "right_nulls",
            "right_distinct",
            "right_duplicate_extra",
            "unmatched_right_keys",
            "unmatched_left_keys",
            "matched_keys",
            "matched_left_duplicate_extra",
            "matched_right_duplicate_extra",
        ):
            payload[key] = row.get(key)
        payload["evidence_scope"] = "full"
    return _store(ctx, call, normalized, payload, f"duckdb:{ctx.scope.scope_id}")


def execute_semantics(ctx: Any, call: ToolCall, arguments: dict[str, Any]) -> ToolResult:
    metric_id = arguments.get("metric_id")
    model = getattr(ctx, "semantic_model", None)
    if model is None:
        payload = {
            "kind": "semantic_catalog",
            "available": False,
            "status": "unavailable",
            "returned_rows": 1,
            "truncated": False,
        }
        if isinstance(metric_id, str):
            payload["metric_id"] = metric_id
    else:
        payload = model.public_catalog(metric_id if isinstance(metric_id, str) else None)
        payload["returned_rows"] = 1
        payload["truncated"] = False
        binding = payload.get("binding")
        if isinstance(binding, dict):
            binding["snapshot_id"] = ctx.snapshot_id
    return _store(ctx, call, "semantic:get_semantics", payload, "semantic-catalog")


def execute_metric(ctx: Any, call: ToolCall, arguments: dict[str, Any]) -> ToolResult:
    metric_id = arguments["metric_id"]
    version = arguments["version"]
    acceptance = ctx.task.acceptance
    model = getattr(ctx, "semantic_model", None)
    binding = getattr(ctx, "semantic_binding", None)
    if (
        acceptance.get("kind") != "metric"
        or acceptance.get("metric_id") != metric_id
        or acceptance.get("version") != version
        or model is None
        or binding is None
        or binding.snapshot_id != ctx.snapshot_id
    ):
        return _store(
            ctx,
            call,
            "semantic:compute_metric",
            _uncertified(metric_id, version, _availability(model, metric_id, version)),
            "semantic-catalog",
        )
    try:
        plan = compile_plan(model, metric_id, version, ctx.scope)
    except SemanticError:
        return _store(
            ctx,
            call,
            "semantic:compute_metric",
            _uncertified(metric_id, version, "unavailable"),
            "semantic-catalog",
        )
    normalized, data = _run_sql(ctx, plan.sql)
    plan_hash = canonical_hash(
        {
            "metric_id": metric_id,
            "version": version,
            "sql": normalized,
            "config_hash": binding.config_hash,
        }
    )
    if data.truncated or data.returned_rows != 1:
        payload = _uncertified(metric_id, version, "needs_verification")
        payload["plan_hash"] = plan_hash
        payload["config_hash"] = binding.config_hash
        payload["unit"] = plan.unit
        payload["truncated"] = True
        return _store(ctx, call, normalized, payload, f"duckdb:{ctx.scope.scope_id}")
    row = dict(zip(data.columns, data.rows[0]))
    payload = interpret_metric_row(
        plan,
        row,
        config_hash=binding.config_hash,
        plan_hash=plan_hash,
        truncated=False,
    )
    if payload.get("certified") is not True:
        payload["status"] = "needs_verification"
    return _store(ctx, call, normalized, payload, f"duckdb:{ctx.scope.scope_id}")


def _availability(model: Any, metric_id: str, version: str) -> str:
    if model is None:
        return "unavailable"
    if model.metric(metric_id, version) is not None:
        return "stale_version"
    if any(found_id == metric_id for found_id, _found_version in model.metrics):
        return "stale_version"
    return "unavailable"


def _uncertified(metric_id: str, version: str, status: str) -> dict[str, Any]:
    return {
        "kind": "metric_result",
        "metric_id": metric_id,
        "version": version,
        "certified": False,
        "value": None,
        "status": status,
        "rule_verdicts": [],
        "components": {"base": None, "child": None, "reported": None},
        "coverage": {"time_scope": "snapshot", "rule_count": 0},
        "returned_rows": 1,
        "truncated": False,
    }


def _require_asset(ctx: Any, asset_id: Any) -> Any:
    if not isinstance(asset_id, str) or not asset_id:
        raise ContractError("malformed_arguments", "malformed_arguments")
    asset = ctx.scope.find(asset_id)
    if asset is None:
        raise PolicyDenied("unknown_asset")
    return asset


def _require_column(asset: Any, column: Any) -> str:
    if not isinstance(column, str) or column not in asset.column_names():
        if not isinstance(column, str) or not column:
            raise ContractError("malformed_arguments", "malformed_arguments")
        raise PolicyDenied("unknown_column")
    return column


def _column_type(asset: Any, column: str) -> str:
    for spec in asset.columns:
        if spec.name == column:
            return spec.type_name
    raise PolicyDenied("unknown_column")


def _run_sql(ctx: Any, sql: str) -> tuple[str, Any]:
    from mini_data_agent.tools import _run_sql as run_sql

    return run_sql(ctx, sql)


def _store(ctx: Any, call: ToolCall, statement: str, payload: dict[str, Any], source_ref: str) -> ToolResult:
    fitted = fit_payload(payload, ctx.task.budget.max_output_bytes, shrink_keys=("rule_verdicts", "metrics"))
    if fitted.get("truncated") is True and fitted.get("kind") == "metric_result":
        fitted["certified"] = False
        fitted["value"] = None
    evidence = ctx.evidence.write(
        task_id=ctx.task.task_id,
        call_id=call.call_id,
        snapshot_id=ctx.snapshot_id,
        source_ref=source_ref,
        statement=statement,
        payload=fitted,
        truncated=bool(fitted.get("truncated")),
        max_output_bytes=ctx.task.budget.max_output_bytes,
    )
    return ToolResult(call.call_id, "ok", evidence_id=evidence.evidence_id)
