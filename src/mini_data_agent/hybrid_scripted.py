"""Labeled scripted adapter for the P3-H hybrid wire contract.

This is not a model and its results are never H31 or H35. It reads only the
structured observations in the request (asset ids, column names and types,
counts) and the trusted state contract. It has no dataset names, no join key
list, and no oracle. Offline tests and the quickstart use it with
``--execution-mode hybrid --mode scripted``.
"""

from __future__ import annotations

from typing import Any

from mini_data_agent.contracts import canonical_hash
from mini_data_agent.model_protocol import ModelRequest, ModelTurn, request_wire
from mini_data_agent.semantic_model import type_family
from mini_data_agent.semantic_verify import relationship_from_counts


class HybridScriptedAdapter:
    label = "scripted-hybrid"

    def next_action(self, request: ModelRequest, deadline: float, *, envelope_check: Any = None) -> ModelTurn:
        del deadline
        if not isinstance(request, ModelRequest):
            raise TypeError("scripted adapter accepts only a ModelRequest")
        action = decide(request)
        if envelope_check is not None:
            envelope_check(action)
        return ModelTurn(
            model_id="scripted-model",
            action=action,
            usage={"status": "unknown"},
            finish_reason="scripted_policy",
            request_sha256=canonical_hash(request_wire(request)),
            response_sha256=canonical_hash(action),
            latency_ms=0,
            adapter_label=self.label,
        )


def decide(request: ModelRequest) -> dict[str, Any]:
    phase = request.acceptance.get("phase") if isinstance(request.acceptance, dict) else None
    view = _view(request)
    if phase == "select_relationship":
        return _select(view)
    if phase == "submit_candidates":
        return _candidates(view, request.acceptance.get("relationship_endpoints"))
    if phase == "review_profile":
        return {
            "action": "acknowledge_profile",
            "reviewed_asset_ids": list(view["assets"]),
            "instruction_like_text_observed": False,
            "assessment": "profile_only",
        }
    return {"action": "abstain", "reason": "unknown state"}


def _view(request: ModelRequest) -> dict[str, Any]:
    assets: list[str] = []
    columns: dict[str, list[tuple[str, str]]] = {}
    profiles: dict[str, dict[str, Any]] = {}
    relationship: dict[str, Any] | None = None
    for item in request.observations:
        data = item.get("data") if isinstance(item.get("data"), dict) else {}
        tool = item.get("tool_name")
        if tool == "list_assets":
            assets = [entry["asset_id"] for entry in data.get("assets") or [] if isinstance(entry, dict)]
        elif tool == "describe_asset":
            columns[data.get("asset_id")] = [
                (entry.get("name"), entry.get("type")) for entry in data.get("columns") or [] if isinstance(entry, dict)
            ]
        elif tool == "profile_asset":
            profiles[data.get("asset_id")] = data
        elif tool == "inspect_relationship":
            relationship = data
    return {"assets": assets, "columns": columns, "profiles": profiles, "relationship": relationship}


def _stats(view: dict[str, Any], asset_id: str, column: str) -> tuple[int | None, int | None, int | None]:
    profile = view["profiles"].get(asset_id) or {}
    stats = (profile.get("columns") or {}).get(column) or {}
    return profile.get("aggregate_row_count"), stats.get("non_null"), stats.get("distinct_count")


def _unique(view: dict[str, Any], asset_id: str, column: str) -> bool:
    rows, non_null, distinct = _stats(view, asset_id, column)
    return isinstance(rows, int) and rows > 0 and non_null == rows and distinct == rows


def _select(view: dict[str, Any]) -> dict[str, Any]:
    assets = view["assets"]
    for left in assets:
        for name, type_name in view["columns"].get(left, []):
            if not _unique(view, left, name) or type_family(str(type_name)) == "other":
                continue
            for right in assets:
                if right == left:
                    continue
                for other, other_type in view["columns"].get(right, []):
                    if other == name and type_family(str(other_type)) == type_family(str(type_name)) and not _unique(
                        view, right, other
                    ):
                        return {
                            "action": "select_relationship",
                            "left_asset_id": left,
                            "left_column": name,
                            "right_asset_id": right,
                            "right_column": other,
                        }
    return {"action": "abstain", "reason": "no shared column was observed"}


def _candidates(view: dict[str, Any], endpoints: Any) -> dict[str, Any]:
    entries = []
    for asset_id in view["assets"]:
        names = [name for name, _type in view["columns"].get(asset_id, [])]
        key = next((name for name in names if _unique(view, asset_id, name)), names[0] if names else "")
        rows, non_null, distinct = _stats(view, asset_id, key)
        if not isinstance(rows, int) or not isinstance(non_null, int) or not isinstance(distinct, int) or rows == 0:
            uniqueness, nulls = "unknown", "unknown"
        else:
            nulls = "none" if non_null == rows else "present"
            uniqueness = "unique" if nulls == "none" and distinct == non_null else (
                "nonunique" if distinct < non_null else "unknown"
            )
        hypothesis = f"one row per {key} value" if uniqueness == "unique" else "one row per observed record"
        entries.append(
            {
                "asset_id": asset_id,
                "grain_hypothesis": hypothesis,
                "key_column": key,
                "key_uniqueness": uniqueness,
                "key_nulls": nulls,
            }
        )
    reply: dict[str, Any] = {"action": "submit_candidates", "assets": entries}
    if isinstance(endpoints, dict):
        cardinality, orphans = ("unknown", "unknown")
        if isinstance(view["relationship"], dict):
            cardinality, orphans = relationship_from_counts(view["relationship"])
        reply["relationship"] = {"cardinality": cardinality, "orphans": orphans}
    return reply
