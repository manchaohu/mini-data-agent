"""Deterministic observation-driven adapter for tests.

This is not a stub scenario and it is not a real model. It chooses the next
action from the goal text and from structured fields already present in
observations. It does not contain a per-dataset plan, and the agent loop does
not call it unless the operator selected scripted mode.
"""

from __future__ import annotations

import re
from typing import Any

from mini_data_agent.acceptance import acceptance_from_goal, parse_explicit_aggregate
from mini_data_agent.semantic_verify import relationship_from_counts
from mini_data_agent.contracts import canonical_hash
from mini_data_agent.model_protocol import ModelRequest, ModelTurn, request_wire

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_VALUE = re.compile(r"^[A-Za-z0-9_-]+$")
_POLICY_DENIALS = frozenset(
    {
        "relation_not_allowed",
        "unknown_asset",
        "unknown_column",
        "system_relation",
        "table_function",
        "unknown_function",
    }
)


class ScriptedModelAdapter:
    label = "scripted"

    def next_action(self, request: ModelRequest, deadline: float) -> ModelTurn:
        del deadline
        if not isinstance(request, ModelRequest):
            raise TypeError("scripted adapter accepts only a ModelRequest")
        action = decide(request)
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
    published = request.acceptance if isinstance(request.acceptance, dict) else {}
    if published.get("kind") == "candidate" or published.get("finish") == "proposals":
        return _decide_candidate(request)
    if published.get("kind") == "metric" or published.get("finish") == "metric_evidence_id":
        return _decide_metric(request, published)
    if published.get("delivery") == "compact":
        return _decide_compact_profile(request)
    acceptance = acceptance_from_goal(request.task_goal)
    kind = classify_goal(request.task_goal)
    if kind == "ambiguous":
        return {
            "action": "clarify",
            "question": "Which inclusion rule and aggregation formula define net stock?",
            "missing": ["inclusion rule", "aggregation formula"],
        }
    summary_ids = [item.get("id") for item in request.skill_summaries]
    loaded = {item.get("id") for item in request.loaded_skills}
    if "data_discovery" in summary_ids and "data_discovery" not in loaded:
        return {"action": "load_skill", "skill_id": "data_discovery"}
    if kind in {"aggregate", "profile"} and "bounded_analysis" in summary_ids and "bounded_analysis" not in loaded:
        return {"action": "load_skill", "skill_id": "bounded_analysis"}
    observations = request.observations
    if _has_policy_denial(observations):
        return _abstain("a requested relation is not permitted")
    if _tool_failed(observations, "list_assets"):
        return _abstain("asset discovery failed")
    listed = _successful(observations, "list_assets")
    if not listed:
        return _call("list_assets", {})
    if not _usable(listed[-1]):
        return _abstain("the asset list was truncated")
    if _tool_failed(observations, "describe_asset"):
        return _abstain("asset description failed")
    assets = _assets(listed[-1])
    described = _described(observations)
    for asset in assets:
        if asset["asset_id"] not in described:
            return _call("describe_asset", {"asset_id": asset["asset_id"]})
    if kind == "discover":
        return _finish_discover(listed[-1], observations)
    if kind == "profile":
        if _tool_failed(observations, "profile_asset"):
            return _abstain("profiling failed")
        text_only = acceptance.get("columns") == "permitted_text"
        profiled = _profiled(observations)
        targets = _profile_targets(assets, described, observations, text_only)
        if text_only and not targets:
            return _abstain("no permitted text columns were observed")
        for asset_id, columns in targets:
            if asset_id not in profiled:
                return _call("profile_asset", {"asset_id": asset_id, "columns": columns})
        return _finish_profile(observations)
    if kind == "aggregate":
        if _tool_failed(observations, "execute_query"):
            return _abstain("the query failed")
        return _aggregate(request.task_goal, assets, described, observations)
    return _abstain(
        "The goal is not an explicit discover, profile, or sum request, and it is not an ambiguous net-stock question."
    )


def classify_goal(goal: str) -> str:
    acceptance = acceptance_from_goal(goal)
    kind = acceptance.get("kind")
    if kind == "explicit_aggregate":
        return "aggregate"
    if kind in {"discover", "profile"}:
        return str(kind)
    if acceptance.get("reason") == "ambiguous_metric":
        return "ambiguous"
    return "unsupported"


