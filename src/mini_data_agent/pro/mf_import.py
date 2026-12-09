"""MetricFlow-style semantic configuration import (MDA-02 E).

This is a restricted, offline reader. It does not run MetricFlow's query engine, does not
need a dbt project or an adapter, and never loads anything as an installed definition.

* The text is first checked by a strict loader of its own: size and document limits,
  duplicate keys, YAML anchors and aliases, custom tags, non-finite numbers and every
  template or macro construct other than the one exact filter call ``{{ Dimension('a__b') }}``
  are refused before any MetricFlow code sees the text.
* The text is then parsed and validated by the real ``metricflow_semantic_interfaces``
  package that ships with MetricFlow (the same parser MetricFlow itself uses).
* The accepted subset is mapped to a draft of the kernel's ``p3.semantic.1`` document and
  checked with the kernel validator. What cannot be mapped is listed, never dropped quietly.

* Before mapping, the raw YAML is screened level by level against an allowlist of the fields the mapping
  really implements (semantic model, entity, measure, dimension, metric, input metric of a derived metric).
  A field outside the list on an element rejects that element and every metric that depends on it; it is
  never ignored, because ignoring ``filter``, ``offset_window`` or ``alias`` would change the business number.

Supported subset (MetricFlow 0.214.0 schema): semantic models with ``node_relation``
(schema_name + alias), one primary entity with a plain column, foreign entities, ``sum``
measures over an integer column, categorical dimensions used in an equality filter, ``simple``
metrics (optionally filtered with one equality), and ``derived`` metrics of the form ``a - b``
over an UNFILTERED parent and a child measure (a filtered parent changes the meaning: rejected).
Everything else is on the rejection list.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from mini_data_agent.contracts import canonical_hash
from mini_data_agent.policy import Scope
from mini_data_agent.pro import components
from mini_data_agent.semantic_model import SemanticError, seal_semantic_document, type_family, validate_model

MAX_BYTES = 64 * 1024
MAX_DOCUMENTS = 40
SUPPORTED_ENGINE_VERSION = "0.214.0"
_FILTER = re.compile(r"^\{\{\s*Dimension\('([a-z][a-z0-9_]*)__([a-z][a-z0-9_]*)'\)\s*\}\}\s*=\s*'([A-Za-z0-9_-]{1,64})'$")
_DERIVED = re.compile(r"^\s*([a-z][a-z0-9_]*)\s*-\s*([a-z][a-z0-9_]*)\s*$")
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SAFE_TEXT = re.compile(r"[^A-Za-z0-9 _.,:/+-]")

SUPPORT_MATRIX = {
    "semantic_model": "node_relation (schema_name, alias), entities, measures, dimensions, description, defaults.agg_time_dimension (read, not mapped)",
    "entity": "primary or unique with a plain column (key); foreign with a plain column (relationship to the primary entity of the same name)",
    "measure": "agg sum over an integer column (expr is a column name)",
    "dimension": "categorical, used only as the column of an equality filter; time dimensions are read, not mapped",
    "metric": "simple (measure, optional filter {{ Dimension('model__dim') }} = 'literal'); derived 'a - b' over an unfiltered parent and a child simple metric (a filtered parent is rejected: the kernel subtracts per parent grain, MetricFlow subtracts the independent child total)",
    "rejected": "count, count_distinct, average, min, max, median, percentile, sum_boolean; ratio, cumulative, conversion; join_to_timespine, fill_nulls_with, offset_window, offset_to_grain, alias; a filter on a derived metric or on an input metric of a derived metric; a filter dimension reached through another entity; saved_queries; non_additive_dimension; create_metric; any field not listed per level above; any template or macro",
}


class ImportRefused(Exception):
    def __init__(self, code: str, message: str, details: list[str] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or []


# ------------------------------------------------------------------ strict text check


def strict_documents(text: str) -> list[Any]:
    """Safe-load the YAML text with hard limits. Raises ``ImportRefused``."""

    import yaml

    if not isinstance(text, str) or not text.strip():
        raise ImportRefused("config_empty", "the configuration is empty")
    if len(text.encode("utf-8")) > MAX_BYTES:
        raise ImportRefused("config_too_large", f"the configuration exceeds {MAX_BYTES} bytes")
    if "\x00" in text:
        raise ImportRefused("config_invalid", "the configuration contains a NUL byte")
    for match in re.finditer(r"\{%|\{#|\$\{|__import__|!!python|!!binary", text):
        raise ImportRefused("template_rejected", f"template or code construct '{match.group(0)}' is not allowed")

    class Strict(yaml.SafeLoader):
        pass

    def mapping(loader: Any, node: Any, deep: bool = False) -> dict[Any, Any]:
        loader.flatten_mapping(node)
        result: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if key in result:
                raise ImportRefused("duplicate_key", f"duplicate key '{key}'")
            result[key] = loader.construct_object(value_node, deep=deep)
        return result

    Strict.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
    try:
        for event in yaml.parse(text, Loader=yaml.SafeLoader):
            if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None):
                raise ImportRefused("alias_rejected", "YAML anchors and aliases are not allowed")
        documents = list(yaml.load_all(text, Loader=Strict))
    except ImportRefused:
        raise
    except yaml.YAMLError as exc:
        raise ImportRefused("config_invalid", f"not valid YAML: {type(exc).__name__}") from exc
    documents = [d for d in documents if d is not None]
    if not documents or len(documents) > MAX_DOCUMENTS:
        raise ImportRefused("config_invalid", f"expected 1 to {MAX_DOCUMENTS} YAML documents")
    for document in documents:
        _walk(document, in_filter=False)
    return documents


def _walk(value: Any, *, in_filter: bool, key: str | None = None) -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                raise ImportRefused("config_invalid", "mapping keys must be strings")
            _walk(v, in_filter=(k == "filter"), key=k)
    elif isinstance(value, list):
        for item in value:
            _walk(item, in_filter=in_filter, key=key)
    elif isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ImportRefused("non_finite_value", "non-finite numbers are not allowed")
    elif isinstance(value, str):
        if "{{" in value or "}}" in value:
            if not (in_filter and _FILTER.fullmatch(value.strip())):
                raise ImportRefused("template_rejected", "templates are not allowed; only the filter form {{ Dimension('model__dim') }} = 'literal' is read")


# ------------------------------------------------------------------ raw field screen (per level)

_MODEL_KEYS = frozenset({"name", "description", "label", "node_relation", "defaults", "entities", "measures", "dimensions"})
_RELATION_KEYS = frozenset({"schema_name", "alias"})
_DEFAULTS_KEYS = frozenset({"agg_time_dimension"})
_ENTITY_KEYS = frozenset({"name", "type", "expr", "description", "label"})
_MEASURE_KEYS = frozenset({"name", "agg", "expr", "description", "label", "agg_time_dimension"})
_DIMENSION_KEYS = frozenset({"name", "type", "expr", "description", "label", "type_params"})
_DIMENSION_PARAM_KEYS = frozenset({"time_granularity"})
_METRIC_KEYS = frozenset({"name", "label", "description", "type", "type_params", "filter"})
_SIMPLE_PARAM_KEYS = frozenset({"measure"})
_DERIVED_PARAM_KEYS = frozenset({"expr", "metrics"})
_INPUT_METRIC_KEYS = frozenset({"name"})
_CONTAINER = {"semantic_model": "semantic_models", "metric": "metrics"}
_NOT_READ_NOTE = {
    "filter": "a filter on a derived metric or on an input metric of a derived metric changes which rows count, and the kernel metric has no such filter",
    "offset_window": "offset_window shifts the input metric in time; the kernel metrics have snapshot scope",
    "offset_to_grain": "offset_to_grain shifts the input metric in time; the kernel metrics have snapshot scope",
    "alias": "an input metric alias changes how the expression reads the metric",
}


@dataclass
class Screen:
    """Elements the raw YAML disqualifies before mapping, keyed by kind."""

    models: dict[str, str] = field(default_factory=dict)
    measures: dict[str, str] = field(default_factory=dict)
    dimensions: dict[tuple[str, str], str] = field(default_factory=dict)
    metrics: dict[str, str] = field(default_factory=dict)
    losses: list[str] = field(default_factory=list)

    def entries(self) -> list[dict[str, str]]:
        out = [{"element": f"semantic_model:{k}", "reason": v} for k, v in self.models.items()]
        out += [{"element": f"measure:{k}", "reason": v} for k, v in self.measures.items()]
        out += [{"element": f"dimension:{m}.{k}", "reason": v} for (m, k), v in self.dimensions.items()]
        out += [{"element": f"metric:{k}", "reason": v} for k, v in self.metrics.items()]
        return out


def _unknown(mapping: Any, allowed: frozenset[str]) -> list[str]:
    return sorted(str(k) for k in mapping if k not in allowed) if isinstance(mapping, dict) else []


def _field_reason(path: str, keys: list[str]) -> str:
    notes = [f"'{k}': {_NOT_READ_NOTE[k]}" for k in keys if k in _NOT_READ_NOTE]
    base = f"field(s) {', '.join(repr(k) for k in keys)} at {path} are not supported by the mapping and are not ignored"
    return base + ("; " + "; ".join(notes) if notes else "")


def screen_documents(documents: list[Any]) -> Screen:
    """Level-by-level field allowlists on the raw YAML. Anything outside rejects the element, not just warns."""

    out = Screen()
    models: list[Any] = []
    metrics: list[Any] = []
    for document in documents:
        if not isinstance(document, dict):
            continue
        for key, value in document.items():
            if key in ("semantic_model", "semantic_models"):
                models += value if isinstance(value, list) else [value]
            elif key in ("metric", "metrics"):
                metrics += value if isinstance(value, list) else [value]
    for model in models:
        if isinstance(model, dict):
            _screen_model(model, out)
    for metric in metrics:
        if isinstance(metric, dict):
            _screen_metric(metric, out)
    return out


def _screen_model(model: dict[str, Any], out: Screen) -> None:
    name = str(model.get("name"))
    problems: list[str] = []
    extra = _unknown(model, _MODEL_KEYS)
    if extra:
        problems.append(_field_reason(f"semantic_model {name}", extra))
    relation = model.get("node_relation")
    extra = _unknown(relation, _RELATION_KEYS)
    if extra:
        problems.append(_field_reason(f"semantic_model {name}.node_relation", extra))
    extra = _unknown(model.get("defaults"), _DEFAULTS_KEYS)
    if extra:
        problems.append(_field_reason(f"semantic_model {name}.defaults", extra))
    for entity in model.get("entities") or []:
        extra = _unknown(entity, _ENTITY_KEYS)
        if extra:
            problems.append(_field_reason(f"entity {name}.{entity.get('name') if isinstance(entity, dict) else '?'}", extra))
    if problems:
        out.models[name] = "; ".join(problems)
    for measure in model.get("measures") or []:
        if not isinstance(measure, dict):
            continue
        mname = str(measure.get("name"))
        extra = _unknown(measure, _MEASURE_KEYS)
        if extra:
            out.measures[mname] = _field_reason(f"measure {name}.{mname}", extra)
        elif measure.get("agg_time_dimension"):
            out.losses.append(f"measure:{name}.{mname}: agg_time_dimension '{measure['agg_time_dimension']}' is read but not mapped; metrics are computed over the whole snapshot")
    for dim in model.get("dimensions") or []:
        if not isinstance(dim, dict):
            continue
        dname = str(dim.get("name"))
        extra = _unknown(dim, _DIMENSION_KEYS)
        params = _unknown(dim.get("type_params"), _DIMENSION_PARAM_KEYS)
        if extra or params:
            out.dimensions[(name, dname)] = _field_reason(f"dimension {name}.{dname}", extra + [f"type_params.{k}" for k in params])


def _screen_metric(metric: dict[str, Any], out: Screen) -> None:
    name = str(metric.get("name"))
    mtype = str(metric.get("type"))
    problems: list[str] = []
    extra = _unknown(metric, _METRIC_KEYS)
    if mtype == "derived" and "filter" in metric:
        extra = sorted(set(extra) | {"filter"})
    if extra:
        problems.append(_field_reason(f"metric {name}", extra))
    params = metric.get("type_params")
    if mtype == "simple":
        extra = _unknown(params, _SIMPLE_PARAM_KEYS)
        if extra:
            problems.append(_field_reason(f"metric {name}.type_params", extra))
        measure = params.get("measure") if isinstance(params, dict) else None
        extra = _unknown(measure, _INPUT_METRIC_KEYS)
        if extra:
            problems.append(_field_reason(f"metric {name}.type_params.measure", extra))
    elif mtype == "derived":
        extra = _unknown(params, _DERIVED_PARAM_KEYS)
        if extra:
            problems.append(_field_reason(f"metric {name}.type_params", extra))
        for item in (params.get("metrics") if isinstance(params, dict) else None) or []:
            extra = _unknown(item, _INPUT_METRIC_KEYS)
            if extra:
                problems.append(_field_reason(f"input metric {item.get('name') if isinstance(item, dict) else '?'} of {name}", extra))
    if problems:
        out.metrics[name] = "; ".join(problems)


# ------------------------------------------------------------------ MetricFlow parse


def parse_with_metricflow(text: str) -> Any:
    components.require("metricflow")
    from metricflow_semantic_interfaces.implementations.semantic_manifest import PydanticSemanticManifest
    from metricflow_semantic_interfaces.parsing.dir_to_model import parse_yaml_files_to_validation_ready_semantic_manifest
    from metricflow_semantic_interfaces.parsing.objects import YamlConfigFile
    from metricflow_semantic_interfaces.validations.semantic_manifest_validator import SemanticManifestValidator

    body = text
    if "project_configuration" not in text:
        body = text.rstrip() + "\n---\nproject_configuration:\n  time_spine_table_configurations: []\n"
    try:
        built = parse_yaml_files_to_validation_ready_semantic_manifest(
            [YamlConfigFile(filepath="mda-import.yml", contents=body, url=None)], raise_issues_as_exceptions=False
        )
    except Exception as exc:  # noqa: BLE001
        raise ImportRefused("metricflow_parse", f"MetricFlow could not parse the configuration ({type(exc).__name__})") from exc
    if built.issues.errors:
        raise ImportRefused("metricflow_parse", "MetricFlow rejected the configuration", _brief(built.issues.errors))
    result = SemanticManifestValidator[PydanticSemanticManifest]().validate_semantic_manifest(built.semantic_manifest)
    if result.errors:
        raise ImportRefused("metricflow_validation", "MetricFlow validation failed", _brief(result.errors))
    return built.semantic_manifest


def _brief(items: Any) -> list[str]:
    out = []
    for item in list(items)[:8]:
        text = str(getattr(item, "message", item)).splitlines()[0]
        out.append(_SAFE_TEXT.sub("?", text)[:200])
    return out


# ------------------------------------------------------------------ mapping


def _text(value: Any, fallback: str) -> str:
    cleaned = _SAFE_TEXT.sub(" ", str(value or "")).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned or not cleaned[0].isalnum():
        cleaned = fallback
    for forbidden in ("select ", " from ", ";"):
        cleaned = cleaned.replace(forbidden, " ").replace(forbidden.upper(), " ")
    return cleaned[:200] or fallback


def _plain_column(expr: Any) -> str | None:
    return expr if isinstance(expr, str) and _IDENT.fullmatch(expr) else None


def map_manifest(
    manifest: Any,
    scope: Scope,
    *,
    semantic_id: str,
    version: str,
    asset_map: dict[str, str] | None = None,
    key_overrides: dict[str, str] | None = None,
    screen: Screen | None = None,
) -> dict[str, Any]:
    asset_map = asset_map or {}
    key_overrides = key_overrides or {}
    screen = screen or Screen()
    losses: list[str] = list(screen.losses)
    rejected: list[dict[str, str]] = list(screen.entries())
    mapped: list[str] = []
    entities: list[dict[str, Any]] = []
    primaries: dict[str, tuple[str, str]] = {}  # entity name -> (model name, key column)
    foreigns: list[tuple[str, str, str]] = []  # (model name, entity name, column)
    model_info: dict[str, dict[str, Any]] = {}

    def reject(element: str, why: str) -> None:
        rejected.append({"element": element, "reason": why})

    for model in manifest.semantic_models:
        name = model.name
        if name in screen.models:
            continue  # already on the rejection list with its reason
        relation = model.node_relation
        asset_id = asset_map.get(name) or f"{relation.schema_name or 'main'}.{relation.alias}"
        asset = scope.find(asset_id)
        if asset is None:
            reject(f"semantic_model:{name}", f"table {asset_id} is not an authorized asset of this workspace")
            continue
        columns = {c.name: c.type_name for c in asset.columns}
        primary = [e for e in model.entities if str(e.type.value) in ("primary", "unique")]
        key_column = key_overrides.get(name)
        if key_column is None and len(primary) == 1:
            key_column = _plain_column(primary[0].expr or primary[0].name)
        if key_column is None or key_column not in columns:
            reject(f"semantic_model:{name}", "no single primary entity with a plain column; the kernel needs one key column per entity (pass --key MODEL=COLUMN)")
            continue
        model_info[name] = {"asset": asset_id, "key": key_column, "columns": columns, "model": model}
        entities.append(
            {
                "entity_id": name,
                "label": _text(model.description, name),
                "asset_id": asset_id,
                "grain": f"one {name.replace('_', ' ')}",
                "key_columns": [key_column],
                "status": "confirmed",
                "evidence_refs": [],
            }
        )
        if primary:
            primaries[primary[0].name] = (name, key_column)
        for entity in model.entities:
            if str(entity.type.value) == "foreign":
                column = _plain_column(entity.expr or entity.name)
                if column is None or column not in columns:
                    reject(f"entity:{name}.{entity.name}", "foreign entity expr is not a plain authorized column")
                else:
                    foreigns.append((name, entity.name, column))
        if model.description and _text(model.description, name) != str(model.description):
            losses.append(f"semantic_model:{name}: description sanitized to the kernel text alphabet")
        agg_time = getattr(getattr(model, "defaults", None), "agg_time_dimension", None)
        if agg_time:
            losses.append(f"semantic_model:{name}: agg_time_dimension '{agg_time}' is read but not mapped; metrics are computed over the whole snapshot")
        for dim in model.dimensions:
            if str(dim.type.value) == "time":
                losses.append(f"dimension:{name}.{dim.name}: time dimension not mapped (the kernel metrics have snapshot scope)")
        mapped.append(f"semantic_model:{name} -> entity {name} on {asset_id} (key {key_column})")

    relationships: list[dict[str, Any]] = []
    rel_by_pair: dict[tuple[str, str], str] = {}
    for model_name, entity_name, column in foreigns:
        parent = primaries.get(entity_name)
        if parent is None or parent[0] == model_name:
            reject(f"entity:{model_name}.{entity_name}", "no other model has a primary entity with this name, so no relationship can be derived")
            continue
        rel_id = f"{parent[0]}_{model_name}"
        left_asset, right_asset = model_info[parent[0]], model_info[model_name]
        if type_family(left_asset["columns"][parent[1]]) != type_family(right_asset["columns"][column]) or type_family(left_asset["columns"][parent[1]]) == "other":
            reject(f"relationship:{rel_id}", "key columns have incompatible types")
            continue
        relationships.append(
            {
                "relationship_id": rel_id,
                "left_entity": parent[0],
                "right_entity": model_name,
                "left_key": parent[1],
                "right_key": column,
                "cardinality": "one_to_many",
                "null_policy": "reject",
                "orphan_policy": "reject",
                "status": "confirmed",
                "evidence_refs": [],
            }
        )
        rel_by_pair[(parent[0], model_name)] = rel_id
        mapped.append(f"foreign entity {model_name}.{entity_name} -> relationship {rel_id} (one_to_many, nulls and orphans rejected by the kernel rules)")

    measures: dict[str, dict[str, Any]] = {}
    measure_source: dict[str, tuple[str, str]] = {}  # measure name -> (model name, column)
    for name, info in model_info.items():
        for measure in info["model"].measures:
            if measure.name in screen.measures:
                continue
            agg = str(measure.agg.value)
            column = _plain_column(measure.expr or measure.name)
            if agg != "sum":
                reject(f"measure:{name}.{measure.name}", f"aggregation '{agg}' is not supported (the kernel measures are sums)")
            elif column is None or column not in info["columns"]:
                reject(f"measure:{name}.{measure.name}", "expr is not a plain authorized column")
            elif type_family(info["columns"][column]) != "integer":
                reject(f"measure:{name}.{measure.name}", "the kernel sums integer columns only")
            elif getattr(measure, "non_additive_dimension", None) is not None or getattr(measure, "create_metric", None):
                reject(f"measure:{name}.{measure.name}", "non_additive_dimension and create_metric are not supported")
            else:
                measure_source[measure.name] = (name, column)

    def measure_object(measure_id: str, source: tuple[str, str], filt: tuple[str, str] | None) -> dict[str, Any]:
        model_name, column = source
        unit = "cents" if column.endswith("_cents") else "units"
        filters = [] if filt is None else [{"column": filt[0], "op": "eq", "value": filt[1]}]
        return {
            "measure_id": measure_id,
            "entity_id": model_name,
            "column": column,
            "unit": unit,
            "aggregation": "sum",
            "null_policy": "reject",
            "filters": filters,
            "status": "confirmed",
        }

    metrics: list[dict[str, Any]] = []
    simple: dict[str, dict[str, Any]] = {}
    for metric in manifest.metrics:
        mtype = str(metric.type.value)
        if metric.name in screen.metrics:
            continue  # already on the rejection list with its reason
        if mtype == "simple":
            measure_name = metric.type_params.measure.name if metric.type_params.measure else None
            source = measure_source.get(measure_name or "")
            if source is None:
                why = "was rejected for an unsupported field" if measure_name in screen.measures else "is not a supported sum measure"
                reject(f"metric:{metric.name}", f"measure '{measure_name}' {why}")
                continue
            if metric.type_params.measure.join_to_timespine or metric.type_params.measure.fill_nulls_with is not None:
                reject(f"metric:{metric.name}", "join_to_timespine and fill_nulls_with are not supported")
                continue
            filt: tuple[str, str] | None = None
            if metric.filter is not None and metric.filter.where_filters:
                if len(metric.filter.where_filters) != 1:
                    reject(f"metric:{metric.name}", "only one equality filter is supported")
                    continue
                match = _FILTER.fullmatch(metric.filter.where_filters[0].where_sql_template.strip())
                if match is None:
                    reject(f"metric:{metric.name}", "only {{ Dimension('model__dim') }} = 'literal' filters are supported")
                    continue
                dim_entity, dim_name, literal = match.groups()
                info = model_info[source[0]]
                own_entities = {e.name for e in info["model"].entities if str(e.type.value) in ("primary", "unique")}
                if dim_entity not in own_entities:
                    reject(f"metric:{metric.name}", f"filter dimension '{dim_entity}__{dim_name}' is reached through '{dim_entity}', which is not the primary entity of {source[0]}; a dimension of another model is not supported")
                    continue
                if (source[0], dim_name) in screen.dimensions:
                    reject(f"metric:{metric.name}", f"filter dimension '{dim_name}' was rejected for an unsupported field")
                    continue
                dim_names = {d.name for d in info["model"].dimensions if str(d.type.value) == "categorical"}
                column = None
                for d in info["model"].dimensions:
                    if d.name == dim_name and str(d.type.value) == "categorical":
                        column = _plain_column(d.expr or d.name)
                if column is None or column not in info["columns"] or dim_name not in dim_names:
                    reject(f"metric:{metric.name}", f"filter dimension '{dim_name}' is not a categorical dimension of {source[0]} on an authorized column")
                    continue
                filt = (column, literal)
            measure_id = measure_name if filt is None else f"{measure_name}__{metric.name}"
            if measure_id in measures and measures[measure_id] != measure_object(measure_id, source, filt):
                measure_id = f"{measure_id}_{len(measures)}"
            measures[measure_id] = measure_object(measure_id, source, filt)
            body = {
                "metric_id": metric.name,
                "version": version,
                "label": _text(metric.label, metric.name),
                "definition": _text(metric.description, f"Sum of {source[1]} on {source[0]}"),
                "base_entity": source[0],
                "measure_refs": [measure_id],
                "operation": "sum",
                "relationship_ref": None,
                "time_scope": "snapshot",
                "status": "confirmed",
                "provenance": {"authority": "operator"},
            }
            simple[metric.name] = {"body": body, "model": source[0], "measure": measure_id}
            metrics.append(body)
            mapped.append(f"metric:{metric.name} (simple) -> sum metric on {source[0]}.{source[1]}" + (f" where {filt[0]} = '{filt[1]}'" if filt else ""))
        elif mtype == "derived":
            expr = metric.type_params.expr or ""
            match = _DERIVED.fullmatch(expr)
            parts = [m.name for m in (metric.type_params.metrics or [])]
            broken = [p for p in parts if p in screen.metrics]
            if broken:
                reject(f"metric:{metric.name}", f"depends on rejected metric {', '.join(broken)}; it is not mapped and cannot be approved")
                continue
            if not match or sorted(match.groups()) != sorted(parts) or any(p not in simple for p in parts):
                reject(f"metric:{metric.name}", "derived metrics are supported only as 'parent_metric - child_metric' over two supported simple metrics")
                continue
            parent, child = simple[match.group(1)], simple[match.group(2)]
            rel_id = rel_by_pair.get((parent["model"], child["model"]))
            if rel_id is None:
                reject(f"metric:{metric.name}", "the two metrics are not linked by a derivable parent-child relationship")
                continue
            if measures[parent["measure"]]["filters"]:
                # The kernel's difference subtracts only child rows linked to parents that pass the parent filter (parent grain).
                # MetricFlow subtracts the child metric's independent total. The two are different definitions, and they agree
                # only on data where no child row belongs to a filtered-out parent, so equality on a snapshot proves nothing.
                reject(
                    f"metric:{metric.name}",
                    "not mapped: the parent metric is filtered, so the kernel's parent-grain subtraction (only child rows of parents that pass the filter) "
                    "is a different definition from the MetricFlow expression (independent child total). It cannot be installed or certified under the source name; "
                    "an operator may define a separately named native metric",
                )
                continue
            metrics.append(
                {
                    "metric_id": metric.name,
                    "version": version,
                    "label": _text(metric.label, metric.name),
                    "definition": _text(metric.description, f"{match.group(1)} minus {match.group(2)}"),
                    "base_entity": parent["model"],
                    "measure_refs": [parent["measure"], child["measure"]],
                    "operation": "difference",
                    "relationship_ref": rel_id,
                    "time_scope": "snapshot",
                    "status": "confirmed",
                    "provenance": {"authority": "operator"},
                }
            )
            mapped.append(f"metric:{metric.name} (derived '{expr}') -> difference over relationship {rel_id}")
        else:
            reject(f"metric:{metric.name}", f"metric type '{mtype}' is not supported")
    for saved in getattr(manifest, "saved_queries", []) or []:
        reject(f"saved_query:{saved.name}", "saved queries are not mapped")
    used = {ref for m in metrics for ref in m["measure_refs"]}
    entity_ids = {m["base_entity"] for m in metrics} | {measures[r]["entity_id"] for r in used}
    for rel in relationships:
        entity_ids |= {rel["left_entity"], rel["right_entity"]}
    body = {
        "schema_version": "p3.semantic.1",
        "semantic_id": semantic_id,
        "version": version,
        "scope_id": scope.scope_id,
        "entities": [e for e in entities if e["entity_id"] in entity_ids],
        "relationships": [r for r in relationships if r["left_entity"] in entity_ids and r["right_entity"] in entity_ids],
        "measures": [measures[r] for r in measures if r in used],
        "metrics": metrics,
        "provenance": {"authority": "operator"},
    }
    return {"document": body, "mapped": mapped, "losses": sorted(set(losses)), "rejected": rejected}


def import_core(text: str, scope: Scope, *, semantic_id: str, version: str, asset_map: dict[str, str] | None = None, key_overrides: dict[str, str] | None = None) -> dict[str, Any]:
    """The third-party part: strict text check, raw field screen, MetricFlow parse and validation, mapping. Plain JSON out.

    This is what runs in the isolated child (it cannot be interrupted in-process); it needs no database and no credential.
    """

    documents = strict_documents(text)
    screen = screen_documents(documents)
    manifest = parse_with_metricflow(text)
    return map_manifest(manifest, scope, semantic_id=semantic_id, version=version, asset_map=asset_map, key_overrides=key_overrides, screen=screen)


def finish_import(result: dict[str, Any], scope: Scope) -> dict[str, Any]:
    """Engine facts and the kernel's own validation of the mapped draft (parent process, our code). Never installs."""

    document = result["document"]
    result["engine"] = {
        "package": "metricflow",
        "version": components.version_of("metricflow"),
        "tested_with": SUPPORTED_ENGINE_VERSION,
        "used": "metricflow_semantic_interfaces YAML parser and SemanticManifestValidator (offline); no query compilation, no execution",
    }
    result["support_matrix"] = SUPPORT_MATRIX
    if not document["metrics"]:
        result["kernel_validation"] = {"valid": False, "code": "no_metric", "message": "no metric could be mapped"}
        return result
    try:
        validate_model(seal_semantic_document(document), scope)
        result["kernel_validation"] = {"valid": True}
    except SemanticError as exc:
        result["kernel_validation"] = {"valid": False, "code": exc.code, "message": "the kernel semantic validator rejected the mapped draft"}
    result["draft_hash"] = canonical_hash(document)
    return result


def import_text(text: str, scope: Scope, *, semantic_id: str, version: str, asset_map: dict[str, str] | None = None, key_overrides: dict[str, str] | None = None) -> dict[str, Any]:
    """Strict check, raw field screen, MetricFlow parse and validation, mapping, kernel validation, in this process. Never installs.

    The application path (``semantic_assistant.from_metricflow``) runs ``import_core`` in the isolated child instead.
    """

    return finish_import(import_core(text, scope, semantic_id=semantic_id, version=version, asset_map=asset_map, key_overrides=key_overrides), scope)
