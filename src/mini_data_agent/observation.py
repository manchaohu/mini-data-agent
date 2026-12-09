"""Model-visible observations.

A successful tool result is shown only after the evidence record matches the
current task, call, and snapshot and the payload hash checks. The model sees
a bounded projection. It does not see paths, manifests, credentials, or the
oracle. Failed calls do not invent an evidence id.
"""

from __future__ import annotations

from typing import Any

from mini_data_agent.actions import sanitize_field_error
from mini_data_agent.contracts import canonical_dumps, normalize
from mini_data_agent.evidence import redact
from mini_data_agent.fixtures import FixtureError

_LIST_KEYS = ("asset_id", "schema", "name", "column_count")
_COLUMN_KEYS = ("name", "type")
_PROFILE_STAT_KEYS = ("non_null", "distinct_count", "min", "max")


class ObservationOverflow(Exception):
    def __init__(self) -> None:
        super().__init__("observation exceeds the byte budget")
        self.code = "observation_limit"
        self.safe_message = "observation exceeds the byte budget"


def build_observation(
    *,
    store: Any,
    task_id: str,
    snapshot_id: str,
    call_id: str,
    tool_name: str,
    status: str,
    error_code: str | None,
    evidence_id: str | None,
    observation_index: int,
    max_bytes: int,
    skill_id: str | None = None,
    skill_version: str | None = None,
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "role": "observation",
        "observation_index": observation_index,
        "call_id": call_id,
        "tool_name": tool_name,
        "status": status,
        "truncated": False,
        "model_visible_truncated": False,
    }
    if error_code is not None:
        base["error_code"] = error_code
    if skill_id is not None:
        base["skill_id"] = skill_id
        base["skill_version"] = skill_version
    if status != "ok" or tool_name in {None, "load_skill"}:
        return _fit(base, max_bytes)
    if not evidence_id:
        raise FixtureError("evidence_missing", "evidence record is missing")
    evidence, payload = store.read(evidence_id)
    if (
        evidence.task_id != task_id
        or evidence.call_id != call_id
        or evidence.snapshot_id != snapshot_id
        or evidence.evidence_id != evidence_id
    ):
        raise FixtureError("evidence_mismatch", "evidence does not match the call")
    projected = _project(tool_name, payload)
    base["evidence_id"] = evidence_id
    base["data"] = projected
    base["truncated"] = bool(evidence.truncated or payload.get("truncated"))
    return _fit(base, max_bytes)


def protocol_observation(
    observation_index: int,
    error_code: str,
    diagnostic: dict[str, Any] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "role": "observation",
        "observation_index": observation_index,
        "call_id": None,
        "tool_name": None,
        "status": "error",
        "error_code": error_code,
        "truncated": False,
        "model_visible_truncated": False,
    }
    safe = sanitize_field_error(diagnostic)
    if safe is not None:
        body["diagnostic"] = safe
    return body