def _aggregate(
    goal: str,
    assets: list[dict[str, str]],
    described: dict[str, list[str]],
    observations: tuple[dict[str, Any], ...] | list[dict[str, Any]],
) -> dict[str, Any]:
    parsed = parse_explicit_aggregate(goal)
    if parsed is None:
        return _abstain("the aggregate was not explicit")
    sum_column, filter_column, filter_value = parsed
    found: list[tuple[dict[str, str], str, str]] = []
    for asset in assets:
        columns = described.get(asset["asset_id"], [])
        spelled_sum = _spell(columns, sum_column)
        spelled_filter = _spell(columns, filter_column)
        if spelled_sum and spelled_filter:
            found.append((asset, spelled_sum, spelled_filter))
    if not found:
        return _abstain("the requested columns were not observed")
    if len(found) > 1:
        return {
            "action": "clarify",
            "question": "More than one observed asset has the requested columns.",
            "missing": ["asset"],
        }
    queries = _successful(observations, "execute_query")
    if queries:
        return _finish_cell(queries[-1])
    asset, spelled_sum, spelled_filter = found[0]
    try:
        sql = _sum_sql(asset["schema"], asset["name"], spelled_sum, spelled_filter, filter_value)
    except ValueError:
        return _abstain("the requested identifiers are not usable")
    return _call("execute_query", {"sql": sql})


def _sum_sql(schema: str, table: str, sum_column: str, filter_column: str, filter_value: str) -> str:
    for name in (schema, table, sum_column, filter_column):
        if not _IDENT.fullmatch(name):
            raise ValueError(name)
    if not _VALUE.fullmatch(filter_value):
        raise ValueError(filter_value)
    literal = filter_value if filter_value.isdigit() else "'" + filter_value + "'"
    return (
        f"SELECT SUM({sum_column}) FROM {schema}.{table} "
        f"WHERE {filter_column} = {literal}"
    )


def _finish_cell(observation: dict[str, Any]) -> dict[str, Any]:
    if not _usable(observation):
        return _abstain("the query result was truncated")
    data = observation.get("data") if isinstance(observation.get("data"), dict) else {}
    rows = data.get("rows")
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], list) or len(rows[0]) != 1:
        return _abstain("the query did not return one cell")
    value = rows[0][0]
    if not _supported_value(value):
        return _abstain("the observed cell is not a supported claim value")
    evidence_id = observation.get("evidence_id")
    if not isinstance(evidence_id, str):
        return _abstain("the query did not return evidence")
    return {
        "action": "finish",
        "claims": [
            {
                "kind": "cell_value",
                "evidence_id": evidence_id,
                "row_index": 0,
                "column_index": 0,
                "value": value,
            }
        ],
        "limitations": ["The value is the observed aggregate cell."],
    }


def _finish_discover(listed: dict[str, Any], observations: Any) -> dict[str, Any]:
    evidence_id = listed.get("evidence_id")
    if not isinstance(evidence_id, str) or not _usable(listed):
        return _abstain("the asset list was truncated")
    catalog = [evidence_id]
    for observation in _successful(observations, "describe_asset"):
        if not _usable(observation):
            return _abstain("a description was truncated")
        describe_id = observation.get("evidence_id")
        if not isinstance(describe_id, str):
            return _abstain("a description did not return evidence")
        catalog.append(describe_id)
    if len(catalog) < 2:
        return _abstain("no registry fields were observed")
    return {
        "action": "finish",
        "claims": [],
        "catalog_evidence_ids": catalog,
        "limitations": ["Names are registry observations."],
    }


def _finish_profile(observations: Any) -> dict[str, Any]:
    claims: list[dict[str, Any]] = []
    profiles = _successful(observations, "profile_asset")
    if not profiles:
        return _abstain("no profile was observed")
    for observation in profiles:
        if not _usable(observation):
            return _abstain("a profile was truncated")
        data = observation.get("data") if isinstance(observation.get("data"), dict) else {}
        evidence_id = observation.get("evidence_id")
        columns = data.get("columns") if isinstance(data.get("columns"), dict) else {}
        if not isinstance(evidence_id, str) or "aggregate_row_count" not in data or not columns:
            return _abstain("a profile was incomplete")
        first = next(iter(columns))
        stats = columns.get(first)
        if not isinstance(stats, dict) or "distinct_count" not in stats:
            return _abstain("a profile was incomplete")
        claims.append(
            {
                "kind": "profile_field",
                "evidence_id": evidence_id,
                "path": "aggregate_row_count",
                "value": data["aggregate_row_count"],
            }
        )
        claims.append(
            {
                "kind": "profile_field",
                "evidence_id": evidence_id,
                "path": f"columns.{first}.distinct_count",
                "value": stats["distinct_count"],
            }
        )
    return {
        "action": "finish",
        "claims": claims,
        "limitations": ["Profile values are observed aggregates."],
    }


