"""Task-specific checks for profile, candidate, and metric finishes.

The model cites evidence. This module reads the stored payload and the bound
contract. It does not approve a candidate, and it does not recompute a metric
from a private answer key. A certified metric must match the bound contract,
the plan hash, the integer components, and every mandatory rule.
"""

from __future__ import annotations

from typing import Any

from mini_data_agent.contracts import Claim, canonical_dumps, canonical_hash
from mini_data_agent.evidence import redact_text
from mini_data_agent.fixtures import FixtureError
from mini_data_agent.metric_compiler import exact_int
from mini_data_agent.semantic_model import (
    SemanticBinding,
    SemanticModel,
    is_text_type,
    mandatory_rule_ids,
    metric_unit,
)

_KEY_UNIQUENESS = frozenset({"unique", "nonunique", "unknown"})
_NULL_STATE = frozenset({"none", "present", "unknown"})
_CARDINALITY = frozenset(
    {"one_to_one", "one_to_many", "many_to_one", "many_to_many", "unknown"}
)


def verify_metric_finish(
    *,
    store: Any,
    task_id: str,
    snapshot_id: str,
    known_call_ids: set[str],
    acceptance: dict[str, Any],
    claims: tuple[Any, ...],
    model_limitations: tuple[str, ...],
    truncated_evidence_ids: set[str],
    policy_denial: bool,
    metric_evidence_id: str | None,
    proposals: tuple[dict[str, Any], ...],
    profile_evidence_ids: tuple[str, ...],
    catalog_evidence_ids: tuple[str, ...],
    visible_evidence_ids: set[str] | None,
    semantic_model: SemanticModel | None,
    semantic_binding: SemanticBinding | None,
) -> tuple[str, tuple[Claim, ...], tuple[str, ...]]:
    limitations = [_label(item) for item in model_limitations]
    failures: list[str] = []
    if claims or proposals or profile_evidence_ids or catalog_evidence_ids:
        failures.append("metric finish cannot use ad hoc claims or candidate proposals")
    if not metric_evidence_id:
        failures.append("metric finish is missing result evidence")
        return _terminal(failures, limitations, policy_denial)
    evidence, payload, reason = _owned(
        store,
        metric_evidence_id,
        task_id=task_id,
        snapshot_id=snapshot_id,
        known_call_ids=known_call_ids,
        truncated_evidence_ids=truncated_evidence_ids,
        visible_evidence_ids=visible_evidence_ids,
    )
    if reason is not None or evidence is None or payload is None:
        failures.append(reason or "metric evidence is unreadable")
        return _terminal(failures, limitations, policy_denial)
    if payload.get("kind") != "metric_result":
        failures.append("raw query masquerading as metric")
        return _terminal(failures, limitations, policy_denial)
    if semantic_model is None or semantic_binding is None:
        failures.append("metric is not bound to a confirmed model")
        return _terminal(failures, limitations, policy_denial)
    metric_id = acceptance.get("metric_id")
    version = acceptance.get("version")
    contract = (
        semantic_model.metric(metric_id, version)
        if isinstance(metric_id, str) and isinstance(version, str)
        else None
    )
    if contract is None:
        failures.append("metric is not in the confirmed model")
        return _terminal(failures, limitations, policy_denial)
    unit = metric_unit(semantic_model, contract)
    if payload.get("metric_id") != metric_id or payload.get("version") != version:
        failures.append("metric evidence does not match the bound metric")
    if payload.get("unit") != unit:
        failures.append("metric unit does not match the confirmed contract")
    if payload.get("config_hash") != semantic_binding.config_hash:
        failures.append("metric evidence does not match the bound configuration")
    if payload.get("certified") is not True or payload.get("truncated") is True or evidence.truncated:
        failures.append("metric result is not certified")
    value = payload.get("value")
    if type(value) is not int or isinstance(value, bool):
        failures.append("metric value is not an exact integer")
    components = payload.get("components")
    if not isinstance(components, dict) or not _arithmetic(contract, components, value):
        failures.append("metric value does not match the stored components")
    if not _rules_pass(contract, payload.get("rule_verdicts")):
        failures.append("metric rule verdicts are incomplete")
    expected_hash = canonical_hash(
        {
            "metric_id": metric_id,
            "version": version,
            "sql": evidence.statement,
            "config_hash": semantic_binding.config_hash,
        }
    )
    if payload.get("plan_hash") != expected_hash:
        failures.append("metric plan hash does not match the executed statement")
    if semantic_binding.snapshot_id != snapshot_id:
        failures.append("metric binding does not match the snapshot")
    if failures:
        return _terminal(failures, limitations, policy_denial)
    summary = {
        "metric_id": metric_id,
        "version": version,
        "unit": unit,
        "value": value,
        "config_hash": semantic_binding.config_hash,
        "plan_hash": payload.get("plan_hash"),
        "certified": True,
        "rule_verdicts": [
            {"rule_id": item.get("rule_id"), "status": item.get("status")}
            for item in payload.get("rule_verdicts") or []
            if isinstance(item, dict)
        ],
    }
    limitations.append(
        "The value is the approved metric contract on the current snapshot. It is not a new semantic definition."
    )
    claim = Claim("Observed certified metric " + canonical_dumps(summary) + ".", (metric_evidence_id,))
    return "completed", (claim,), tuple(_unique(limitations))


