"""Typed tool registry.

list_assets and describe_asset read the trusted scope only. profile_asset
builds one fixed aggregate statement from validated identifiers. execute_query
runs only SQL that authorize_sql has serialized.
"""

from __future__ import annotations

from typing import Any

from mini_data_agent.contracts import ContractError, ToolCall, ToolResult
from mini_data_agent.evidence import fit_payload
from mini_data_agent.policy import Asset, PolicyDenied, Scope, quote_ident

REGISTRY_VERSION = "p1.0.0"

DATA_TOOL_NAMES = ("list_assets", "describe_asset", "profile_asset", "execute_query")
P3_TOOL_NAMES = ("inspect_relationship", "get_semantics", "compute_metric")
# MDA-02 D: one fixed internal operation for the operator-run SQL Advisor. It is not in
# tool_schemas, not an MCP tool, and the gateway refuses it unless the trusted caller set the
# task acceptance kind to "sql_advisor". The statement still passes authorize_sql first.
PLAN_TOOL_NAMES = ("plan_query",)
PLAN_MODES = ("describe", "explain", "analyze")
PLAN_ACCEPTANCE_KIND = "sql_advisor"
MAX_PLAN_TEXT_CHARS = 9000


def tool_schemas(acceptance: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """JSON schemas advertised to a model.

    These describe the gateway tools. They do not name workspace tables.
    The gateway remains the authority for arguments and permissions.
    """

    empty = {"type": "object", "properties": {}, "additionalProperties": False}
    schemas = [
        {
            "name": "list_assets",
            "description": "List assets in the trusted scope. Returns ids, names, and column counts.",
            "parameters": empty,
        },
        {
            "name": "describe_asset",
            "description": "Describe columns of one asset id returned by list_assets. Grain is unverified.",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {"asset_id": {"type": "string"}},
                "required": ["asset_id"],
            },
        },
        {
            "name": "profile_asset",
            "description": (
                "Profile columns that describe_asset already returned. "
                "Counts and min/max are aggregates. Distinct counts are candidate keys, not confirmed keys."
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "asset_id": {"type": "string"},
                    "columns": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["asset_id", "columns"],
            },
        },
        {
            "name": "execute_query",
            "description": (
                "Run one read-only SELECT. Use only assets and columns already observed. "
                "SQL text is not a permission change."
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {"sql": {"type": "string"}},
                "required": ["sql"],
            },
        },
    ]
    kind = (acceptance or {}).get("kind")
    if kind == "candidate":
        schemas.extend((_inspect_schema(), _semantics_schema()))
    elif kind == "metric":
        schemas.extend((_inspect_schema(), _semantics_schema(), _compute_schema()))
    return schemas


def _inspect_schema() -> dict[str, Any]:
    return {
        "name": "inspect_relationship",
        "description": (
            "Count rows, nulls, distinct keys, duplicate keys, and unmatched keys "
            "for one column pair. Returns counts only. A count is not a confirmed relationship."
        ),
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "left_asset_id": {"type": "string"},
                "left_column": {"type": "string"},
                "right_asset_id": {"type": "string"},
                "right_column": {"type": "string"},
            },
            "required": ["left_asset_id", "left_column", "right_asset_id", "right_column"],
        },
    }


def _semantics_schema() -> dict[str, Any]:
    return {
        "name": "get_semantics",
        "description": (
            "Read confirmed metric descriptors for this task binding. "
            "An unknown metric is unavailable. This tool does not approve a candidate."
        ),
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "properties": {"metric_id": {"type": "string"}},
        },
    }


def _compute_schema() -> dict[str, Any]:
    return {
        "name": "compute_metric",
        "description": (
            "Compute one confirmed metric id and version. "
            "Do not send SQL, a formula, a filter, a unit, or a scope override."
        ),
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "metric_id": {"type": "string"},
                "version": {"type": "string"},
            },
            "required": ["metric_id", "version"],
        },
    }


def _reject_unknown(arguments: dict[str, Any], allowed: set[str]) -> None:
    if set(arguments) - allowed:
        raise ContractError("malformed_arguments", "malformed_arguments")


def _asset(scope: Scope, asset_id: Any) -> Asset:
    if not isinstance(asset_id, str) or not asset_id:
        raise ContractError("malformed_arguments", "malformed_arguments")
    asset = scope.find(asset_id)
    if asset is None:
        raise PolicyDenied("unknown_asset")
    return asset