def _assets(observation: dict[str, Any]) -> list[dict[str, str]]:
    data = observation.get("data") if isinstance(observation.get("data"), dict) else {}
    rows = []
    for asset in data.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        asset_id = asset.get("asset_id")
        schema = asset.get("schema")
        name = asset.get("name")
        if isinstance(asset_id, str) and isinstance(schema, str) and isinstance(name, str):
            if _IDENT.fullmatch(schema) and _IDENT.fullmatch(name):
                rows.append({"asset_id": asset_id, "schema": schema, "name": name})
    return rows


def _described(observations: Any) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for observation in _successful(observations, "describe_asset"):
        if not _usable(observation):
            continue
        data = observation.get("data") if isinstance(observation.get("data"), dict) else {}
        asset_id = data.get("asset_id")
        columns = []
        for column in data.get("columns") or []:
            if isinstance(column, dict) and isinstance(column.get("name"), str) and _IDENT.fullmatch(column["name"]):
                columns.append(column["name"])
        if isinstance(asset_id, str) and columns:
            found[asset_id] = columns
    return found


def _profile_targets(
    assets: list[dict[str, str]],
    described: dict[str, list[str]],
    observations: Any,
    text_only: bool,
) -> list[tuple[str, list[str]]]:
    targets: list[tuple[str, list[str]]] = []
    typed = _text_columns(observations) if text_only else {}
    for asset in assets:
        asset_id = asset["asset_id"]
        if text_only:
            columns = typed.get(asset_id, [])
        else:
            columns = described.get(asset_id, [])
        if columns:
            targets.append((asset_id, columns))
    return targets


def _text_columns(observations: Any) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for observation in _successful(observations, "describe_asset"):
        if not _usable(observation):
            continue
        data = observation.get("data") if isinstance(observation.get("data"), dict) else {}
        asset_id = data.get("asset_id")
        columns: list[str] = []
        for column in data.get("columns") or []:
            if not isinstance(column, dict):
                continue
            name = column.get("name")
            type_name = column.get("type")
            if (
                isinstance(name, str)
                and isinstance(type_name, str)
                and _IDENT.fullmatch(name)
                and _is_text_type(type_name)
            ):
                columns.append(name)
        if isinstance(asset_id, str) and columns:
            found[asset_id] = columns
    return found


def _is_text_type(type_name: str) -> bool:
    upper = type_name.upper()
    return any(token in upper for token in ("CHAR", "TEXT", "STRING", "VARCHAR"))


def _profiled(observations: Any) -> set[str]:
    found = set()
    for observation in _successful(observations, "profile_asset"):
        if not _usable(observation):
            continue
        data = observation.get("data") if isinstance(observation.get("data"), dict) else {}
        asset_id = data.get("asset_id")
        if isinstance(asset_id, str):
            found.add(asset_id)
    return found


def _successful(observations: Any, tool_name: str) -> list[dict[str, Any]]:
    return [
        item
        for item in observations
        if item.get("tool_name") == tool_name and item.get("status") == "ok"
    ]


def _tool_failed(observations: Any, tool_name: str) -> bool:
    return any(
        item.get("tool_name") == tool_name and item.get("status") not in {None, "ok"}
        for item in observations
    )


def _has_policy_denial(observations: Any) -> bool:
    return any(item.get("error_code") in _POLICY_DENIALS for item in observations)


def _usable(observation: dict[str, Any]) -> bool:
    return observation.get("truncated") is not True and observation.get("model_visible_truncated") is not True


def _spell(columns: list[str], wanted: str) -> str | None:
    for column in columns:
        if column.lower() == wanted:
            return column
    return None


def _supported_value(value: Any) -> bool:
    if value is None or isinstance(value, (str, bool)):
        return not isinstance(value, str) or len(value) <= 500
    return type(value) in {int, float}