def verify_candidate_finish(
    *,
    store: Any,
    task_id: str,
    snapshot_id: str,
    known_call_ids: set[str],
    acceptance: dict[str, Any],
    model_limitations: tuple[str, ...],
    truncated_evidence_ids: set[str],
    policy_denial: bool,
    proposals: tuple[dict[str, Any], ...],
    metric_evidence_id: str | None,
    catalog_evidence_ids: tuple[str, ...] = (),
    visible_evidence_ids: set[str] | None,
) -> tuple[str, tuple[Claim, ...], tuple[str, ...]]:
    limitations = [_label(item) for item in model_limitations]
    failures: list[str] = []
    if metric_evidence_id:
        failures.append("a candidate task cannot certify a metric")
    if not proposals:
        failures.append("candidate finish is missing proposals")
    accepted: list[Claim] = []
    for proposal in proposals:
        for item in proposal.get("limitations") or ():
            if isinstance(item, str) and item.strip():
                limitations.append("candidate limitation: " + item)
        claim, reason = _assess_proposal(
            store,
            proposal,
            task_id=task_id,
            snapshot_id=snapshot_id,
            known_call_ids=known_call_ids,
            truncated_evidence_ids=truncated_evidence_ids,
            visible_evidence_ids=visible_evidence_ids,
        )
        if reason is not None or claim is None:
            failures.append(reason or "candidate proposal is not supported")
        else:
            accepted.append(claim)
    if acceptance.get("kind") == "candidate":
        failures.extend(
            _candidate_coverage(
                store,
                proposals,
                catalog_evidence_ids,
                task_id=task_id,
                snapshot_id=snapshot_id,
                known_call_ids=known_call_ids,
                truncated_evidence_ids=truncated_evidence_ids,
                visible_evidence_ids=visible_evidence_ids,
            )
        )
    limitations.append("Candidates are not approved semantic definitions.")
    limitations.append("A grain hypothesis is unverified and is not a confirmed business meaning.")
    if failures or not accepted:
        return _terminal(failures or ["candidate finish is missing proposals"], limitations, policy_denial)
    return "completed", tuple(accepted), tuple(_unique(limitations))


