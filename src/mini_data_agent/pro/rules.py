"""Operator-confirmed quality rules: strict model and SQL builders (MDA-02 B).

A rule set is operator JSON. Nothing in it is trusted: every key is on a per-type
allowlist, every identifier must be an asset or column of the bound scope, every literal
is restricted to a small safe alphabet, and SQL is built only from those validated parts.
A draft (``status: draft``) or a model proposal is a different object and is refused here.

The SQL builders avoid ``AND``/``OR`` on purpose: the kernel gate rejects them (known
limitation G1) and this stage does not change the gate. Combined conditions use nested
derived tables and ``CASE`` branches instead.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from mini_data_agent.contracts import canonical_hash
from mini_data_agent.policy import Asset, Scope

SCHEMA = "mda.quality.1"
STATUS_CONFIRMED = "confirmed"
MAX_RULES = 40
MAX_VALUES = 50
MAX_SAMPLE_COLUMNS = 4

_ID = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_VALUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.:/@+-]{0,63}$")
_TEXT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.,:;/()+%'-]{0,299}$")

RULE_TYPES = ("not_null", "unique", "value_set", "range", "not_blank", "cross_field", "referential", "row_count")
OPS = (">", ">=", "<", "<=", "=", "!=")
_COMMON = {"rule_id", "type", "asset", "severity", "description", "max_failed_rows", "sample_columns"}
_FIELDS = {
    "not_null": {"column"},
    "unique": {"columns"},
    "value_set": {"column", "values"},
    "range": {"column", "min", "max"},
    "not_blank": {"column"},
    "cross_field": {"left", "op", "right"},
    "referential": {"column", "ref_asset", "ref_column"},
    "row_count": {"min", "max"},
}
_REQUIRED = {
    "not_null": {"column"},
    "unique": {"columns"},
    "value_set": {"column", "values"},
    "range": {"column"},
    "not_blank": {"column"},
    "cross_field": {"left", "op", "right"},
    "referential": {"column", "ref_asset", "ref_column"},
    "row_count": set(),
}
_DOC_FIELDS = {"schema", "ruleset_id", "version", "scope_id", "status", "description", "rules", "provenance", "source_draft"}


class RuleError(Exception):
    """The rule set is refused. ``code`` is stable and the message carries no data."""

    def __init__(self, code: str, message: str | None = None) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code


def family(type_name: str) -> str:
    upper = type_name.upper().split("(")[0].strip()
    if upper in {"BIGINT", "INTEGER", "INT", "SMALLINT", "TINYINT", "HUGEINT", "UBIGINT", "UINTEGER", "USMALLINT", "UTINYINT"}:
        return "integer"
    if upper in {"DOUBLE", "FLOAT", "REAL", "DECIMAL", "NUMERIC"}:
        return "number"
    if upper in {"DATE"}:
        return "date"
    if upper.startswith("TIMESTAMP"):
        return "timestamp"
    if upper in {"VARCHAR", "TEXT", "CHAR", "STRING", "BPCHAR"}:
        return "text"
    if upper == "BOOLEAN":
        return "boolean"
    return "other"


def comparable(left: str, right: str) -> bool:
    numeric = {"integer", "number"}
    temporal = {"date", "timestamp"}
    if left in numeric and right in numeric:
        return True
    if left in temporal and right in temporal:
        return True
    return left == right and left in {"text", "boolean"}


@dataclass(frozen=True)
class Rule:
    rule_id: str
    type: str
    asset: str
    params: dict[str, Any]
    severity: str = "error"
    description: str = ""
    max_failed_rows: int = 0
    sample_columns: tuple[str, ...] = ()

    def columns(self) -> tuple[str, ...]:
        """Columns of ``asset`` the rule reads (the referenced parent column is not included)."""

        p = self.params
        if self.type in ("not_null", "value_set", "range", "not_blank", "referential"):
            return (p["column"],)
        if self.type == "unique":
            return tuple(p["columns"])
        if self.type == "cross_field":
            return (p["left"], p["right"])
        return ()

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"rule_id": self.rule_id, "type": self.type, "asset": self.asset, **self.params}
        out["severity"] = self.severity
        if self.description:
            out["description"] = self.description
        if self.max_failed_rows:
            out["max_failed_rows"] = self.max_failed_rows
        if self.sample_columns:
            out["sample_columns"] = list(self.sample_columns)
        return out


@dataclass(frozen=True)
class RuleSet:
    ruleset_id: str
    version: str
    scope_id: str
    rules: tuple[Rule, ...]
    document: dict[str, Any]
    ruleset_hash: str
    column_types: dict[str, dict[str, str]] = field(default_factory=dict)  # asset -> column -> type name

    def assets(self) -> list[str]:
        seen: list[str] = []
        for rule in self.rules:
            if rule.asset not in seen:
                seen.append(rule.asset)
        return seen


def ruleset_hash(document: dict[str, Any]) -> str:
    return canonical_hash({key: value for key, value in document.items() if key != "content_hash"})


def parse_ruleset(document: Any, scope: Scope) -> RuleSet:
    if not isinstance(document, dict):
        raise RuleError("ruleset_malformed", "rule set must be a JSON object")
    if document.get("status") == "draft" or "draft_id" in document:
        raise RuleError("ruleset_not_confirmed", "a draft rule set cannot run; the operator must confirm it first")
    if set(document) - _DOC_FIELDS - {"content_hash"}:
        raise RuleError("ruleset_unknown_field", "rule set has an unknown field")
    if document.get("schema") != SCHEMA:
        raise RuleError("ruleset_schema", f"schema must be {SCHEMA}")
    if document.get("status") != STATUS_CONFIRMED:
        raise RuleError("ruleset_not_confirmed", "rule set status must be confirmed by the operator")
    ruleset_id = _id(document.get("ruleset_id"), "ruleset_id")
    version = document.get("version")
    if not isinstance(version, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", version):
        raise RuleError("ruleset_version", "version must be 1-32 characters [A-Za-z0-9_.-]")
    if document.get("scope_id") != scope.scope_id:
        raise RuleError("scope_mismatch", "rule set belongs to a different scope")
    provenance = document.get("provenance")
    if provenance is not None and provenance != {"authority": "operator"}:
        raise RuleError("ruleset_provenance", "provenance must be {\"authority\": \"operator\"}")
    raw_rules = document.get("rules")
    if not isinstance(raw_rules, list) or not raw_rules or len(raw_rules) > MAX_RULES:
        raise RuleError("ruleset_rules", f"rules must be a list of 1 to {MAX_RULES} objects")
    rules: list[Rule] = []
    seen: set[str] = set()
    for item in raw_rules:
        rule = _parse_rule(item, scope)
        if rule.rule_id in seen:
            raise RuleError("duplicate_rule_id", "two rules share one rule_id")
        seen.add(rule.rule_id)
        rules.append(rule)
    types: dict[str, dict[str, str]] = {}
    for asset in scope.assets:
        types[asset.asset_id] = {column.name: column.type_name for column in asset.columns}
    return RuleSet(ruleset_id, version, scope.scope_id, tuple(rules), document, ruleset_hash(document), types)


def _id(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise RuleError("invalid_identifier", f"{label} is not a valid identifier")
    return value


def _asset(scope: Scope, value: Any) -> Asset:
    if not isinstance(value, str):
        raise RuleError("unauthorized_asset", "asset must be an authorized asset id")
    found = scope.find(value)
    if found is None:
        raise RuleError("unauthorized_asset", "asset is not part of the authorized scope")
    return found


def _column(asset: Asset, value: Any) -> str:
    if not isinstance(value, str) or not _IDENT.fullmatch(value):
        raise RuleError("invalid_identifier", "column is not a valid identifier")
    if value not in asset.column_names():
        raise RuleError("unknown_column", "column is not an authorized column of the asset")
    return value


def _type_of(asset: Asset, column: str) -> str:
    for spec in asset.columns:
        if spec.name == column:
            return family(spec.type_name)
    raise RuleError("unknown_column", "column is not an authorized column of the asset")


def _number(value: Any, label: str) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or (isinstance(value, float) and not math.isfinite(value)):
        raise RuleError("invalid_literal", f"{label} must be a finite number")
    if abs(value) > 10**15:
        raise RuleError("invalid_literal", f"{label} is out of range")
    return value


def _parse_rule(item: Any, scope: Scope) -> Rule:
    if not isinstance(item, dict):
        raise RuleError("rule_malformed", "each rule must be an object")
    rule_type = item.get("type")
    if rule_type not in RULE_TYPES:
        raise RuleError("rule_type", "rule type is not supported")
    if set(item) - _COMMON - _FIELDS[rule_type]:
        raise RuleError("rule_unknown_field", "rule has an unknown field")
    if _REQUIRED[rule_type] - set(item):
        raise RuleError("rule_missing_field", "rule is missing a required field")
    rule_id = _id(item.get("rule_id"), "rule_id")
    asset = _asset(scope, item.get("asset"))
    severity = item.get("severity", "error")
    if severity not in ("error", "warn"):
        raise RuleError("rule_severity", "severity must be error or warn")
    description = item.get("description", "")
    if description != "" and (not isinstance(description, str) or not _TEXT.fullmatch(description)):
        raise RuleError("rule_description", "description uses unsupported characters")
    tolerance = item.get("max_failed_rows", 0)
    if type(tolerance) is not int or tolerance < 0 or tolerance > 1_000_000:
        raise RuleError("rule_tolerance", "max_failed_rows must be a non-negative integer")
    params: dict[str, Any] = {}
    if rule_type in ("not_null", "value_set", "range", "not_blank", "referential"):
        params["column"] = _column(asset, item.get("column"))
    col_family = _type_of(asset, params["column"]) if "column" in params else None
    if rule_type == "not_blank" and col_family != "text":
        raise RuleError("incompatible_type", "not_blank applies to text columns")
    if rule_type == "unique":
        columns = item.get("columns")
        if not isinstance(columns, list) or not 1 <= len(columns) <= 3 or len(set(map(str, columns))) != len(columns):
            raise RuleError("rule_columns", "unique needs 1 to 3 distinct columns")
        params["columns"] = [_column(asset, value) for value in columns]
    elif rule_type == "value_set":
        values = item.get("values")
        if not isinstance(values, list) or not 1 <= len(values) <= MAX_VALUES:
            raise RuleError("rule_values", f"values must be a list of 1 to {MAX_VALUES} items")
        checked: list[Any] = []
        for value in values:
            if col_family == "integer" and type(value) is int and abs(value) <= 10**15:
                checked.append(value)
            elif col_family == "text" and isinstance(value, str) and _VALUE.fullmatch(value):
                checked.append(value)
            else:
                raise RuleError("invalid_literal", "value is not allowed for this column type")
        if len(set(checked)) != len(checked):
            raise RuleError("rule_values", "values must be distinct")
        params["values"] = checked
    elif rule_type == "range":
        low, high = item.get("min"), item.get("max")
        if low is None and high is None:
            raise RuleError("rule_range", "range needs min, max or both")
        if col_family in ("integer", "number"):
            params["min"] = _number(low, "min") if low is not None else None
            params["max"] = _number(high, "max") if high is not None else None
        elif col_family == "date":
            for key, value in (("min", low), ("max", high)):
                if value is None:
                    params[key] = None
                    continue
                try:
                    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
                        raise ValueError
                except ValueError:
                    raise RuleError("invalid_literal", f"{key} must be an ISO date YYYY-MM-DD") from None
                params[key] = value
        else:
            raise RuleError("incompatible_type", "range applies to numeric and date columns")
        if params["min"] is not None and params["max"] is not None and params["min"] > params["max"]:
            raise RuleError("rule_range", "min is greater than max")
    elif rule_type == "cross_field":
        left = _column(asset, item.get("left"))
        right = _column(asset, item.get("right"))
        if left == right or item.get("op") not in OPS:
            raise RuleError("rule_cross_field", "cross_field needs two different columns and a supported operator")
        if not comparable(_type_of(asset, left), _type_of(asset, right)):
            raise RuleError("incompatible_type", "the two columns are not comparable")
        params.update(left=left, op=item["op"], right=right)
    elif rule_type == "referential":
        parent = _asset(scope, item.get("ref_asset"))
        if parent.asset_id == asset.asset_id:
            raise RuleError("rule_referential", "referential rules link two different assets")
        ref_column = _column(parent, item.get("ref_column"))
        if _type_of(parent, ref_column) != col_family or col_family not in ("integer", "text"):
            raise RuleError("incompatible_type", "referential columns must share an integer or text type")
        params.update(ref_asset=parent.asset_id, ref_column=ref_column)
    elif rule_type == "row_count":
        low, high = item.get("min", 0), item.get("max")
        if type(low) is not int or low < 0 or (high is not None and (type(high) is not int or high < low)):
            raise RuleError("rule_range", "row_count min/max must be integers with min <= max")
        params["min"], params["max"] = low, high
    samples = item.get("sample_columns", [])
    if not isinstance(samples, list) or len(samples) > MAX_SAMPLE_COLUMNS:
        raise RuleError("rule_samples", f"sample_columns is a list of at most {MAX_SAMPLE_COLUMNS} columns")
    sample_columns = tuple(_column(asset, value) for value in samples)
    return Rule(rule_id, rule_type, asset.asset_id, params, severity, description, tolerance, sample_columns)


# ---------------------------------------------------------------- SQL building


def q(name: str) -> str:
    if not _IDENT.fullmatch(name):
        raise RuleError("invalid_identifier", "identifier is not safe")
    return '"' + name + '"'


def table(asset_id: str) -> str:
    schema, _, name = asset_id.partition(".")
    return f"{q(schema)}.{q(name)}"


def literal(value: Any, kind: str) -> str:
    """A SQL literal for an already validated value. ``kind`` is the column family."""

    if value is None:
        raise RuleError("invalid_literal", "no value")
    if kind == "date":
        return f"CAST('{date.fromisoformat(str(value)).isoformat()}' AS DATE)"
    if isinstance(value, bool):
        raise RuleError("invalid_literal", "boolean literal")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(float(value))
    text = str(value)
    if not _VALUE.fullmatch(text):
        raise RuleError("invalid_literal", "text literal uses unsupported characters")
    return "'" + text.replace("'", "''") + "'"


def not_null_chain(source: str, columns: list[str]) -> str:
    """Nested derived tables that keep rows where every column is non-null (no AND)."""

    current = source
    for index, column in enumerate(columns):
        current = f"(SELECT * FROM {current} WHERE {q(column)} IS NOT NULL) AS nn{index}"
    return current


def violation_predicate(rule: Rule, kinds: dict[str, str]) -> str | None:
    """Predicate true exactly for a counted failure, null-safe (NULL means not counted)."""

    p = rule.params
    if rule.type == "not_null":
        return f"{q(p['column'])} IS NULL"
    if rule.type == "value_set":
        values = ", ".join(literal(v, kinds[p["column"]]) for v in p["values"])
        return f"{q(p['column'])} NOT IN ({values})"
    if rule.type == "range":
        kind = kinds[p["column"]]
        col = q(p["column"])
        low, high = p["min"], p["max"]
        if low is not None and high is not None:
            return f"NOT ({col} BETWEEN {literal(low, kind)} AND {literal(high, kind)})"
        if low is not None:
            return f"{col} < {literal(low, kind)}"
        return f"{col} > {literal(high, kind)}"
    if rule.type == "not_blank":
        return f"LENGTH(TRIM({q(p['column'])})) = 0"
    if rule.type == "cross_field":
        return f"NOT ({q(p['left'])} {p['op'] if p['op'] != '!=' else '<>'} {q(p['right'])})"
    return None


def satisfied_predicate(rule: Rule) -> str:
    p = rule.params
    return f"{q(p['left'])} {p['op'] if p['op'] != '!=' else '<>'} {q(p['right'])}"


def validate_rule_dict(item: Any, scope: Scope) -> dict[str, Any]:
    """Strictly validate one rule object against the scope and return its normalized form."""

    return _parse_rule(item, scope).as_dict()