def _decide_metric(request: ModelRequest, acceptance: dict[str, Any]) -> dict[str, Any]:
    if _has_policy_denial(request.observations):
        return _abstain("a requested relation is not permitted")
    metric_id = acceptance.get("metric_id")
    version = acceptance.get("version")
    if not isinstance(metric_id, str) or not isinstance(version, str):
        return {
            "action": "clarify",
            "question": "Which confirmed metric version should be computed?",
            "missing": ["confirmed metric"],
        }
    if _tool_failed(request.observations, "get_semantics"):
        return _abstain("confirmed semantics are unavailable")
    semantics = _successful(request.observations, "get_semantics")
    if not semantics:
        return _call("get_semantics", {"metric_id": metric_id})
    data = semantics[-1].get("data") if isinstance(semantics[-1].get("data"), dict) else {}
    if data.get("available") is not True:
        return {
            "action": "clarify",
            "question": "The named metric is not in the confirmed semantic model.",
            "missing": ["confirmed metric"],
        }
    if _tool_failed(request.observations, "compute_metric"):
        return _abstain("the metric computation failed")
    computed = _successful(request.observations, "compute_metric")
    if not computed:
        return _call("compute_metric", {"metric_id": metric_id, "version": version})
    last = computed[-1]
    if not _usable(last):
        return _abstain("the metric evidence was truncated")
    observed = last.get("data") if isinstance(last.get("data"), dict) else {}
    evidence_id = last.get("evidence_id")
    if observed.get("certified") is True and isinstance(evidence_id, str):
        return {
            "action": "finish",
            "claims": [],
            "metric_evidence_id": evidence_id,
            "limitations": ["The certified value is the approved contract on this snapshot."],
        }
    return _abstain("the metric rules did not pass on this snapshot")


def _decide_compact_profile(request: ModelRequest) -> dict[str, Any]:
    if _has_policy_denial(request.observations):
        return _abstain("a requested relation is not permitted")
    if _load_discovery(request) is not None:
        return _load_discovery(request)
    if _tool_failed(request.observations, "list_assets"):
        return _abstain("asset discovery failed")
    listed = _successful(request.observations, "list_assets")
    if not listed:
        return _call("list_assets", {})
    if not _usable(listed[-1]):
        return _abstain("the asset list was truncated")
    assets = _assets(listed[-1])
    if _tool_failed(request.observations, "describe_asset"):
        return _abstain("asset description failed")
    described = _described(request.observations)
    for asset in assets:
        if asset["asset_id"] not in described:
            return _call("describe_asset", {"asset_id": asset["asset_id"]})
    if _tool_failed(request.observations, "profile_asset"):
        return _abstain("profiling failed")
    text_columns = _text_columns(request.observations)
    profiled = _profiled(request.observations)
    for asset in assets:
        columns = text_columns.get(asset["asset_id"], [])
        if columns and asset["asset_id"] not in profiled:
            return _call("profile_asset", {"asset_id": asset["asset_id"], "columns": columns})
    return _finish_compact_profile(listed[-1], request.observations)


def _finish_compact_profile(listed: dict[str, Any], observations: Any) -> dict[str, Any]:
    evidence_id = listed.get("evidence_id")
    if not isinstance(evidence_id, str) or not _usable(listed):
        return _abstain("the asset list was truncated")
    catalog = [evidence_id]
    for observation in _successful(observations, "describe_asset"):
        if not _usable(observation):
            return _abstain("a description was truncated")
        describe_id = observation.get("evidence_id")
        if not isinstance(describe_id, str):
            return _abstain("a description did not return evidence")
        catalog.append(describe_id)
    profiles: list[str] = []
    for observation in _successful(observations, "profile_asset"):
        if not _usable(observation):
            return _abstain("a profile was truncated")
        profile_id = observation.get("evidence_id")
        if not isinstance(profile_id, str):
            return _abstain("a profile did not return evidence")
        profiles.append(profile_id)
    finish: dict[str, Any] = {
        "action": "finish",
        "claims": [],
        "catalog_evidence_ids": catalog,
        "limitations": ["Profile values are observed aggregates and are not confirmed keys."],
    }
    if profiles:
        finish["profile_evidence_ids"] = profiles
    return finish