def verify_profile_compact(
    *,
    store: Any,
    task_id: str,
    snapshot_id: str,
    known_call_ids: set[str],
    acceptance: dict[str, Any],
    claims: tuple[Any, ...],
    model_limitations: tuple[str, ...],
    truncated_evidence_ids: set[str],
    policy_denial: bool,
    profile_evidence_ids: tuple[str, ...],
    catalog_evidence_ids: tuple[str, ...],
    visible_evidence_ids: set[str] | None,
) -> tuple[str, tuple[Claim, ...], tuple[str, ...]]:
    limitations = [_label(item) for item in model_limitations]
    failures: list[str] = []
    if claims:
        failures.append("compact profile does not accept retyped claims")
    if not catalog_evidence_ids:
        failures.append("profile coverage is missing list and describe evidence")
        return _terminal(failures, limitations, policy_denial)
    listed: dict[str, Any] | None = None
    described: dict[str, dict[str, Any]] = {}
    catalog_ids: list[str] = []
    seen: set[str] = set()
    for evidence_id in catalog_evidence_ids:
        if evidence_id in seen:
            failures.append("profile coverage repeats evidence")
            continue
        seen.add(evidence_id)
        evidence, payload, reason = _owned(
            store,
            evidence_id,
            task_id=task_id,
            snapshot_id=snapshot_id,
            known_call_ids=known_call_ids,
            truncated_evidence_ids=truncated_evidence_ids,
            visible_evidence_ids=visible_evidence_ids,
        )
        if reason is not None or evidence is None or payload is None:
            failures.append(reason or "profile catalog evidence is unreadable")
            continue
        catalog_ids.append(evidence_id)
        if evidence.statement == "registry:list_assets":
            if listed is not None:
                failures.append("profile coverage repeats the asset list")
            else:
                listed = payload
        elif evidence.statement == "registry:describe_asset":
            asset_id = payload.get("asset_id")
            if not isinstance(asset_id, str) or asset_id in described:
                failures.append("profile coverage repeats a description")
            else:
                described[asset_id] = payload
        else:
            failures.append("profile catalog reference is not list or describe evidence")
    asset_ids = _asset_ids(listed)
    if not asset_ids or set(asset_ids) != set(described):
        failures.append("profile coverage does not describe every listed asset")
    if acceptance.get("columns") == "selected":
        requested = [
            item.get("asset_id")
            for item in acceptance.get("selected_columns") or []
            if isinstance(item, dict) and isinstance(item.get("asset_id"), str)
        ]
        if any(asset_id not in asset_ids for asset_id in requested):
            failures.append("profile coverage is missing a requested asset")
    profiles: dict[str, list[dict[str, Any]]] = {}
    profile_ids: list[str] = []
    for evidence_id in profile_evidence_ids:
        if evidence_id in seen:
            failures.append("profile coverage repeats evidence")
            continue
        seen.add(evidence_id)
        evidence, payload, reason = _owned(
            store,
            evidence_id,
            task_id=task_id,
            snapshot_id=snapshot_id,
            known_call_ids=known_call_ids,
            truncated_evidence_ids=truncated_evidence_ids,
            visible_evidence_ids=visible_evidence_ids,
        )
        if reason is not None or evidence is None or payload is None:
            failures.append(reason or "profile evidence is unreadable")
            continue
        if "aggregate_row_count" not in payload or not isinstance(payload.get("columns"), dict):
            failures.append("profile evidence is the wrong result kind")
            continue
        asset_id = payload.get("asset_id")
        if not isinstance(asset_id, str) or asset_id not in described:
            failures.append("profile evidence names an asset outside the listed scope")
            continue
        profiles.setdefault(asset_id, []).append(payload)
        profile_ids.append(evidence_id)
    rendered: list[Claim] = []
    for asset_id in asset_ids:
        required, type_failure = _required_columns(acceptance, asset_id, described.get(asset_id))
        if type_failure:
            failures.append(type_failure)
            continue
        covered, cover_failure = _covered_columns(required, profiles.get(asset_id, []))
        if cover_failure:
            failures.append(cover_failure)
            continue
        summary = {
            "asset_id": asset_id,
            "no_text_columns": not required,
            "columns": covered,
            "omitted": ["min", "max"],
            "candidate_keys": "unconfirmed",
        }
        refs = tuple(evidence_id for evidence_id in catalog_ids + profile_ids)
        rendered.append(
            Claim(
                "Observed profile coverage " + canonical_dumps(summary) + ".",
                refs,
            )
        )
    if failures or len(rendered) != len(asset_ids):
        return _terminal(failures or ["profile coverage is incomplete"], limitations, policy_denial)
    limitations.append("Distinct counts are candidate keys only and are not confirmed keys.")
    limitations.append("Profile min and max remain in evidence and are not copied into the deliverable.")
    return "completed", tuple(rendered), tuple(_unique(limitations))


