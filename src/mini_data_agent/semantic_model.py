"""Versioned business semantic model.

Confirmed documents are operator JSON. They are validated, hashed, and bound
to a scope and snapshot. A candidate proposal is a different object and cannot
be loaded as a confirmed model. This module does not call a model and it does
not execute SQL.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mini_data_agent.contracts import CanonicalError, canonical_hash, parse_json_strict, sha256_file
from mini_data_agent.fixtures import FixtureError, workspace_file
from mini_data_agent.policy import Scope

SEMANTIC_SCHEMA = "p3.semantic.1"
CONFIRMED = "confirmed"

_ID = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,79}$")
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_VERSION = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")
_UNIT = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_TEXT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.,:/+-]{0,299}$")
_LITERAL = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

INTEGER_TYPES = frozenset(
    {
        "INTEGER",
        "INT",
        "BIGINT",
        "SMALLINT",
        "TINYINT",
        "HUGEINT",
        "UINTEGER",
        "UBIGINT",
        "USMALLINT",
        "UTINYINT",
    }
)
TEXT_TYPES = frozenset({"VARCHAR", "TEXT", "CHAR", "STRING", "BPCHAR"})

_FORBIDDEN_KEYS = frozenset(
    {"sql", "formula", "expression", "path", "file", "database", "prompt", "gold"}
)
_MODEL_FIELDS = frozenset(
    {
        "schema_version",
        "semantic_id",
        "version",
        "scope_id",
        "entities",
        "relationships",
        "measures",
        "metrics",
        "canonical_hash",
        "provenance",
    }
)
_ENTITY_FIELDS = frozenset(
    {
        "entity_id",
        "label",
        "asset_id",
        "grain",
        "key_columns",
        "status",
        "evidence_refs",
    }
)
_RELATIONSHIP_FIELDS = frozenset(
    {
        "relationship_id",
        "left_entity",
        "right_entity",
        "left_key",
        "right_key",
        "cardinality",
        "null_policy",
        "orphan_policy",
        "status",
        "evidence_refs",
    }
)
_MEASURE_FIELDS = frozenset(
    {
        "measure_id",
        "entity_id",
        "column",
        "unit",
        "aggregation",
        "null_policy",
        "filters",
        "status",
    }
)
_METRIC_FIELDS = frozenset(
    {
        "metric_id",
        "version",
        "label",
        "definition",
        "base_entity",
        "measure_refs",
        "operation",
        "relationship_ref",
        "time_scope",
        "status",
        "provenance",
    }
)
_FILTER_FIELDS = frozenset({"column", "op", "value"})
_PROVENANCE_FIELDS = frozenset({"authority"})

BASE_RULES = ("duplicate_base_key", "null_base_key", "null_base_amount")
CHILD_RULES = (
    "duplicate_child_key",
    "null_child_key",
    "null_child_amount",
    "orphan_child",
)


class SemanticError(Exception):
    def __init__(self, code: str, safe_message: str | None = None) -> None:
        super().__init__(safe_message or code)
        self.code = code
        self.safe_message = safe_message or code


@dataclass(frozen=True)
class SemanticBinding:
    model_id: str
    version: str
    config_hash: str
    scope_id: str
    snapshot_id: str

    def to_dict(self) -> dict[str, str]:
        return {
            "model_id": self.model_id,
            "version": self.version,
            "config_hash": self.config_hash,
            "scope_id": self.scope_id,
            "snapshot_id": self.snapshot_id,
        }


@dataclass(frozen=True)
class SemanticModel:
    document: dict[str, Any]
    semantic_id: str
    version: str
    scope_id: str
    config_hash: str
    entities: dict[str, dict[str, Any]]
    relationships: dict[str, dict[str, Any]]
    measures: dict[str, dict[str, Any]]
    metrics: dict[tuple[str, str], dict[str, Any]]

    def metric(self, metric_id: str, version: str) -> dict[str, Any] | None:
        return self.metrics.get((metric_id, version))

    def public_catalog(self, metric_id: str | None = None) -> dict[str, Any]:
        binding = {
            "model_id": self.semantic_id,
            "version": self.version,
            "config_hash": self.config_hash,
            "scope_id": self.scope_id,
        }
        if metric_id is None:
            return {
                "kind": "semantic_catalog",
                "available": True,
                "status": CONFIRMED,
                "binding": binding,
                "metrics": [
                    {
                        "metric_id": item["metric_id"],
                        "version": item["version"],
                        "label": item["label"],
                        "status": item["status"],
                        "unit": metric_unit(self, item),
                        "operation": item["operation"],
                        "time_scope": item["time_scope"],
                    }
                    for item in self.metrics.values()
                ],
            }
        found = [item for (found_id, _version), item in self.metrics.items() if found_id == metric_id]
        if len(found) != 1:
            return {
                "kind": "semantic_catalog",
                "available": False,
                "status": "unavailable",
                "metric_id": metric_id,
            }
        item = found[0]
        return {
            "kind": "semantic_catalog",
            "available": True,
            "status": CONFIRMED,
            "binding": binding,
            "metric": _public_metric(self, item),
        }


def mandatory_rule_ids(metric: dict[str, Any]) -> tuple[str, ...]:
    if metric.get("relationship_ref"):
        return BASE_RULES + CHILD_RULES
    return BASE_RULES


def metric_unit(model: SemanticModel, metric: dict[str, Any]) -> str:
    refs = metric["measure_refs"]
    if metric["operation"] == "difference":
        return str(model.measures[refs[0]]["unit"])
    if metric.get("relationship_ref"):
        return str(model.measures[refs[1]]["unit"])
    return str(model.measures[refs[0]]["unit"])


def type_family(type_name: str) -> str:
    upper = type_name.upper()
    if upper in INTEGER_TYPES:
        return "integer"
    if upper in TEXT_TYPES:
        return "text"
    return "other"


def is_text_type(type_name: str) -> bool:
    return type_family(type_name) == "text"


def hash_body(document: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in document.items() if key != "canonical_hash"}


def seal_semantic_document(document: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(document, dict):
        raise SemanticError("malformed_model")
    body = hash_body(document)
    sealed = dict(body)
    sealed["canonical_hash"] = canonical_hash(body)
    return sealed


def validate_model(document: Any, scope: Scope) -> SemanticModel:
    if not isinstance(document, dict):
        raise SemanticError("malformed_model")
    if "proposal_id" in document or document.get("status") == "candidate":
        raise SemanticError("candidate_not_confirmed")
    _reject_forbidden(document)
    if set(document) != _MODEL_FIELDS:
        raise SemanticError("unknown_field")
    if document.get("schema_version") != SEMANTIC_SCHEMA:
        raise SemanticError("unsupported_schema")
    semantic_id = _require_id(document.get("semantic_id"), "semantic_id")
    version = _require_version(document.get("version"))
    scope_id = document.get("scope_id")
    if not isinstance(scope_id, str) or scope_id != scope.scope_id:
        raise SemanticError("scope_mismatch")
    _require_provenance(document.get("provenance"))
    config_hash = document.get("canonical_hash")
    if not isinstance(config_hash, str) or config_hash != canonical_hash(hash_body(document)):
        raise SemanticError("hash_mismatch")
    entities = _entities(document.get("entities"), scope)
    relationships = _relationships(document.get("relationships"), entities, scope)
    measures = _measures(document.get("measures"), entities, scope)
    metrics = _metrics(document.get("metrics"), entities, relationships, measures)
    _reject_cycles(relationships)
    return SemanticModel(
        document=document,
        semantic_id=semantic_id,
        version=version,
        scope_id=scope_id,
        config_hash=config_hash,
        entities=entities,
        relationships=relationships,
        measures=measures,
        metrics=metrics,
    )


def load_confirmed_file(path: Path, scope: Scope) -> SemanticModel:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SemanticError("semantic_config_unreadable") from exc
    try:
        document = parse_json_strict(raw)
    except CanonicalError as exc:
        raise SemanticError("malformed_model") from exc
    return validate_model(document, scope)


def bind_workspace_config(
    workspace: Path,
    filename: str,
    scope: Scope,
    snapshot_id: str,
) -> tuple[SemanticModel, SemanticBinding, Path, str]:
    try:
        path = workspace_file(workspace, filename)
    except FixtureError as exc:
        raise SemanticError("semantic_config_unreadable") from exc
    if not path.is_file():
        raise SemanticError("semantic_config_missing")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise SemanticError("semantic_config_unreadable") from exc
    digest = hashlib.sha256(raw).hexdigest()
    try:
        document = parse_json_strict(raw.decode("utf-8"))
    except (CanonicalError, UnicodeError) as exc:
        raise SemanticError("malformed_model") from exc
    model = validate_model(document, scope)
    binding = SemanticBinding(
        model_id=model.semantic_id,
        version=model.version,
        config_hash=model.config_hash,
        scope_id=model.scope_id,
        snapshot_id=snapshot_id,
    )
    return model, binding, path, digest


def config_digest_ok(path: Path | None, digest: str | None) -> bool:
    if path is None:
        return True
    try:
        return sha256_file(path) == digest
    except OSError:
        return False


def _public_metric(model: SemanticModel, metric: dict[str, Any]) -> dict[str, Any]:
    base = model.entities[metric["base_entity"]]
    described = {
        "metric_id": metric["metric_id"],
        "version": metric["version"],
        "label": metric["label"],
        "definition": metric["definition"],
        "operation": metric["operation"],
        "unit": metric_unit(model, metric),
        "time_scope": metric["time_scope"],
        "status": metric["status"],
        "base_entity": metric["base_entity"],
        "base_grain": base["grain"],
    }
    if metric.get("relationship_ref"):
        described["relationship_ref"] = metric["relationship_ref"]
        described["cardinality"] = model.relationships[metric["relationship_ref"]]["cardinality"]
    return described


def _entities(value: Any, scope: Scope) -> dict[str, dict[str, Any]]:
    rows = _object_list(value)
    found: dict[str, dict[str, Any]] = {}
    for item in rows:
        if set(item) != _ENTITY_FIELDS:
            raise SemanticError("unknown_field")
        entity_id = _require_id(item.get("entity_id"), "entity_id")
        if entity_id in found:
            raise SemanticError("duplicate_id")
        _require_text(item.get("label"))
        _require_text(item.get("grain"))
        _require_confirmed(item.get("status"))
        _require_empty_refs(item.get("evidence_refs"))
        asset = _asset(scope, item.get("asset_id"))
        keys = item.get("key_columns")
        if (
            not isinstance(keys, list)
            or len(keys) != 1
            or not isinstance(keys[0], str)
            or not _IDENT.fullmatch(keys[0])
        ):
            raise SemanticError("unsupported_operation")
        if keys[0] not in asset.column_names():
            raise SemanticError("unknown_column")
        found[entity_id] = item
    if not found:
        raise SemanticError("malformed_model")
    return found


def _relationships(
    value: Any, entities: dict[str, dict[str, Any]], scope: Scope
) -> dict[str, dict[str, Any]]:
    rows = _object_list(value)
    found: dict[str, dict[str, Any]] = {}
    for item in rows:
        if set(item) != _RELATIONSHIP_FIELDS:
            raise SemanticError("unknown_field")
        relationship_id = _require_id(item.get("relationship_id"), "relationship_id")
        if relationship_id in found or relationship_id in entities:
            raise SemanticError("duplicate_id")
        left = entities.get(str(item.get("left_entity")))
        right = entities.get(str(item.get("right_entity")))
        if left is None or right is None:
            raise SemanticError("unresolved_ref")
        if left["entity_id"] == right["entity_id"]:
            raise SemanticError("cycle")
        if item.get("cardinality") != "one_to_many":
            raise SemanticError("unsupported_operation")
        if item.get("null_policy") != "reject" or item.get("orphan_policy") != "reject":
            raise SemanticError("unsupported_operation")
        _require_confirmed(item.get("status"))
        _require_empty_refs(item.get("evidence_refs"))
        left_key = item.get("left_key")
        right_key = item.get("right_key")
        if not isinstance(left_key, str) or not isinstance(right_key, str):
            raise SemanticError("unsupported_operation")
        if left_key != left["key_columns"][0]:
            raise SemanticError("inconsistent_grain")
        left_asset = _asset(scope, left["asset_id"])
        right_asset = _asset(scope, right["asset_id"])
        if right_key not in right_asset.column_names() or left_key not in left_asset.column_names():
            raise SemanticError("unknown_column")
        if _family(left_asset, left_key) != _family(right_asset, right_key):
            raise SemanticError("incompatible_type")
        if _family(left_asset, left_key) == "other":
            raise SemanticError("incompatible_type")
        found[relationship_id] = item
    return found


def _measures(
    value: Any, entities: dict[str, dict[str, Any]], scope: Scope
) -> dict[str, dict[str, Any]]:
    rows = _object_list(value)
    found: dict[str, dict[str, Any]] = {}
    known = set(entities)
    for item in rows:
        if set(item) != _MEASURE_FIELDS:
            raise SemanticError("unknown_field")
        measure_id = _require_id(item.get("measure_id"), "measure_id")
        if measure_id in found or measure_id in known:
            raise SemanticError("duplicate_id")
        entity = entities.get(str(item.get("entity_id")))
        if entity is None:
            raise SemanticError("unresolved_ref")
        if item.get("aggregation") != "sum" or item.get("null_policy") != "reject":
            raise SemanticError("unsupported_operation")
        unit = item.get("unit")
        if not isinstance(unit, str) or not _UNIT.fullmatch(unit):
            raise SemanticError("incompatible_unit")
        _require_confirmed(item.get("status"))
        column = item.get("column")
        if not isinstance(column, str) or not _IDENT.fullmatch(column):
            raise SemanticError("unknown_column")
        asset = _asset(scope, entity["asset_id"])
        if column not in asset.column_names():
            raise SemanticError("unknown_column")
        if _family(asset, column) != "integer":
            raise SemanticError("incompatible_unit")
        _filters(item.get("filters"), asset)
        found[measure_id] = item
        known.add(measure_id)
    if not found:
        raise SemanticError("malformed_model")
    return found


def _metrics(
    value: Any,
    entities: dict[str, dict[str, Any]],
    relationships: dict[str, dict[str, Any]],
    measures: dict[str, dict[str, Any]],
) -> dict[tuple[str, str], dict[str, Any]]:
    rows = _object_list(value)
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for item in rows:
        fields = set(item)
        if "relationship_ref" not in item:
            item = dict(item)
            item["relationship_ref"] = None
            fields.add("relationship_ref")
        if fields != _METRIC_FIELDS:
            raise SemanticError("unknown_field")
        metric_id = _require_id(item.get("metric_id"), "metric_id")
        version = _require_version(item.get("version"))
        if (metric_id, version) in found:
            raise SemanticError("duplicate_id")
        _require_text(item.get("label"))
        _require_text(item.get("definition"))
        if item.get("time_scope") != "snapshot" or item.get("operation") not in {"sum", "difference"}:
            raise SemanticError("unsupported_operation")
        _require_confirmed(item.get("status"))
        _require_provenance(item.get("provenance"))
        base = entities.get(str(item.get("base_entity")))
        if base is None:
            raise SemanticError("unresolved_ref")
        refs = item.get("measure_refs")
        if not isinstance(refs, list) or not refs or not all(isinstance(ref, str) for ref in refs):
            raise SemanticError("unresolved_ref")
        if len(refs) != len(set(refs)):
            raise SemanticError("duplicate_id")
        resolved = []
        for ref in refs:
            measure = measures.get(ref)
            if measure is None:
                raise SemanticError("unresolved_ref")
            resolved.append(measure)
        relationship_id = item.get("relationship_ref")
        relationship = None
        if relationship_id is not None:
            if not isinstance(relationship_id, str):
                raise SemanticError("unresolved_ref")
            relationship = relationships.get(relationship_id)
            if relationship is None:
                raise SemanticError("unresolved_ref")
        _check_metric_shape(item, base, resolved, relationship)
        found[(metric_id, version)] = item
    if not found:
        raise SemanticError("malformed_model")
    return found


def _check_metric_shape(
    metric: dict[str, Any],
    base: dict[str, Any],
    measures: list[dict[str, Any]],
    relationship: dict[str, Any] | None,
) -> None:
    operation = metric["operation"]
    if operation == "sum" and relationship is None:
        if len(measures) != 1 or measures[0]["entity_id"] != base["entity_id"]:
            raise SemanticError("unsupported_operation")
        return
    if relationship is None or len(measures) != 2:
        raise SemanticError("unsupported_operation")
    parent, child = measures
    if parent["entity_id"] != base["entity_id"]:
        raise SemanticError("inconsistent_grain")
    if parent["entity_id"] != relationship["left_entity"]:
        raise SemanticError("inconsistent_grain")
    if child["entity_id"] != relationship["right_entity"]:
        raise SemanticError("inconsistent_grain")
    if parent["unit"] != child["unit"]:
        raise SemanticError("incompatible_unit")
    if operation not in {"sum", "difference"}:
        raise SemanticError("unsupported_operation")


def _reject_cycles(relationships: dict[str, dict[str, Any]]) -> None:
    graph: dict[str, list[str]] = {}
    for item in relationships.values():
        graph.setdefault(item["left_entity"], []).append(item["right_entity"])
        graph.setdefault(item["right_entity"], [])

    def visit(node: str, stack: set[str]) -> None:
        if node in stack:
            raise SemanticError("cycle")
        stack.add(node)
        for child in graph.get(node, []):
            visit(child, stack)
        stack.remove(node)

    for node in list(graph):
        visit(node, set())


def _filters(value: Any, asset: Any) -> None:
    if not isinstance(value, list) or len(value) > 1:
        raise SemanticError("invalid_filter")
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, dict) or set(item) != _FILTER_FIELDS:
            raise SemanticError("invalid_filter")
        column = item.get("column")
        if not isinstance(column, str) or column not in asset.column_names() or column in seen:
            raise SemanticError("invalid_filter")
        seen.add(column)
        if item.get("op") != "eq":
            raise SemanticError("invalid_filter")
        family = _family(asset, column)
        literal = item.get("value")
        if family == "text":
            if not isinstance(literal, str) or not _LITERAL.fullmatch(literal):
                raise SemanticError("invalid_filter")
        elif family == "integer":
            if type(literal) is not int or isinstance(literal, bool) or literal < 0:
                raise SemanticError("invalid_filter")
        else:
            raise SemanticError("invalid_filter")


def _asset(scope: Scope, asset_id: Any) -> Any:
    if not isinstance(asset_id, str):
        raise SemanticError("unauthorized_asset")
    asset = scope.find(asset_id)
    if asset is None:
        raise SemanticError("unauthorized_asset")
    return asset


def _family(asset: Any, column: str) -> str:
    for spec in asset.columns:
        if spec.name == column:
            return type_family(spec.type_name)
    raise SemanticError("unknown_column")


def _object_list(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not value:
        raise SemanticError("malformed_model")
    rows: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            raise SemanticError("malformed_model")
        rows.append(item)
    return rows


def _require_id(value: Any, _name: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise SemanticError("malformed_model")
    return value


def _require_version(value: Any) -> str:
    if not isinstance(value, str) or not _VERSION.fullmatch(value):
        raise SemanticError("malformed_model")
    return value


def _require_text(value: Any) -> None:
    if not isinstance(value, str) or not _TEXT.fullmatch(value):
        raise SemanticError("malformed_model")
    lowered = value.lower()
    if "select " in lowered or " from " in lowered or ";" in value:
        raise SemanticError("raw_sql")


def _require_confirmed(value: Any) -> None:
    if value != CONFIRMED:
        raise SemanticError("invalid_status")


def _require_empty_refs(value: Any) -> None:
    if value != []:
        raise SemanticError("invalid_status")


def _require_provenance(value: Any) -> None:
    if not isinstance(value, dict) or set(value) != _PROVENANCE_FIELDS or value.get("authority") != "operator":
        raise SemanticError("invalid_status")


def _reject_forbidden(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower() in _FORBIDDEN_KEYS:
                raise SemanticError("raw_sql")
            _reject_forbidden(item)
    elif isinstance(value, list):
        for item in value:
            _reject_forbidden(item)