def _project(tool_name: str, payload: dict[str, Any]) -> dict[str, Any]:
    truncated = bool(payload.get("truncated"))
    if tool_name == "list_assets":
        assets = []
        for item in payload.get("assets") or []:
            if isinstance(item, dict):
                assets.append({key: item.get(key) for key in _LIST_KEYS})
        return {"assets": assets, "returned_rows": payload.get("returned_rows"), "truncated": truncated}
    if tool_name == "describe_asset":
        columns = []
        for item in payload.get("columns") or []:
            if isinstance(item, dict):
                columns.append({key: item.get(key) for key in _COLUMN_KEYS})
        return {
            "asset_id": payload.get("asset_id"),
            "columns": columns,
            "grain_status": payload.get("grain_status"),
            "returned_rows": payload.get("returned_rows"),
            "truncated": truncated,
        }
    if tool_name == "profile_asset":
        columns: dict[str, Any] = {}
        raw_columns = payload.get("columns")
        if isinstance(raw_columns, dict):
            for name, stats in raw_columns.items():
                if isinstance(name, str) and isinstance(stats, dict):
                    columns[name] = {key: stats.get(key) for key in _PROFILE_STAT_KEYS}
        projected: dict[str, Any] = {
            "asset_id": payload.get("asset_id"),
            "returned_rows": payload.get("returned_rows"),
            "truncated": truncated,
        }
        if "aggregate_row_count" in payload:
            projected["aggregate_row_count"] = payload.get("aggregate_row_count")
        projected["columns"] = columns
        if isinstance(payload.get("note"), str):
            projected["note"] = payload["note"]
        return projected
    if tool_name == "execute_query":
        return {
            "columns": list(payload.get("columns") or []),
            "rows": payload.get("rows") or [],
            "returned_rows": payload.get("returned_rows"),
            "truncated": truncated,
        }
    if tool_name == "inspect_relationship":
        projected = {
            key: payload.get(key)
            for key in (
                "kind",
                "left_asset_id",
                "left_column",
                "right_asset_id",
                "right_column",
                "left_type",
                "right_type",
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
                "evidence_scope",
                "note",
                "returned_rows",
            )
        }
        projected["truncated"] = truncated
        return projected
    if tool_name == "get_semantics":
        projected = {
            "kind": payload.get("kind"),
            "available": payload.get("available"),
            "status": payload.get("status"),
            "returned_rows": payload.get("returned_rows"),
            "truncated": truncated,
        }
        if "metric_id" in payload:
            projected["metric_id"] = payload.get("metric_id")
        if isinstance(payload.get("binding"), dict):
            projected["binding"] = {
                key: payload["binding"].get(key)
                for key in ("model_id", "version", "config_hash", "scope_id", "snapshot_id")
            }
        if isinstance(payload.get("metric"), dict):
            projected["metric"] = dict(payload["metric"])
        if isinstance(payload.get("metrics"), list):
            projected["metrics"] = list(payload["metrics"])
        return projected
    if tool_name == "compute_metric":
        return {
            "kind": payload.get("kind"),
            "metric_id": payload.get("metric_id"),
            "version": payload.get("version"),
            "unit": payload.get("unit"),
            "certified": payload.get("certified"),
            "value": payload.get("value"),
            "status": payload.get("status"),
            "config_hash": payload.get("config_hash"),
            "plan_hash": payload.get("plan_hash"),
            "rule_verdicts": payload.get("rule_verdicts") or [],
            "returned_rows": payload.get("returned_rows"),
            "truncated": truncated,
        }
    raise FixtureError("evidence_mismatch", "evidence does not match the call")


def _fit(observation: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    if type(max_bytes) is not int or max_bytes < 1:
        raise ObservationOverflow()
    current = redact(normalize(observation))
    if not isinstance(current, dict):
        raise ObservationOverflow()
    if _size(current) <= max_bytes:
        return current
    current = dict(current)
    current["model_visible_truncated"] = True
    current["truncated"] = True
    data = current.get("data")
    if isinstance(data, dict):
        data = dict(data)
        for key in ("rows", "assets", "columns"):
            value = data.get(key)
            if isinstance(value, list):
                value = list(value)
                while value and _size(_with_data(current, data, key, value)) > max_bytes:
                    value.pop()
                data[key] = value
                if key == "rows":
                    data["returned_rows"] = len(value)
                if key == "assets":
                    data["returned_rows"] = len(value)
            elif isinstance(value, dict):
                value = dict(value)
                while value and _size(_with_data(current, data, key, value)) > max_bytes:
                    value.pop(next(iter(value)))
                data[key] = value
        current["data"] = data
    if _size(current) > max_bytes:
        current["data"] = None
    if _size(current) > max_bytes:
        raise ObservationOverflow()
    return current


def _with_data(observation: dict[str, Any], data: dict[str, Any], key: str, value: Any) -> dict[str, Any]:
    trial_data = dict(data)
    trial_data[key] = value
    trial = dict(observation)
    trial["data"] = trial_data
    return trial


def _size(observation: dict[str, Any]) -> int:
    return len(canonical_dumps(observation).encode("utf-8"))