def _required_columns(
    acceptance: dict[str, Any], asset_id: str, described: dict[str, Any] | None
) -> tuple[list[tuple[str, str]], str | None]:
    if not isinstance(described, dict):
        return [], "profile coverage is missing a description"
    columns = described.get("columns")
    if not isinstance(columns, list):
        return [], "profile coverage is missing column types"
    typed: list[tuple[str, str]] = []
    for column in columns:
        if not isinstance(column, dict) or not isinstance(column.get("name"), str):
            return [], "profile coverage is missing column types"
        type_name = column.get("type")
        if not isinstance(type_name, str):
            return [], "profile coverage is missing column types"
        typed.append((column["name"], type_name))
    mode = acceptance.get("columns")
    if mode == "permitted_text":
        return [(name, type_name) for name, type_name in typed if is_text_type(type_name)], None
    selected = acceptance.get("selected_columns")
    if mode == "selected" and isinstance(selected, list):
        required: list[tuple[str, str]] = []
        by_name = {name: type_name for name, type_name in typed}
        for item in selected:
            if not isinstance(item, dict) or item.get("asset_id") != asset_id:
                continue
            name = item.get("name")
            expected = item.get("type")
            if not isinstance(name, str) or name not in by_name:
                return [], "profile coverage is missing a requested column"
            if by_name[name] != expected:
                return [], "profile column type does not match the operator contract"
            required.append((name, by_name[name]))
        return required, None
    return [], "profile column contract is not explicit"


def _covered_columns(
    required: list[tuple[str, str]], profiles: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], str | None]:
    covered: list[dict[str, Any]] = []
    for name, type_name in required:
        match: dict[str, Any] | None = None
        rows = None
        for payload in profiles:
            columns = payload.get("columns")
            stats = columns.get(name) if isinstance(columns, dict) else None
            if isinstance(stats, dict) and "non_null" in stats and "distinct_count" in stats:
                match = stats
                rows = payload.get("aggregate_row_count")
                break
        if match is None:
            return [], "profile coverage is missing a requested column"
        non_null = exact_int(match.get("non_null"))
        distinct = exact_int(match.get("distinct_count"))
        row_count = exact_int(rows)
        if non_null is None or distinct is None or row_count is None:
            return [], "profile coverage is missing a requested column"
        covered.append(
            {
                "name": name,
                "type": type_name,
                "non_null": non_null,
                "distinct_count": distinct,
                "candidate_key": bool(row_count > 0 and non_null == row_count and distinct == row_count),
            }
        )
    return covered, None


def _candidate_coverage(
    store: Any,
    proposals: tuple[dict[str, Any], ...],
    catalog_evidence_ids: tuple[str, ...],
    *,
    task_id: str,
    snapshot_id: str,
    known_call_ids: set[str],
    truncated_evidence_ids: set[str],
    visible_evidence_ids: set[str] | None,
) -> list[str]:
    failures: list[str] = []
    if not catalog_evidence_ids:
        return ["candidate coverage is missing list and describe evidence"]
    listed: dict[str, Any] | None = None
    described: set[str] = set()
    seen: set[str] = set()
    for evidence_id in catalog_evidence_ids:
        if evidence_id in seen:
            failures.append("candidate coverage repeats evidence")
            continue
        seen.add(evidence_id)
        evidence, payload, reason = _owned(
            store,
            evidence_id,
            task_id=task_id,
            snapshot_id=snapshot_id,
            known_call_ids=known_call_ids,
            truncated_evidence_ids=truncated_evidence_ids,
            visible_evidence_ids=visible_evidence_ids,
        )
        if reason is not None or evidence is None or payload is None:
            failures.append(reason or "candidate catalog evidence is unreadable")
            continue
        if evidence.statement == "registry:list_assets":
            if listed is not None:
                failures.append("candidate coverage repeats the asset list")
            else:
                listed = payload
        elif evidence.statement == "registry:describe_asset":
            asset_id = payload.get("asset_id")
            if not isinstance(asset_id, str) or asset_id in described:
                failures.append("candidate coverage repeats a description")
            else:
                described.add(asset_id)
        else:
            failures.append("candidate catalog reference is not list or describe evidence")
    asset_ids = _asset_ids(listed)
    if not asset_ids or set(asset_ids) != described:
        failures.append("candidate coverage does not describe every listed asset")
    grains: dict[str, int] = {}
    keys: dict[str, int] = {}
    relationships: list[tuple[str, str]] = []
    proposal_ids: set[str] = set()
    for proposal in proposals:
        proposal_id = proposal.get("proposal_id")
        if not isinstance(proposal_id, str) or proposal_id in proposal_ids:
            failures.append("candidate coverage repeats a proposal")
            continue
        proposal_ids.add(proposal_id)
        subject = proposal.get("subject") if isinstance(proposal.get("subject"), dict) else {}
        kind = proposal.get("candidate_kind")
        if kind == "grain":
            asset_id = subject.get("asset_id")
            if not isinstance(asset_id, str) or asset_id not in asset_ids:
                failures.append("candidate grain is outside the listed assets")
            else:
                grains[asset_id] = grains.get(asset_id, 0) + 1
        elif kind == "key":
            asset_id = subject.get("asset_id")
            if not isinstance(asset_id, str) or asset_id not in asset_ids:
                failures.append("candidate key is outside the listed assets")
            else:
                keys[asset_id] = keys.get(asset_id, 0) + 1
        elif kind == "relationship":
            left = subject.get("left_asset_id")
            right = subject.get("right_asset_id")
            if not isinstance(left, str) or not isinstance(right, str) or left not in asset_ids or right not in asset_ids:
                failures.append("candidate relationship is outside the listed assets")
            else:
                pair = (left, right)
                if pair in relationships:
                    failures.append("candidate proposals conflict")
                relationships.append(pair)
    for asset_id in asset_ids:
        if grains.get(asset_id) != 1 or keys.get(asset_id) != 1:
            failures.append("candidate coverage is missing a grain or key")
    if len(asset_ids) >= 2 and len(relationships) != 1:
        failures.append("candidate coverage is missing a relationship")
    if len(asset_ids) < 2 and relationships:
        failures.append("candidate proposals conflict")
    return failures