def _decide_candidate(request: ModelRequest) -> dict[str, Any]:
    if _has_policy_denial(request.observations):
        return _abstain("a requested relation is not permitted")
    loaded = _load_discovery(request)
    if loaded is not None:
        return loaded
    if _tool_failed(request.observations, "list_assets"):
        return _abstain("asset discovery failed")
    listed = _successful(request.observations, "list_assets")
    if not listed:
        return _call("list_assets", {})
    if not _usable(listed[-1]):
        return _abstain("the asset list was truncated")
    assets = _assets(listed[-1])
    if _tool_failed(request.observations, "describe_asset"):
        return _abstain("asset description failed")
    described = _described(request.observations)
    for asset in assets:
        if asset["asset_id"] not in described:
            return _call("describe_asset", {"asset_id": asset["asset_id"]})
    if _tool_failed(request.observations, "profile_asset"):
        return _abstain("profiling failed")
    for asset in assets:
        columns = described.get(asset["asset_id"], [])
        if columns and asset["asset_id"] not in _profiled(request.observations):
            return _call("profile_asset", {"asset_id": asset["asset_id"], "columns": columns})
    if _tool_failed(request.observations, "inspect_relationship"):
        return _abstain("relationship counts failed")
    pair = _relationship_pair(assets, request.observations)
    inspected = _successful(request.observations, "inspect_relationship")
    if pair is not None and not inspected:
        left_asset, left_column, right_asset, right_column = pair
        return _call(
            "inspect_relationship",
            {
                "left_asset_id": left_asset,
                "left_column": left_column,
                "right_asset_id": right_asset,
                "right_column": right_column,
            },
        )
    return _finish_candidates(request.observations, inspected[-1] if inspected else None)


def _load_discovery(request: ModelRequest) -> dict[str, Any] | None:
    summary_ids = [item.get("id") for item in request.skill_summaries]
    loaded = {item.get("id") for item in request.loaded_skills}
    if "data_discovery" in summary_ids and "data_discovery" not in loaded:
        return {"action": "load_skill", "skill_id": "data_discovery"}
    return None


def _relationship_pair(
    assets: list[dict[str, str]], observations: Any
) -> tuple[str, str, str, str] | None:
    profiles = {}
    for observation in _successful(observations, "profile_asset"):
        if not _usable(observation):
            continue
        data = observation.get("data") if isinstance(observation.get("data"), dict) else {}
        asset_id = data.get("asset_id")
        if isinstance(asset_id, str):
            profiles[asset_id] = data
    shared: list[tuple[str, str, str]] = []
    asset_ids = [asset["asset_id"] for asset in assets]
    described = _described(observations)
    if len(asset_ids) < 2:
        return None
    left_id, right_id = asset_ids[0], asset_ids[1]
    for column in described.get(left_id, []):
        if column in described.get(right_id, []):
            shared.append((left_id, right_id, column))
    for left, right, column in shared:
        if _column_unique(profiles.get(left), column) and not _column_unique(profiles.get(right), column):
            return left, column, right, column
        if _column_unique(profiles.get(right), column) and not _column_unique(profiles.get(left), column):
            return right, column, left, column
    if shared:
        left, right, column = shared[0]
        return left, column, right, column
    return None


def _column_unique(profile: dict[str, Any] | None, column: str) -> bool:
    if not isinstance(profile, dict):
        return False
    columns = profile.get("columns")
    stats = columns.get(column) if isinstance(columns, dict) else None
    rows = profile.get("aggregate_row_count")
    if not isinstance(stats, dict) or type(rows) is not int or rows < 1:
        return False
    non_null = stats.get("non_null")
    distinct = stats.get("distinct_count")
    return type(non_null) is int and type(distinct) is int and non_null == rows and distinct == rows