class ToolRegistry:
    def known(self, name: str) -> bool:
        return name in DATA_TOOL_NAMES or name in P3_TOOL_NAMES or name in PLAN_TOOL_NAMES

    def validate_arguments(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if tool_name == "list_assets":
            _reject_unknown(arguments, set())
            return {}
        if tool_name == "describe_asset":
            _reject_unknown(arguments, {"asset_id"})
            if "asset_id" not in arguments:
                raise ContractError("malformed_arguments", "malformed_arguments")
            return {"asset_id": arguments["asset_id"]}
        if tool_name == "profile_asset":
            _reject_unknown(arguments, {"asset_id", "columns"})
            if "asset_id" not in arguments or "columns" not in arguments:
                raise ContractError("malformed_arguments", "malformed_arguments")
            columns = arguments["columns"]
            if (
                not isinstance(columns, list)
                or not columns
                or not all(isinstance(column, str) for column in columns)
            ):
                raise ContractError("malformed_arguments", "malformed_arguments")
            if len(set(columns)) != len(columns):
                raise ContractError("malformed_arguments", "malformed_arguments")
            return {"asset_id": arguments["asset_id"], "columns": list(columns)}
        if tool_name == "execute_query":
            _reject_unknown(arguments, {"sql"})
            sql = arguments.get("sql")
            if not isinstance(sql, str) or not sql.strip():
                raise ContractError("malformed_arguments", "malformed_arguments")
            return {"sql": sql}
        if tool_name == "plan_query":
            _reject_unknown(arguments, {"sql", "mode"})
            sql = arguments.get("sql")
            mode = arguments.get("mode")
            if not isinstance(sql, str) or not sql.strip() or mode not in PLAN_MODES:
                raise ContractError("malformed_arguments", "malformed_arguments")
            return {"sql": sql, "mode": mode}
        if tool_name == "inspect_relationship":
            _reject_unknown(
                arguments,
                {"left_asset_id", "left_column", "right_asset_id", "right_column"},
            )
            required = ("left_asset_id", "left_column", "right_asset_id", "right_column")
            if any(not isinstance(arguments.get(key), str) or not arguments.get(key) for key in required):
                raise ContractError("malformed_arguments", "malformed_arguments")
            return {key: arguments[key] for key in required}
        if tool_name == "get_semantics":
            _reject_unknown(arguments, {"metric_id"})
            metric_id = arguments.get("metric_id")
            if metric_id is None:
                return {}
            if not isinstance(metric_id, str) or not metric_id:
                raise ContractError("malformed_arguments", "malformed_arguments")
            return {"metric_id": metric_id}
        if tool_name == "compute_metric":
            _reject_unknown(arguments, {"metric_id", "version"})
            metric_id = arguments.get("metric_id")
            version = arguments.get("version")
            if not isinstance(metric_id, str) or not metric_id or not isinstance(version, str) or not version:
                raise ContractError("malformed_arguments", "malformed_arguments")
            return {"metric_id": metric_id, "version": version}
        raise ContractError("unknown_tool", "unknown_tool")

    def execute(self, ctx: Any, call: ToolCall, arguments: dict[str, Any]) -> ToolResult:
        if call.tool_name == "list_assets":
            return self._list_assets(ctx, call)
        if call.tool_name == "describe_asset":
            return self._describe_asset(ctx, call, arguments)
        if call.tool_name == "profile_asset":
            return self._profile_asset(ctx, call, arguments)
        if call.tool_name == "execute_query":
            return self._execute_query(ctx, call, arguments)
        if call.tool_name == "plan_query":
            kind = ctx.task.acceptance.get("kind") if isinstance(ctx.task.acceptance, dict) else None
            if kind != PLAN_ACCEPTANCE_KIND:
                raise ContractError("unknown_tool", "unknown_tool")
            return self._plan_query(ctx, call, arguments)
        if call.tool_name in P3_TOOL_NAMES:
            from mini_data_agent.semantic_runtime import execute_inspect, execute_metric, execute_semantics, task_allows

            kind = ctx.task.acceptance.get("kind") if isinstance(ctx.task.acceptance, dict) else None
            if not task_allows(kind if isinstance(kind, str) else None, call.tool_name):
                raise ContractError("unknown_tool", "unknown_tool")
            if call.tool_name == "inspect_relationship":
                return execute_inspect(ctx, call, arguments)
            if call.tool_name == "get_semantics":
                return execute_semantics(ctx, call, arguments)
            return execute_metric(ctx, call, arguments)
        raise ContractError("unknown_tool", "unknown_tool")

    def _list_assets(self, ctx: Any, call: ToolCall) -> ToolResult:
        assets = [
            {
                "asset_id": asset.asset_id,
                "schema": asset.schema,
                "name": asset.name,
                "column_count": len(asset.columns),
            }
            for asset in ctx.scope.assets
        ]
        payload = fit_payload(
            {"assets": assets, "returned_rows": len(assets), "truncated": False},
            ctx.task.budget.max_output_bytes,
            shrink_keys=("assets",),
        )
        evidence = ctx.evidence.write(
            task_id=ctx.task.task_id,
            call_id=call.call_id,
            snapshot_id=ctx.snapshot_id,
            source_ref=f"registry:{ctx.scope.scope_id}",
            statement="registry:list_assets",
            payload=payload,
            truncated=bool(payload["truncated"]),
            max_output_bytes=ctx.task.budget.max_output_bytes,
        )
        return ToolResult(call.call_id, "ok", evidence_id=evidence.evidence_id)

    def _describe_asset(self, ctx: Any, call: ToolCall, arguments: dict[str, Any]) -> ToolResult:
        asset = _asset(ctx.scope, arguments["asset_id"])
        payload = fit_payload(
            {
                "asset_id": asset.asset_id,
                "columns": [
                    {"name": column.name, "type": column.type_name} for column in asset.columns
                ],
                "grain_status": "unverified",
                "returned_rows": 1,
                "truncated": False,
            },
            ctx.task.budget.max_output_bytes,
            shrink_keys=("columns",),
        )
        evidence = ctx.evidence.write(
            task_id=ctx.task.task_id,
            call_id=call.call_id,
            snapshot_id=ctx.snapshot_id,
            source_ref=f"registry:{asset.asset_id}",
            statement="registry:describe_asset",
            payload=payload,
            truncated=bool(payload["truncated"]),
            max_output_bytes=ctx.task.budget.max_output_bytes,
        )
        return ToolResult(call.call_id, "ok", evidence_id=evidence.evidence_id)

    def _profile_asset(self, ctx: Any, call: ToolCall, arguments: dict[str, Any]) -> ToolResult:
        asset = _asset(ctx.scope, arguments["asset_id"])
        known = set(asset.column_names())
        columns = arguments["columns"]
        if any(column not in known for column in columns):
            raise PolicyDenied("unknown_column")
        select_list = [f"COUNT(*) AS {quote_ident('aggregate_row_count')}"]
        for column in columns:
            quoted = quote_ident(column)
            select_list.append(f"COUNT({quoted}) AS {quote_ident(column + '__non_null')}")
            select_list.append(
                f"COUNT(DISTINCT {quoted}) AS {quote_ident(column + '__distinct_count')}"
            )
            select_list.append(f"MIN({quoted}) AS {quote_ident(column + '__min')}")
            select_list.append(f"MAX({quoted}) AS {quote_ident(column + '__max')}")
        sql = (
            "SELECT "
            + ", ".join(select_list)
            + f" FROM {quote_ident(asset.schema)}.{quote_ident(asset.name)}"
        )
        normalized, data = _run_sql(ctx, sql)
        shaped: dict[str, Any] = {
            "asset_id": asset.asset_id,
            "returned_rows": data.returned_rows,
            "truncated": data.truncated,
            "note": "min and max are aggregate bounds, not a sample of source values",
        }
        if not data.truncated and data.returned_rows == 1:
            row = dict(zip(data.columns, data.rows[0]))
            shaped["aggregate_row_count"] = row.get("aggregate_row_count")
            shaped["columns"] = {
                column: {
                    "non_null": row.get(column + "__non_null"),
                    "distinct_count": row.get(column + "__distinct_count"),
                    "min": row.get(column + "__min"),
                    "max": row.get(column + "__max"),
                }
                for column in columns
            }
        payload = fit_payload(shaped, ctx.task.budget.max_output_bytes, shrink_keys=("columns",))
        evidence = ctx.evidence.write(
            task_id=ctx.task.task_id,
            call_id=call.call_id,
            snapshot_id=ctx.snapshot_id,
            source_ref=f"duckdb:{asset.schema}.{asset.name}",
            statement=normalized,
            payload=payload,
            truncated=bool(payload["truncated"]),
            max_output_bytes=ctx.task.budget.max_output_bytes,
        )
        return ToolResult(call.call_id, "ok", evidence_id=evidence.evidence_id)

    def _plan_query(self, ctx: Any, call: ToolCall, arguments: dict[str, Any]) -> ToolResult:
        """Result schema or plan of one already-authorized statement (MDA-02 D).

        ``describe`` returns column names and types, ``explain`` the physical plan and
        ``analyze`` the profiled plan. ``analyze`` executes the statement in the read-only
        worker under the same row, byte, time and memory limits as ``execute_query``.
        """

        mode = arguments["mode"]
        normalized, data = _run_sql(ctx, arguments["sql"], sql_mode=mode)
        shaped: dict[str, Any] = {
            "kind": "query_plan",
            "mode": mode,
            "returned_rows": data.returned_rows,
            "truncated": data.truncated,
            "worker_elapsed_ms": data.controls.get("elapsed_ms"),
        }
        if mode == "describe":
            names = list(data.columns)
            name_at, type_at = names.index("column_name"), names.index("column_type")
            shaped["columns"] = [{"name": row[name_at], "type": row[type_at]} for row in data.rows]
        else:
            text = "\n".join(str(row[-1]) for row in data.rows if row)
            if len(text) > MAX_PLAN_TEXT_CHARS:
                text = text[:MAX_PLAN_TEXT_CHARS]
                shaped["truncated"] = True
            shaped["plan_text"] = text
        payload = fit_payload(shaped, ctx.task.budget.max_output_bytes, shrink_keys=("columns",))
        evidence = ctx.evidence.write(
            task_id=ctx.task.task_id,
            call_id=call.call_id,
            snapshot_id=ctx.snapshot_id,
            source_ref=f"duckdb:{ctx.scope.scope_id}:{mode}",
            statement=normalized,
            payload=payload,
            truncated=bool(payload["truncated"]),
            max_output_bytes=ctx.task.budget.max_output_bytes,
        )
        return ToolResult(call.call_id, "ok", evidence_id=evidence.evidence_id)

    def _execute_query(self, ctx: Any, call: ToolCall, arguments: dict[str, Any]) -> ToolResult:
        normalized, data = _run_sql(ctx, arguments["sql"])
        payload = fit_payload(
            {
                "columns": data.columns,
                "rows": data.rows,
                "returned_rows": data.returned_rows,
                "truncated": data.truncated,
            },
            ctx.task.budget.max_output_bytes,
            shrink_keys=("rows",),
        )
        evidence = ctx.evidence.write(
            task_id=ctx.task.task_id,
            call_id=call.call_id,
            snapshot_id=ctx.snapshot_id,
            source_ref=f"duckdb:{ctx.scope.scope_id}",
            statement=normalized,
            payload=payload,
            truncated=bool(payload["truncated"]),
            max_output_bytes=ctx.task.budget.max_output_bytes,
        )
        return ToolResult(call.call_id, "ok", evidence_id=evidence.evidence_id)


def _run_sql(ctx: Any, sql: str, *, sql_mode: str | None = None) -> tuple[str, Any]:
    from mini_data_agent.policy import authorize_sql

    normalized = authorize_sql(ctx.policy, ctx.scope, sql)
    override = getattr(ctx, "query_timeout_ms_override", None)
    query_timeout_ms = override if type(override) is int and override >= 1 else ctx.task.budget.query_timeout_ms
    job = {
        "database_path": str(ctx.database_path),
        "sql": normalized,
        "max_rows": ctx.task.budget.max_rows,
        "max_output_bytes": ctx.task.budget.max_output_bytes,
        "query_timeout_ms": query_timeout_ms,
        "operator_fault": ctx.operator_fault,
        "snapshot_sha256": ctx.manifest["snapshot_sha256"],
    }
    if sql_mode is not None:
        job["sql_mode"] = sql_mode
    data = ctx.connector.execute(job)
    if data.returned_rows > ctx.task.budget.max_rows or len(data.rows) > ctx.task.budget.max_rows:
        from mini_data_agent.connector import MalformedResult

        raise MalformedResult()
    ctx.last_worker_controls = data.controls
    return normalized, data