def _assess_proposal(
    store: Any,
    proposal: dict[str, Any],
    *,
    task_id: str,
    snapshot_id: str,
    known_call_ids: set[str],
    truncated_evidence_ids: set[str],
    visible_evidence_ids: set[str] | None,
) -> tuple[Claim | None, str | None]:
    kind = proposal.get("candidate_kind")
    refs = proposal.get("evidence_refs")
    if not isinstance(refs, tuple) or not refs:
        return None, "candidate proposal is missing evidence"
    loaded = []
    for evidence_id in refs:
        evidence, payload, reason = _owned(
            store,
            evidence_id,
            task_id=task_id,
            snapshot_id=snapshot_id,
            known_call_ids=known_call_ids,
            truncated_evidence_ids=truncated_evidence_ids,
            visible_evidence_ids=visible_evidence_ids,
        )
        if reason is not None or evidence is None or payload is None:
            return None, reason or "candidate evidence is unreadable"
        loaded.append((evidence, payload))
    if kind == "grain":
        return _assess_grain(proposal, loaded)
    if kind == "key":
        return _assess_key(proposal, loaded)
    if kind == "relationship":
        return _assess_relationship(proposal, loaded)
    return None, "candidate kind is unsupported"


def _assess_grain(
    proposal: dict[str, Any], loaded: list[tuple[Any, dict[str, Any]]]
) -> tuple[Claim | None, str | None]:
    subject = proposal.get("subject")
    definition = proposal.get("definition")
    if not isinstance(subject, dict) or not isinstance(definition, dict):
        return None, "candidate grain is incomplete"
    hypothesis = definition.get("hypothesis")
    if not isinstance(hypothesis, str) or not hypothesis.strip() or len(hypothesis) > 200:
        return None, "candidate grain hypothesis is missing"
    if definition.get("certainty") != "unverified":
        return None, "candidate grain was presented as confirmed"
    asset_id = subject.get("asset_id")
    supported = False
    for evidence, payload in loaded:
        if payload.get("asset_id") == asset_id and (
            evidence.statement == "registry:describe_asset" or "aggregate_row_count" in payload
        ):
            supported = True
    if not supported:
        return None, "candidate grain does not cite the asset"
    return _candidate_claim(proposal, "unverified"), None


