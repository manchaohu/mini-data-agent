"""Scope allowlist and DuckDB SQL gate.

SQLGlot parses exactly one statement. Only a non-recursive SELECT or UNION
whose nodes, functions, and resolved physical relations are on the allowlist
is serialized and returned. CTE names shadow physical tables only inside the
scope that defines them; a same-named physical table stays visible where the
CTE does not apply.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from mini_data_agent.contracts import SCHEMA_VERSION
from mini_data_agent.fixtures import POLICY_VERSION

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ASSET_ID = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
_SCOPE_ID = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")

_SYSTEM_SCHEMAS = frozenset({"information_schema", "pg_catalog", "pg_toast"})
_SYSTEM_TABLES = frozenset(
    {
        "sqlite_master",
        "sqlite_schema",
        "sqlite_temp_master",
        "duckdb_tables",
        "duckdb_views",
        "duckdb_columns",
        "duckdb_schemas",
        "duckdb_databases",
        "duckdb_settings",
        "duckdb_functions",
        "duckdb_extensions",
        "duckdb_secrets",
        "duckdb_types",
        "duckdb_indexes",
        "duckdb_constraints",
        "duckdb_dependencies",
        "duckdb_sequences",
        "duckdb_logs",
        "duckdb_log",
        "duckdb_memory",
        "pragma_table_info",
    }
)
_TABLE_FUNCTIONS = frozenset(
    {
        "read_csv",
        "read_csv_auto",
        "read_parquet",
        "read_json",
        "read_json_auto",
        "read_json_objects",
        "read_ndjson",
        "read_ndjson_auto",
        "read_text",
        "read_blob",
        "glob",
        "range",
        "generate_series",
        "parquet_scan",
        "csv_scan",
        "duckdb_tables",
        "duckdb_settings",
        "duckdb_functions",
        "pragma_table_info",
    }
)
_TABLE_FUNCTION_TYPES = frozenset({"readcsv", "readparquet", "generateseries"})
_ALLOWED_FUNCTIONS = frozenset(
    {
        "sum",
        "count",
        "avg",
        "min",
        "max",
        "lower",
        "upper",
        "trim",
        "length",
        "coalesce",
        "nullif",
        "abs",
        "round",
        "cast",
        "case",
        "if",
        "exists",
    }
)
_ALLOWED_NODES = frozenset(
    {
        exp.Select,
        exp.Union,
        exp.With,
        exp.CTE,
        exp.Subquery,
        exp.TableAlias,
        exp.From,
        exp.Join,
        exp.Where,
        exp.Group,
        exp.Having,
        exp.Order,
        exp.Ordered,
        exp.Limit,
        exp.Offset,
        exp.Table,
        exp.Identifier,
        exp.Column,
        exp.Star,
        exp.Alias,
        exp.Literal,
        exp.Boolean,
        exp.Null,
        exp.DataType,
        exp.Paren,
        exp.EQ,
        exp.NEQ,
        exp.GT,
        exp.GTE,
        exp.LT,
        exp.LTE,
        exp.Is,
        exp.In,
        exp.Between,
        exp.Like,
        exp.ILike,
        exp.And,
        exp.Or,
        exp.Not,
        exp.Neg,
        exp.Add,
        exp.Sub,
        exp.Mul,
        exp.Div,
        exp.DPipe,
        exp.Cast,
        exp.Case,
        exp.If,
        exp.Exists,
        exp.Count,
        exp.Sum,
        exp.Avg,
        exp.Min,
        exp.Max,
        exp.Lower,
        exp.Upper,
        exp.Trim,
        exp.Length,
        exp.Coalesce,
        exp.Nullif,
        exp.Abs,
        exp.Round,
        exp.Distinct,
    }
)
_JOIN_KINDS = frozenset({"INNER", "LEFT", "RIGHT", "FULL", "CROSS"})
_ALLOWED_DTYPES = frozenset(
    dtype
    for name in (
        "BIGINT",
        "INT",
        "SMALLINT",
        "TINYINT",
        "UBIGINT",
        "USMALLINT",
        "UTINYINT",
        "FLOAT",
        "DOUBLE",
        "DECIMAL",
        "VARCHAR",
        "TEXT",
        "CHAR",
        "BOOLEAN",
        "DATE",
        "TIMESTAMP",
        "TIMESTAMPTZ",
        "TIME",
    )
    if (dtype := getattr(exp.DataType.Type, name, None)) is not None
)


class PolicyDenied(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.safe_message = reason


@dataclass(frozen=True)
class ColumnSpec:
    name: str
    type_name: str


@dataclass(frozen=True)
class Asset:
    asset_id: str
    catalog: str
    schema: str
    name: str
    columns: tuple[ColumnSpec, ...]

    def column_names(self) -> tuple[str, ...]:
        return tuple(column.name for column in self.columns)


@dataclass(frozen=True)
class Scope:
    scope_id: str
    assets: tuple[Asset, ...]

    def find(self, asset_id: str) -> Asset | None:
        for asset in self.assets:
            if asset.asset_id == asset_id:
                return asset
        return None


@dataclass(frozen=True)
class Policy:
    policy_version: str
    catalog_name: str
    default_schema: str
    scopes: tuple[Scope, ...]

    def scope(self, scope_id: str) -> Scope:
        for item in self.scopes:
            if item.scope_id == scope_id:
                return item
        raise PolicyDenied("unknown_scope")


def _require_ident(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _IDENT.fullmatch(value):
        raise PolicyDenied("invalid_identifier")
    return value


def load_policy(payload: dict[str, Any]) -> Policy:
    allowed = {
        "schema_version",
        "policy_version",
        "catalog_name",
        "default_schema",
        "scopes",
    }
    if set(payload) - allowed:
        raise PolicyDenied("invalid_policy")
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise PolicyDenied("invalid_policy")
    if payload.get("policy_version") != POLICY_VERSION:
        raise PolicyDenied("invalid_policy")
    catalog_name = _require_ident(payload.get("catalog_name"), "catalog")
    default_schema = _require_ident(payload.get("default_schema"), "schema")
    raw_scopes = payload.get("scopes")
    if not isinstance(raw_scopes, list) or len(raw_scopes) != 1:
        raise PolicyDenied("invalid_policy")
    scopes: list[Scope] = []
    for raw_scope in raw_scopes:
        if not isinstance(raw_scope, dict):
            raise PolicyDenied("invalid_policy")
        scope_id = raw_scope.get("scope_id")
        if not isinstance(scope_id, str) or not _SCOPE_ID.fullmatch(scope_id):
            raise PolicyDenied("invalid_policy")
        raw_assets = raw_scope.get("assets")
        if not isinstance(raw_assets, list) or not raw_assets:
            raise PolicyDenied("invalid_policy")
        assets: list[Asset] = []
        for raw_asset in raw_assets:
            if not isinstance(raw_asset, dict):
                raise PolicyDenied("invalid_policy")
            columns_raw = raw_asset.get("columns")
            if not isinstance(columns_raw, list) or not columns_raw:
                raise PolicyDenied("invalid_policy")
            columns: list[ColumnSpec] = []
            seen: set[str] = set()
            for column in columns_raw:
                if not isinstance(column, dict):
                    raise PolicyDenied("invalid_policy")
                name = _require_ident(column.get("name"), "column")
                type_name = column.get("type")
                if not isinstance(type_name, str) or not type_name:
                    raise PolicyDenied("invalid_policy")
                if name in seen:
                    raise PolicyDenied("invalid_policy")
                seen.add(name)
                columns.append(ColumnSpec(name, type_name))
            asset_id = raw_asset.get("asset_id")
            if not isinstance(asset_id, str) or not _ASSET_ID.fullmatch(asset_id):
                raise PolicyDenied("invalid_policy")
            asset = Asset(
                asset_id=asset_id,
                catalog=_require_ident(raw_asset.get("catalog"), "catalog"),
                schema=_require_ident(raw_asset.get("schema"), "schema"),
                name=_require_ident(raw_asset.get("name"), "table"),
                columns=tuple(columns),
            )
            if asset.asset_id != f"{asset.schema}.{asset.name}":
                raise PolicyDenied("invalid_policy")
            if asset.catalog != catalog_name or asset.schema != default_schema:
                raise PolicyDenied("invalid_policy")
            assets.append(asset)
        scopes.append(Scope(scope_id, tuple(assets)))
    return Policy(POLICY_VERSION, catalog_name, default_schema, tuple(scopes))


def quote_ident(name: str) -> str:
    if not _IDENT.fullmatch(name):
        raise PolicyDenied("invalid_identifier")
    return '"' + name + '"'


def _parse_one(sql: str) -> exp.Expression:
    if not isinstance(sql, str) or not sql.strip():
        raise PolicyDenied("unsupported_syntax")
    if "\x00" in sql:
        raise PolicyDenied("unsupported_syntax")
    try:
        statements = sqlglot.parse(sql, read="duckdb")
    except Exception as exc:
        raise PolicyDenied("unsupported_syntax") from exc
    statements = [statement for statement in statements if statement is not None]
    if len(statements) != 1:
        raise PolicyDenied("multi_statement")
    return statements[0]


def _is_system_relation(schema: str | None, name: str) -> bool:
    if schema is not None and schema.lower() in _SYSTEM_SCHEMAS:
        return True
    lowered = name.lower()
    if lowered in _SYSTEM_TABLES:
        return True
    return lowered.startswith(("duckdb_", "pragma_", "pg_"))


def _ident_matches(ident: exp.Identifier | None, expected: str, *, absent_ok: bool) -> bool:
    if ident is None:
        return absent_ok
    if ident.args.get("quoted"):
        return ident.this == expected
    return ident.this.lower() == expected.lower()


def _as_identifier(node: exp.Expression | None) -> exp.Identifier | None:
    if node is None:
        return None
    if isinstance(node, exp.Identifier):
        return node
    raise PolicyDenied("unsupported_syntax")


def _function_problem(node: exp.Func) -> str | None:
    sql_name = node.sql_name().lower()
    class_name = type(node).__name__.lower()
    if (
        sql_name in _TABLE_FUNCTIONS
        or class_name in _TABLE_FUNCTION_TYPES
        or sql_name.startswith(("duckdb_", "pragma_", "read_"))
    ):
        return "table_function"
    if sql_name not in _ALLOWED_FUNCTIONS:
        return "unknown_function"
    return None


def _validate_tree(expression: exp.Expression) -> None:
    if not isinstance(expression, (exp.Select, exp.Union)):
        raise PolicyDenied("unsupported_syntax")
    for with_node in expression.find_all(exp.With):
        if with_node.args.get("recursive"):
            raise PolicyDenied("recursive_cte")
    for table in expression.find_all(exp.Table):
        if not isinstance(table.this, exp.Identifier):
            raise PolicyDenied("table_function")
    for node in expression.walk():
        if isinstance(node, exp.Func):
            problem = _function_problem(node)
            if problem is not None:
                raise PolicyDenied(problem)
    for node in expression.walk():
        if type(node) not in _ALLOWED_NODES:
            raise PolicyDenied("unsupported_syntax")
    for star in expression.find_all(exp.Star):
        if star.args.get("replace") or star.args.get("except_"):
            raise PolicyDenied("unsupported_syntax")
    for join in expression.find_all(exp.Join):
        if join.args.get("method"):
            raise PolicyDenied("unsupported_syntax")
        kind = join.args.get("kind")
        side = join.args.get("side")
        if kind is not None and str(kind).upper() not in _JOIN_KINDS:
            raise PolicyDenied("unsupported_syntax")
        if side is not None and str(side).upper() not in _JOIN_KINDS:
            raise PolicyDenied("unsupported_syntax")
    for data_type in expression.find_all(exp.DataType):
        if data_type.this not in _ALLOWED_DTYPES:
            raise PolicyDenied("unsupported_syntax")
    for select in expression.find_all(exp.Select):
        if select.args.get("into") or select.args.get("hints"):
            raise PolicyDenied("unsupported_syntax")


def _cte_names(scope: Any) -> set[str]:
    sources = scope.cte_sources
    if isinstance(sources, dict):
        return {str(name) for name in sources}
    return {str(name) for name in sources}


def _is_cte_reference(ident: exp.Identifier, schema: exp.Identifier | None, catalog: exp.Identifier | None, names: set[str]) -> bool:
    if schema is not None or catalog is not None:
        return False
    if ident.args.get("quoted"):
        return ident.this in names
    return ident.this.lower() in {name.lower() for name in names}


def _relation_allowed(
    scope: Scope,
    *,
    name: exp.Identifier,
    schema: exp.Identifier | None,
    catalog: exp.Identifier | None,
    default_schema: str,
) -> bool:
    for asset in scope.assets:
        if not _ident_matches(name, asset.name, absent_ok=False):
            continue
        if schema is None:
            schema_ok = asset.schema.lower() == default_schema.lower()
        else:
            schema_ok = _ident_matches(schema, asset.schema, absent_ok=False)
        if not schema_ok:
            continue
        if not _ident_matches(catalog, asset.catalog, absent_ok=True):
            continue
        return True
    return False


def _resolve_relations(expression: exp.Expression, policy: Policy, scope: Scope) -> None:
    try:
        scopes = list(traverse_scope(expression))
    except Exception as exc:
        raise PolicyDenied("unsupported_syntax") from exc
    for item in scopes:
        cte_names = _cte_names(item)
        for table in item.tables:
            ident = table.this
            if not isinstance(ident, exp.Identifier):
                raise PolicyDenied("table_function")
            if not isinstance(ident.this, str) or not _IDENT.fullmatch(ident.this):
                raise PolicyDenied("invalid_identifier")
            schema = _as_identifier(table.args.get("db"))
            catalog = _as_identifier(table.args.get("catalog"))
            if schema is not None and not _IDENT.fullmatch(schema.this):
                raise PolicyDenied("invalid_identifier")
            if catalog is not None and not _IDENT.fullmatch(catalog.this):
                raise PolicyDenied("invalid_identifier")
            if _is_cte_reference(ident, schema, catalog, cte_names):
                continue
            schema_name = None if schema is None else schema.this
            if _is_system_relation(schema_name, ident.this):
                raise PolicyDenied("system_relation")
            if not _relation_allowed(
                scope,
                name=ident,
                schema=schema,
                catalog=catalog,
                default_schema=policy.default_schema,
            ):
                raise PolicyDenied("relation_not_allowed")


def authorize_sql(policy: Policy, scope: Scope, sql: str) -> str:
    expression = _parse_one(sql)
    _validate_tree(expression)
    _resolve_relations(expression, policy, scope)
    normalized = expression.sql(dialect="duckdb", comments=False).strip()
    if not normalized:
        raise PolicyDenied("unsupported_syntax")
    confirmed = _parse_one(normalized)
    _validate_tree(confirmed)
    _resolve_relations(confirmed, policy, scope)
    stable = confirmed.sql(dialect="duckdb", comments=False).strip()
    if stable != normalized:
        raise PolicyDenied("unsupported_syntax")
    return normalized