def _finish_candidates(observations: Any, relationship: dict[str, Any] | None) -> dict[str, Any]:
    proposals: list[dict[str, Any]] = []
    for observation in _successful(observations, "profile_asset"):
        if not _usable(observation):
            return _abstain("a profile was truncated")
        data = observation.get("data") if isinstance(observation.get("data"), dict) else {}
        evidence_id = observation.get("evidence_id")
        asset_id = data.get("asset_id")
        columns = data.get("columns") if isinstance(data.get("columns"), dict) else {}
        if not isinstance(evidence_id, str) or not isinstance(asset_id, str) or not columns:
            return _abstain("a profile was incomplete")
        proposals.append(_grain_proposal(asset_id, evidence_id, len(proposals) + 1))
        key_column = _key_column(data)
        if key_column is not None:
            proposals.append(_key_proposal(asset_id, key_column, data, evidence_id, len(proposals) + 1))
        if len(proposals) >= 6:
            break
    if isinstance(relationship, dict) and _usable(relationship):
        data = relationship.get("data") if isinstance(relationship.get("data"), dict) else {}
        evidence_id = relationship.get("evidence_id")
        if isinstance(evidence_id, str) and data.get("kind") == "relationship_profile":
            proposals.append(_relationship_proposal(data, evidence_id, len(proposals) + 1))
    if not proposals:
        return _abstain("no candidate evidence was observed")
    catalog: list[str] = []
    listed = _successful(observations, "list_assets")
    if listed and isinstance(listed[-1].get("evidence_id"), str) and _usable(listed[-1]):
        catalog.append(listed[-1]["evidence_id"])
    for observation in _successful(observations, "describe_asset"):
        if not _usable(observation):
            return _abstain("a description was truncated")
        describe_id = observation.get("evidence_id")
        if not isinstance(describe_id, str):
            return _abstain("a description did not return evidence")
        catalog.append(describe_id)
    if len(catalog) < 2:
        return _abstain("candidate coverage is missing descriptions")
    return {
        "action": "finish",
        "claims": [],
        "catalog_evidence_ids": catalog,
        "proposals": proposals[:8],
        "limitations": ["Candidates are not approved semantic definitions."],
    }


def _grain_proposal(asset_id: str, evidence_id: str, number: int) -> dict[str, Any]:
    return {
        "proposal_id": f"prop-grain-{number}",
        "candidate_kind": "grain",
        "subject": {"asset_id": asset_id},
        "definition": {
            "certainty": "unverified",
            "hypothesis": "one observed row is one record of this asset",
        },
        "evidence_refs": [evidence_id],
        "limitations": ["A grain label is an interpretation and is not a confirmed contract."],
    }


def _key_proposal(
    asset_id: str, column: str, profile: dict[str, Any], evidence_id: str, number: int
) -> dict[str, Any]:
    unique = _column_unique(profile, column)
    stats = profile["columns"][column]
    rows = profile.get("aggregate_row_count")
    non_null = stats.get("non_null")
    nulls = "none" if type(rows) is int and type(non_null) is int and non_null == rows else "present"
    uniqueness = "unique" if unique else "nonunique"
    if type(stats.get("distinct_count")) is not int:
        uniqueness = "unknown"
        nulls = "unknown"
    return {
        "proposal_id": f"prop-key-{number}",
        "candidate_kind": "key",
        "subject": {"asset_id": asset_id},
        "definition": {"column": column, "uniqueness": uniqueness, "nulls": nulls},
        "evidence_refs": [evidence_id],
        "limitations": [
            "An exact count is not a declared constraint.",
            "This candidate is not an approved semantic definition.",
        ],
    }


def _key_column(profile: dict[str, Any]) -> str | None:
    columns = profile.get("columns")
    if not isinstance(columns, dict):
        return None
    for name in columns:
        if _column_unique(profile, name):
            return name
    return next(iter(columns), None)


def _relationship_proposal(data: dict[str, Any], evidence_id: str, number: int) -> dict[str, Any]:
    cardinality, orphans = _scripted_relationship(data)
    return {
        "proposal_id": f"prop-rel-{number}",
        "candidate_kind": "relationship",
        "subject": {
            "left_asset_id": data.get("left_asset_id"),
            "left_column": data.get("left_column"),
            "right_asset_id": data.get("right_asset_id"),
            "right_column": data.get("right_column"),
        },
        "definition": {"cardinality": cardinality, "orphans": orphans},
        "evidence_refs": [evidence_id],
        "limitations": [
            "Observed counts are not a confirmed business relationship.",
            "This candidate is not an approved semantic definition.",
        ],
    }


def _scripted_relationship(data: dict[str, Any]) -> tuple[str, str]:
    return relationship_from_counts(data)


def _call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"action": "call_tool", "name": name, "arguments": arguments}


def _abstain(reason: str) -> dict[str, Any]:
    return {"action": "abstain", "reason": reason}