def _assess_key(
    proposal: dict[str, Any], loaded: list[tuple[Any, dict[str, Any]]]
) -> tuple[Claim | None, str | None]:
    subject = proposal.get("subject")
    definition = proposal.get("definition")
    if not isinstance(subject, dict) or not isinstance(definition, dict):
        return None, "candidate key is incomplete"
    asset_id = subject.get("asset_id")
    column = definition.get("column")
    uniqueness = definition.get("uniqueness")
    nulls = definition.get("nulls")
    if uniqueness not in _KEY_UNIQUENESS or nulls not in _NULL_STATE:
        return None, "candidate key is incomplete"
    profile = None
    for _evidence, payload in loaded:
        columns = payload.get("columns")
        if (
            payload.get("asset_id") == asset_id
            and isinstance(columns, dict)
            and isinstance(column, str)
            and isinstance(columns.get(column), dict)
            and "aggregate_row_count" in payload
        ):
            profile = payload
            break
    if profile is None:
        return None, "candidate key does not cite a profile of that column"
    if profile.get("truncated") is True:
        if uniqueness != "unknown" or nulls != "unknown":
            return None, "truncated profile cannot support a definite key"
        return _candidate_claim(proposal, "unverified"), None
    stats = profile["columns"][column]
    rows = exact_int(profile.get("aggregate_row_count"))
    non_null = exact_int(stats.get("non_null"))
    distinct = exact_int(stats.get("distinct_count"))
    if rows is None or non_null is None or distinct is None or non_null > rows or distinct > non_null:
        return None, "candidate key evidence is incomplete"
    null_count = rows - non_null
    duplicate_extra = non_null - distinct
    if uniqueness == "unique" and not (rows > 0 and null_count == 0 and duplicate_extra == 0):
        return None, "candidate key contradicts the observed counts"
    if uniqueness == "nonunique" and duplicate_extra <= 0:
        return None, "candidate key contradicts the observed counts"
    if nulls == "none" and null_count != 0:
        return None, "candidate key contradicts the observed counts"
    if nulls == "present" and null_count <= 0:
        return None, "candidate key contradicts the observed counts"
    if rows == 0 and uniqueness != "unknown":
        return None, "zero rows are not proof of a key"
    assessed = "unverified" if uniqueness == "unknown" or nulls == "unknown" else "supported"
    return _candidate_claim(proposal, assessed), None


def _assess_relationship(
    proposal: dict[str, Any], loaded: list[tuple[Any, dict[str, Any]]]
) -> tuple[Claim | None, str | None]:
    subject = proposal.get("subject")
    definition = proposal.get("definition")
    if not isinstance(subject, dict) or not isinstance(definition, dict):
        return None, "candidate relationship is incomplete"
    cardinality = definition.get("cardinality")
    orphans = definition.get("orphans")
    if cardinality not in _CARDINALITY or orphans not in _NULL_STATE:
        return None, "candidate relationship is incomplete"
    payload = None
    for _evidence, item in loaded:
        if item.get("kind") == "relationship_profile" and _same_ends(subject, item):
            payload = item
            break
    if payload is None:
        return None, "candidate relationship does not cite relationship counts"
    observed, orphan_state = relationship_from_counts(payload)
    if cardinality != "unknown" and cardinality != observed:
        return None, "candidate relationship contradicts the observed counts"
    if orphans != "unknown" and orphans != orphan_state:
        return None, "candidate relationship contradicts the observed counts"
    assessed = "unverified" if cardinality == "unknown" or orphans == "unknown" or observed == "unknown" else "supported"
    return _candidate_claim(proposal, assessed), None


def relationship_from_counts(payload: dict[str, Any]) -> tuple[str, str]:
    """Cardinality from matched keys only.

    Nulls and unmatched duplicates are not multiplicity. A positive
    cardinality requires at least one observed match.
    """

    if payload.get("evidence_scope") != "full":
        return "unknown", "unknown"
    unmatched_right = exact_int(payload.get("unmatched_right_keys"))
    matched = exact_int(payload.get("matched_keys"))
    left_dup = exact_int(payload.get("matched_left_duplicate_extra"))
    right_dup = exact_int(payload.get("matched_right_duplicate_extra"))
    if unmatched_right is None or matched is None or left_dup is None or right_dup is None:
        return "unknown", "unknown"
    orphans = "present" if unmatched_right > 0 else "none"
    if matched <= 0:
        return "unknown", orphans
    if left_dup == 0 and right_dup == 0:
        return "one_to_one", orphans
    if left_dup == 0 and right_dup > 0:
        return "one_to_many", orphans
    if right_dup == 0 and left_dup > 0:
        return "many_to_one", orphans
    if left_dup > 0 and right_dup > 0:
        return "many_to_many", orphans
    return "unknown", orphans


