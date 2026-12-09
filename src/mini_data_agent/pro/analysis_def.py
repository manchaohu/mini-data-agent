"""Controlled analysis definition for the Data Diagnosis Agent (MDA-02 C).

A definition names one authorized table, one time column, one measure (``sum`` of an
integer or numeric column, or a row ``count``), at most one equality filter, the
dimensions to split by and optional key and volume columns. It is strict JSON and holds no
SQL. It can also be derived from an installed, operator-confirmed ``sum`` metric, which
reuses that metric's asset, measure column and filter and lets the application reconcile
its whole-snapshot total with the certified Trusted BI value.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from mini_data_agent.policy import Scope
from mini_data_agent.pro.rules import RuleError, family

SCHEMA = "mda.analysis.1"
MAX_DIMENSIONS = 4
MAX_SPAN_DAYS = 180
MAX_WINDOW_DAYS = 90
_ID = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_VALUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.:/@+-]{0,63}$")
_FIELDS = {"schema", "analysis_id", "scope_id", "status", "label", "asset", "time_column", "measure", "volume", "filter", "key_column", "dimensions", "metric_ref"}


@dataclass(frozen=True)
class AnalysisDef:
    analysis_id: str
    scope_id: str
    asset: str
    time_column: str
    measure_agg: str  # sum | count
    measure_column: str | None
    label: str
    filter_column: str | None
    filter_value: Any
    key_column: str | None
    volume_column: str | None
    dimensions: tuple[str, ...]
    metric_ref: tuple[str, str] | None = None
    column_types: tuple[tuple[str, str], ...] = ()

    def kind_of(self, column: str) -> str:
        return family(dict(self.column_types)[column])

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema": SCHEMA,
            "analysis_id": self.analysis_id,
            "scope_id": self.scope_id,
            "status": "confirmed",
            "label": self.label,
            "asset": self.asset,
            "time_column": self.time_column,
            "measure": {"agg": self.measure_agg, **({"column": self.measure_column} if self.measure_column else {})},
            "dimensions": list(self.dimensions),
        }
        if self.filter_column:
            out["filter"] = {"column": self.filter_column, "op": "eq", "value": self.filter_value}
        if self.key_column:
            out["key_column"] = self.key_column
        if self.volume_column:
            out["volume"] = {"column": self.volume_column}
        if self.metric_ref:
            out["metric_ref"] = {"metric_id": self.metric_ref[0], "version": self.metric_ref[1]}
        return out


@dataclass(frozen=True)
class Window:
    start: date
    end: date

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1

    def as_dict(self) -> dict[str, Any]:
        return {"start": self.start.isoformat(), "end": self.end.isoformat(), "days": self.days}


def parse_window(text: str) -> Window:
    """``YYYY-MM-DD:YYYY-MM-DD`` (inclusive)."""

    try:
        start_text, end_text = text.split(":")
        start, end = date.fromisoformat(start_text), date.fromisoformat(end_text)
    except ValueError as exc:
        raise RuleError("window_invalid", "a window is START:END with ISO dates, for example 2026-03-01:2026-03-14") from exc
    if end < start:
        raise RuleError("window_invalid", "window end is before its start")
    return Window(start, end)


def check_windows(reference: Window, target: Window, context_days: int) -> tuple[date, date]:
    """Reject unusable windows; return the (low, high) dates of the series to read."""

    if reference.days != target.days:
        raise RuleError("window_length_mismatch", f"the windows must have the same number of days (reference {reference.days}, target {target.days}); align them")
    if reference.days > MAX_WINDOW_DAYS:
        raise RuleError("window_too_long", f"a window may span at most {MAX_WINDOW_DAYS} days")
    if not (reference.end < target.start or target.end < reference.start):
        raise RuleError("window_overlap", "the reference and target windows overlap")
    low = min(reference.start, target.start) - timedelta(days=context_days)
    high = max(reference.end, target.end)
    if (high - low).days + 1 > MAX_SPAN_DAYS:
        raise RuleError("window_span_too_long", f"the series would span more than {MAX_SPAN_DAYS} days; narrow the windows or the context")
    return low, high


def _id(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise RuleError("invalid_identifier", f"{label} is not a valid identifier")
    return value


def _col(asset: Any, value: Any, label: str) -> str:
    if not isinstance(value, str) or not _IDENT.fullmatch(value):
        raise RuleError("invalid_identifier", f"{label} is not a valid identifier")
    if value not in asset.column_names():
        raise RuleError("unknown_column", f"{label} is not an authorized column")
    return value


def parse_analysis(document: Any, scope: Scope) -> AnalysisDef:
    if not isinstance(document, dict):
        raise RuleError("analysis_malformed", "analysis definition must be a JSON object")
    if document.get("status") not in (None, "confirmed") or "draft_id" in document:
        raise RuleError("analysis_not_confirmed", "only a confirmed analysis definition can run")
    if set(document) - _FIELDS:
        raise RuleError("analysis_unknown_field", "analysis definition has an unknown field")
    if document.get("schema") != SCHEMA:
        raise RuleError("analysis_schema", f"schema must be {SCHEMA}")
    if document.get("scope_id") != scope.scope_id:
        raise RuleError("scope_mismatch", "analysis belongs to a different scope")
    analysis_id = _id(document.get("analysis_id"), "analysis_id")
    asset = scope.find(document.get("asset")) if isinstance(document.get("asset"), str) else None
    if asset is None:
        raise RuleError("unauthorized_asset", "asset is not part of the authorized scope")
    types = {c.name: c.type_name for c in asset.columns}
    time_column = _col(asset, document.get("time_column"), "time_column")
    if family(types[time_column]) not in ("date", "timestamp"):
        raise RuleError("incompatible_type", "time_column must be a DATE or TIMESTAMP column")
    measure = document.get("measure")
    if not isinstance(measure, dict) or set(measure) - {"agg", "column"} or measure.get("agg") not in ("sum", "count"):
        raise RuleError("analysis_measure", "measure is {agg: sum|count, column?}")
    measure_column = None
    if measure["agg"] == "sum":
        measure_column = _col(asset, measure.get("column"), "measure column")
        if family(types[measure_column]) not in ("integer", "number"):
            raise RuleError("incompatible_type", "a sum measure needs a numeric column")
    elif "column" in measure:
        raise RuleError("analysis_measure", "a count measure counts rows and takes no column")
    label = document.get("label", measure_column or "row count")
    if not isinstance(label, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _.,()/%+-]{0,99}", label):
        raise RuleError("analysis_label", "label uses unsupported characters")
    filter_column, filter_value = None, None
    raw_filter = document.get("filter")
    if raw_filter is not None:
        if not isinstance(raw_filter, dict) or set(raw_filter) != {"column", "op", "value"} or raw_filter["op"] != "eq":
            raise RuleError("analysis_filter", "filter is {column, op: eq, value}")
        filter_column = _col(asset, raw_filter["column"], "filter column")
        value = raw_filter["value"]
        kind = family(types[filter_column])
        if kind == "text" and isinstance(value, str) and _VALUE.fullmatch(value):
            pass
        elif kind == "integer" and type(value) is int and abs(value) <= 10**15:
            pass
        else:
            raise RuleError("invalid_literal", "filter value is not allowed for the column type")
        filter_value = value
    key_column = _col(asset, document["key_column"], "key_column") if document.get("key_column") is not None else None
    volume_column = None
    if document.get("volume") is not None:
        volume = document["volume"]
        if not isinstance(volume, dict) or set(volume) != {"column"}:
            raise RuleError("analysis_volume", "volume is {column}")
        volume_column = _col(asset, volume["column"], "volume column")
        if family(types[volume_column]) not in ("integer", "number"):
            raise RuleError("incompatible_type", "the volume column must be numeric")
    dims_raw = document.get("dimensions", [])
    if not isinstance(dims_raw, list) or len(dims_raw) > MAX_DIMENSIONS or len(set(map(str, dims_raw))) != len(dims_raw):
        raise RuleError("analysis_dimensions", f"dimensions is a list of at most {MAX_DIMENSIONS} distinct columns")
    dims = tuple(_col(asset, d, "dimension") for d in dims_raw)
    for d in dims:
        if family(types[d]) not in ("text", "integer", "boolean"):
            raise RuleError("incompatible_type", "a dimension must be a text, integer or boolean column")
    metric_ref = None
    ref = document.get("metric_ref")
    if ref is not None:
        if not isinstance(ref, dict) or set(ref) != {"metric_id", "version"}:
            raise RuleError("analysis_metric_ref", "metric_ref is {metric_id, version}")
        metric_ref = (_id(ref["metric_id"], "metric_id"), str(ref["version"]))
    return AnalysisDef(
        analysis_id, scope.scope_id, asset.asset_id, time_column, measure["agg"], measure_column, label, filter_column, filter_value, key_column, volume_column, dims, metric_ref, tuple(types.items())
    )


def from_metric(scope: Scope, model: Any, metric_id: str, version: str, *, time_column: str, dimensions: list[str], key_column: str | None = None, volume_column: str | None = None) -> AnalysisDef:
    """Derive a definition from a confirmed single-entity ``sum`` metric of a validated model."""

    metric = model.metric(metric_id, version)
    if metric is None:
        raise RuleError("metric_unknown", "the metric is not confirmed in the installed semantic document")
    if metric["operation"] != "sum" or metric.get("relationship_ref"):
        raise RuleError("metric_unsupported", "diagnosis supports confirmed single-table sum metrics")
    measure = model.measures[metric["measure_refs"][0]]
    entity = model.entities[measure["entity_id"]]
    filters = measure.get("filters") or []
    document: dict[str, Any] = {
        "schema": SCHEMA,
        "analysis_id": f"metric_{metric_id}",
        "scope_id": scope.scope_id,
        "status": "confirmed",
        "label": str(metric["label"]),
        "asset": entity["asset_id"],
        "time_column": time_column,
        "measure": {"agg": "sum", "column": measure["column"]},
        "dimensions": list(dimensions),
        "metric_ref": {"metric_id": metric_id, "version": version},
    }
    if filters:
        document["filter"] = dict(filters[0])
    if key_column:
        document["key_column"] = key_column
    elif entity["key_columns"]:
        document["key_column"] = entity["key_columns"][0]
    if volume_column:
        document["volume"] = {"column": volume_column}
    return parse_analysis(document, scope)