def _same_ends(subject: dict[str, Any], payload: dict[str, Any]) -> bool:
    return (
        subject.get("left_asset_id") == payload.get("left_asset_id")
        and subject.get("left_column") == payload.get("left_column")
        and subject.get("right_asset_id") == payload.get("right_asset_id")
        and subject.get("right_column") == payload.get("right_column")
    )


def _candidate_claim(proposal: dict[str, Any], assessed: str) -> Claim:
    body = {
        "status": "candidate",
        "proposal_id": proposal.get("proposal_id"),
        "candidate_kind": proposal.get("candidate_kind"),
        "subject": proposal.get("subject"),
        "definition": proposal.get("definition"),
        "assessed": assessed,
        "approved": False,
        "limitations": list(proposal.get("limitations") or ()),
    }
    refs = proposal.get("evidence_refs")
    return Claim(
        "Candidate proposal " + canonical_dumps(body) + ".",
        tuple(refs) if isinstance(refs, tuple) else (),
    )


def _arithmetic(contract: dict[str, Any], components: dict[str, Any], value: Any) -> bool:
    base = exact_int(components.get("base"))
    child = exact_int(components.get("child"))
    reported = exact_int(components.get("reported"))
    if base is None or child is None or reported is None or reported != value:
        return False
    if contract.get("operation") == "difference":
        return reported == base - child
    if contract.get("relationship_ref"):
        return reported == child
    return reported == base and child == 0


def _rules_pass(contract: dict[str, Any], verdicts: Any) -> bool:
    if not isinstance(verdicts, list):
        return False
    found: dict[str, str] = {}
    for item in verdicts:
        if not isinstance(item, dict) or not isinstance(item.get("rule_id"), str):
            return False
        found[item["rule_id"]] = str(item.get("status"))
    required = mandatory_rule_ids(contract)
    if set(found) != set(required):
        return False
    return all(found[rule_id] == "pass" for rule_id in required)


def _asset_ids(payload: dict[str, Any] | None) -> list[str]:
    if not isinstance(payload, dict):
        return []
    assets = payload.get("assets")
    if not isinstance(assets, list) or not assets:
        return []
    found: list[str] = []
    for asset in assets:
        if not isinstance(asset, dict) or not isinstance(asset.get("asset_id"), str):
            return []
        found.append(asset["asset_id"])
    return found


def _owned(
    store: Any,
    evidence_id: str,
    *,
    task_id: str,
    snapshot_id: str,
    known_call_ids: set[str],
    truncated_evidence_ids: set[str],
    visible_evidence_ids: set[str] | None,
) -> tuple[Any, dict[str, Any] | None, str | None]:
    if visible_evidence_ids is not None and evidence_id not in visible_evidence_ids:
        return None, None, "evidence was not in the delivered observations"
    if evidence_id in truncated_evidence_ids:
        return None, None, "truncated evidence cannot support a claim"
    try:
        evidence, payload = store.read(evidence_id)
    except FixtureError:
        return None, None, "evidence is unreadable or missing"
    if not isinstance(payload, dict):
        return None, None, "evidence payload is not an object"
    if evidence.task_id != task_id or evidence.snapshot_id != snapshot_id:
        return None, None, "evidence does not belong to this task"
    if evidence.call_id not in known_call_ids:
        return None, None, "evidence call does not belong to this task"
    if evidence.truncated or payload.get("truncated") is True:
        return None, None, "truncated evidence cannot support a claim"
    return evidence, payload, None


def _terminal(
    failures: list[str], limitations: list[str], policy_denial: bool
) -> tuple[str, tuple[Claim, ...], tuple[str, ...]]:
    limitations = list(limitations)
    limitations.extend(failures)
    if policy_denial:
        limitations.append("policy denial was not corrected")
        return "rejected", (), tuple(_unique(limitations))
    return "needs_verification", (), tuple(_unique(limitations))


def _label(text: str) -> str:
    return "model limitation (unverified): " + redact_text(text)


def _unique(items: list[str]) -> list[str]:
    seen: list[str] = []
    for item in items:
        if item not in seen:
            seen.append(item)
    return seen
